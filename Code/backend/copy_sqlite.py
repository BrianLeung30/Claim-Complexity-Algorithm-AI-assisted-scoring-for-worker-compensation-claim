"""Copy the old SQLite database (data/estimates.db) into PostgreSQL, unchanged.

Every row of claims and estimates is copied as it is, including ids and timestamps. Estimate
columns that an older file predates stay empty, as the old in-place SQLite upgrade left them.
The SQLite file is opened read-only and never changed.

The copy runs the migrations first, then in one transaction: refuses to go on unless both target
tables are empty, inserts every row, checks that each table's row count (and every copied value)
matches the source, and only then commits. On any failure nothing is copied.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import Column, MetaData, Table, create_engine, func, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from backend.db import Claim, Estimate, ensure_schema

TABLES = (Claim.__table__, Estimate.__table__)   # parents first: estimates reference claims
CHUNK = 1000


class CopyError(RuntimeError):
    pass


def open_sqlite(path: str | Path) -> Engine:
    """A read-only engine for the SQLite file at ``path``."""
    path = Path(path)
    if not path.is_file():
        raise CopyError(f"SQLite database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True), poolclass=NullPool,
                         hide_parameters=True)


def source_columns(src: Engine) -> dict[str, list[str]]:
    """The columns to copy per table, in the target's order. Refuses a source column the target
    lacks (it would be lost) and a missing column the target requires."""
    insp = inspect(src)
    plan = {}
    for t in TABLES:
        if not insp.has_table(t.name):
            raise CopyError(f"the SQLite database has no {t.name} table; nothing was copied")
        have = {c["name"] for c in insp.get_columns(t.name)}
        unknown = sorted(have - set(t.c.keys()))
        if unknown:
            raise CopyError(f"{t.name} has columns the PostgreSQL schema lacks ({', '.join(unknown)}); "
                            "nothing was copied")
        required = [c.name for c in t.columns if not c.nullable and c.name not in have]
        if required:
            raise CopyError(f"{t.name} lacks required columns ({', '.join(required)}); nothing was copied")
        plan[t.name] = [c.name for c in t.columns if c.name in have]
    return plan


def _view(table: Table, columns: list[str]) -> Table:
    """The table with only ``columns``, typed as in the PostgreSQL schema."""
    return Table(table.name, MetaData(), *(Column(c, table.c[c].type) for c in columns))


def _rows(conn, table: Table, columns: list[str]) -> list[dict]:
    view = _view(table, columns)
    order = [view.c[c.name] for c in table.primary_key.columns]
    return [dict(r) for r in conn.execute(select(view).order_by(*order)).mappings()]


def _count(conn, table: Table) -> int:
    return conn.execute(select(func.count()).select_from(table)).scalar_one()


def copy(sqlite_path: str | Path, target: Engine) -> dict[str, dict[str, int]]:
    """Copy every row from the SQLite file into the (empty) PostgreSQL database behind ``target``,
    an owner-role engine. Returns per-table row counts: {"claims": {"source": n, "copied": n}, ...}."""
    src = open_sqlite(sqlite_path)
    try:
        plan = source_columns(src)
        with src.connect() as conn:
            data = {t.name: _rows(conn, t, plan[t.name]) for t in TABLES}
            source_counts = {t.name: _count(conn, _view(t, plan[t.name])) for t in TABLES}
    finally:
        src.dispose()

    ensure_schema(target)
    with target.begin() as conn:                                   # one transaction
        conn.exec_driver_sql("LOCK TABLE claims, estimates IN EXCLUSIVE MODE")
        present = {t.name: _count(conn, t) for t in TABLES}
        if any(present.values()):
            raise CopyError("the PostgreSQL tables are not empty (" +
                            ", ".join(f"{k}: {v} rows" for k, v in present.items()) + "); nothing was copied")
        for t in TABLES:
            rows = data[t.name]
            for i in range(0, len(rows), CHUNK):
                conn.execute(t.insert(), rows[i:i + CHUNK])
        copied = {t.name: _count(conn, t) for t in TABLES}
        for t in TABLES:
            if copied[t.name] != source_counts[t.name]:
                raise CopyError(f"{t.name}: {copied[t.name]} rows copied but the source has "
                                f"{source_counts[t.name]}; nothing was copied")
            if _rows(conn, t, plan[t.name]) != data[t.name]:
                raise CopyError(f"{t.name}: copied values differ from the source; nothing was copied")
        # new estimates continue after the copied ids. Last, because a rollback would not undo it.
        conn.exec_driver_sql("SELECT setval(pg_get_serial_sequence('estimates', 'id'), "
                             "COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM estimates")
    return {t.name: {"source": source_counts[t.name], "copied": copied[t.name]} for t in TABLES}
