"""Database connection settings.

Values come from environment variables. A local .env file (gitignored) fills in any that are not
set, so real environment variables (for example in CI) always win. Passwords are never printed:
the settings repr leaves them out and SQLAlchemy URLs render with the password hidden.

Two roles connect to the database:
  owner  owns the tables and runs migrations (init-db, copy-sqlite)
  app    what the backend (serve) connects as: read claims, read and add estimates
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
DRIVER = "postgresql+psycopg"
ROLES = ("owner", "app")
REQUIRED = ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB",
            "DB_OWNER_USER", "DB_OWNER_PASSWORD", "DB_APP_USER", "DB_APP_PASSWORD")


class SettingsError(RuntimeError):
    pass


def environment(env_file: Path | None = ENV_FILE) -> dict[str, str]:
    """The .env file's values, overridden by the real environment. Does not change os.environ."""
    values: dict[str, str] = {}
    if env_file is not None and Path(env_file).is_file():
        values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    values.update(os.environ)
    return values


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    database: str
    owner_user: str
    app_user: str
    owner_password: str = field(repr=False)
    app_password: str = field(repr=False)

    @classmethod
    def load(cls, env_file: Path | None = ENV_FILE) -> DatabaseSettings:
        env = environment(env_file)
        missing = [k for k in REQUIRED if not env.get(k)]
        if missing:
            raise SettingsError(f"database settings missing: {', '.join(missing)}. Create .env with "
                                "`python cli.py init-env` (names in .env.example).")
        return cls(host=env["POSTGRES_HOST"], port=int(env["POSTGRES_PORT"]), database=env["POSTGRES_DB"],
                   owner_user=env["DB_OWNER_USER"], app_user=env["DB_APP_USER"],
                   owner_password=env["DB_OWNER_PASSWORD"], app_password=env["DB_APP_PASSWORD"])

    def credentials(self, role: str) -> tuple[str, str]:
        if role == "owner":
            return self.owner_user, self.owner_password
        if role == "app":
            return self.app_user, self.app_password
        raise ValueError(f"unknown database role {role!r}; expected one of {ROLES}")

    def url(self, role: str = "app", database: str | None = None) -> URL:
        """Connection URL for ``role`` to ``database`` (default: POSTGRES_DB)."""
        user, password = self.credentials(role)
        return URL.create(DRIVER, username=user, password=password, host=self.host, port=self.port,
                          database=database or self.database)


def write_env_file(path: Path = ENV_FILE, example: Path = ENV_EXAMPLE) -> list[str]:
    """Create ``path`` from ``example``, giving every *_PASSWORD entry a new random value.

    Refuses to overwrite an existing file (FileExistsError). The file is readable by its owner
    only. Returns the names of the generated settings, never their values.
    """
    lines, generated = [], []
    for line in Path(example).read_text().splitlines():
        key, sep, _ = line.partition("=")
        key = key.strip()
        if sep and not line.lstrip().startswith("#") and key.endswith("_PASSWORD"):
            line = f"{key}={secrets.token_urlsafe(32)}"
            generated.append(key)
        lines.append(line)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return generated
