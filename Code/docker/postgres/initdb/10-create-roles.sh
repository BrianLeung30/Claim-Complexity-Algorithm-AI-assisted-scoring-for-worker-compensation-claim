#!/usr/bin/env bash
# Creates the two database roles and makes the owner role own the database.
#
# The official postgres image runs this once, as the bootstrap superuser, when the data volume
# is first created. CI runs the same script inside its PostgreSQL service container.
# Passwords are read from the environment inside psql (\getenv), never from a command line.
# Table privileges for the app role are granted by the Alembic migrations, not here.
set -eo pipefail

: "${DB_OWNER_USER:?DB_OWNER_USER is not set}" "${DB_OWNER_PASSWORD:?DB_OWNER_PASSWORD is not set}"
: "${DB_APP_USER:?DB_APP_USER is not set}" "${DB_APP_PASSWORD:?DB_APP_PASSWORD is not set}"

psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv owner DB_OWNER_USER
\getenv owner_password DB_OWNER_PASSWORD
\getenv app DB_APP_USER
\getenv app_password DB_APP_PASSWORD
\getenv db POSTGRES_DB

-- Owner: owns the tables and runs migrations. Not a superuser and cannot create roles.
-- CREATEDB only so the test session can create and drop its own throwaway database.
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER CREATEDB NOCREATEROLE PASSWORD %L', :'owner', :'owner_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'owner') \gexec

-- App: what the backend connects as.
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'app', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'app') \gexec

ALTER DATABASE :"db" OWNER TO :"owner";
-- only the app role may connect (the owner and superuser always can); no temporary tables
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"app";
SQL
