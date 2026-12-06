"""Alembic environment. Migrations run as the owner role.

The connection is either passed in by backend/db.py (config.attributes["connection"], as the CLI
and tests do) or made here from backend/settings.py. Migrations grant the app role only what the
app needs; its name is config.attributes["app_role"], by default DB_APP_USER from the settings.
"""
from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from backend.db import Base
from backend.settings import DatabaseSettings

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _settings() -> DatabaseSettings:
    if "settings" not in config.attributes:
        config.attributes["settings"] = DatabaseSettings.load()
    return config.attributes["settings"]


def _set_app_role() -> None:
    if "app_role" not in config.attributes:
        config.attributes["app_role"] = _settings().app_user


def run_migrations_offline() -> None:
    """Write the SQL instead of running it (alembic upgrade head --sql)."""
    _set_app_role()
    context.configure(dialect_name="postgresql", target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _run(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    _set_app_role()
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = create_engine(_settings().url("owner"), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            _run(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
