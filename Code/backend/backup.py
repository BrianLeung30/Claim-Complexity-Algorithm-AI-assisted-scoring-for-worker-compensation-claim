"""pg_dump backups of the claims database, written before `cli.py init-db --fresh` recreates it.

The backup is pg_dump's custom format, readable only by its owner; restore it with pg_restore
(see README). pg_dump is taken from, in order:
  1. PG_DUMP (environment or .env), the path of a pg_dump executable;
  2. the local Docker Compose service, when it is the server the settings point to (its pg_dump
     always matches the server version);
  3. pg_dump on PATH, if it is at least the server's major version.
On the machine, the password reaches pg_dump through a temporary password file, never a command
line, and nothing printed includes it.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import URL, Engine

from backend.settings import environment

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "docker-compose.yml"
COMPOSE_SERVICE = "postgres"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class BackupError(RuntimeError):
    pass


def dump(engine: Engine, dest_dir: str | Path) -> Path:
    """Write a pg_dump backup of the engine's database to ``dest_dir``; return its path."""
    url = engine.url
    with engine.connect() as conn:
        server_major = int(conn.exec_driver_sql("SHOW server_version_num").scalar_one()) // 10000
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{url.database}-{datetime.now():%Y%m%d-%H%M%S}.dump"
    cmd, how = pg_dump_command(url, server_major)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            if how == "compose":   # inside the container: local socket as the owner role
                _run(cmd + ["--format=custom", "--username", url.username, "--dbname", url.database], out)
            else:
                with _password_file(url) as passfile:
                    env = {**os.environ, "PGHOST": url.host or "localhost", "PGPORT": str(url.port or 5432),
                           "PGDATABASE": url.database, "PGUSER": url.username, "PGPASSFILE": passfile}
                    env.pop("PGPASSWORD", None)
                    _run(cmd + ["--format=custom", "--no-password"], out, env)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    if dest.stat().st_size == 0:
        dest.unlink()
        raise BackupError("pg_dump wrote an empty backup")
    return dest


def pg_dump_command(url: URL, server_major: int) -> tuple[list[str], str]:
    """The pg_dump to run, and where it runs ("host" or "compose")."""
    explicit = environment().get("PG_DUMP")
    if explicit:
        return [explicit], "host"
    if (url.host or "") in LOCAL_HOSTS and _compose_publishes(url.port or 5432):
        return ["docker", "compose", "-f", str(COMPOSE_FILE), "exec", "-T", COMPOSE_SERVICE, "pg_dump"], "compose"
    found = shutil.which("pg_dump")
    if found and _major_version(found) >= server_major:
        return [found], "host"
    raise BackupError(f"no pg_dump for PostgreSQL {server_major} found: start the database with "
                      f"`docker compose up -d`, or install pg_dump {server_major} or newer and put it on "
                      "PATH (or set PG_DUMP). Nothing was changed.")


def _compose_publishes(port: int) -> bool:
    """Whether this repository's Compose service is running and published on ``port``."""
    if not COMPOSE_FILE.exists():
        return False
    try:
        res = subprocess.run(["docker", "compose", "-f", str(COMPOSE_FILE), "port", COMPOSE_SERVICE, "5432"],
                             capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0 and res.stdout.strip().rsplit(":", 1)[-1] == str(port)


def _major_version(pg_dump: str) -> int:
    try:
        res = subprocess.run([pg_dump, "--version"], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    m = re.search(r"\(PostgreSQL\)\s+(\d+)", res.stdout)   # "pg_dump (PostgreSQL) 17.12 (Debian ...)"
    return int(m.group(1)) if m else 0


def _run(cmd: list[str], out, env: dict | None = None) -> None:
    res = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE, env=env, check=False)
    if res.returncode != 0:
        msg = res.stderr.decode(errors="replace").strip()
        raise BackupError(f"pg_dump failed (exit code {res.returncode}): {msg}. Nothing was changed.")


@contextmanager
def _password_file(url: URL) -> Iterator[str]:
    """A temporary libpq password file, readable by its owner only, removed afterwards."""
    fields = [url.host or "localhost", str(url.port or 5432), url.database, url.username, url.password or ""]
    line = ":".join(f.replace("\\", "\\\\").replace(":", "\\:") for f in fields) + "\n"
    with tempfile.TemporaryDirectory(prefix="pgpass-") as tmp:
        path = Path(tmp) / "pgpass"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(line)
        yield str(path)
