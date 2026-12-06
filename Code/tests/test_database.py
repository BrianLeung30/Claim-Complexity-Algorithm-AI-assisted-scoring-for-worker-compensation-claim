"""PostgreSQL: migrations, roles and privileges, the append-only rule, backups, settings, and
copying the old SQLite database. Synthetic data only, in the session's throwaway test database
(tests/conftest.py); never the development database."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from dotenv import dotenv_values
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

import cli
from backend import backup, copy_sqlite, db, settings
from backend.api import create_app
from models import baseline
from models import complexity_estimators as cxe
from models import cost_estimators as ce
from models.complexity_estimators.lookup import LookupComplexityEstimator
from models.cost_estimators.lookup import LookupCostEstimator
from tests.conftest import ROOT, sqlite_database, table_rows

APPEND_ONLY = "estimates are append-only"
TABLES = (db.Claim.__table__, db.Estimate.__table__)


def scored(feats, cfg):
    data = ce.ClaimData(feats)
    est = baseline.score(feats, baseline.build_tables(feats, cfg), cfg)
    est = ce.apply_cost(est, LookupCostEstimator().predict(data, list(feats["ClaimNum"]), cfg))
    return cxe.apply_complexity(est, LookupComplexityEstimator().predict(data, list(feats["ClaimNum"]), cfg))


def counts(engine) -> dict[str, int]:
    with engine.connect() as conn:
        return {t.name: conn.execute(select(func.count()).select_from(t)).scalar_one() for t in TABLES}


@pytest.fixture
def loaded(pg, feats, cfg):
    """The test database holding the synthetic claims and their initial estimates."""
    db.init_db(pg.owner, feats, scored(feats, cfg), cfg["version"])
    return pg


# ---------------------------------------------------------------- migrations
def test_migration_creates_exactly_the_models_schema(pg):
    with pg.owner.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), db.Base.metadata) == []
        insp = inspect(conn)
        for t in TABLES:                                   # same columns, in the same order
            assert [c["name"] for c in insp.get_columns(t.name)] == list(t.c.keys())
        ids = {c["name"]: c for c in insp.get_columns("estimates")}["id"]
        assert "nextval('estimates_id_seq'" in ids["default"]          # SERIAL, as the models create it
        assert insp.get_pk_constraint("claims")["constrained_columns"] == ["claim_num"]
        assert insp.get_foreign_keys("estimates")[0]["referred_table"] == "claims"


def test_migrations_downgrade_and_upgrade_cleanly(pg):
    with pg.owner.begin() as conn:
        cfg = db._alembic_config(conn)
        command.downgrade(cfg, "base")
        assert inspect(conn).get_table_names() == ["alembic_version"]
        assert conn.exec_driver_sql("SELECT count(*) FROM pg_proc WHERE proname = 'estimates_append_only'"
                                    ).scalar_one() == 0
        command.upgrade(cfg, "head")
        assert {"claims", "estimates"} <= set(inspect(conn).get_table_names())
        triggers = {r[0] for r in conn.exec_driver_sql(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'estimates'::regclass AND NOT tgisinternal")}
    assert triggers == {"estimates_no_update", "estimates_no_delete", "estimates_no_truncate"}


def test_app_refuses_a_database_that_is_not_migrated(pg):
    with pg.owner.begin() as conn:
        command.downgrade(db._alembic_config(conn), "base")
    with pytest.raises(db.SchemaNotCurrent, match="init-db"):
        create_app(pg.app)


# ---------------------------------------------------------------- append-only estimates
@pytest.mark.parametrize("sql", [
    "UPDATE estimates SET complexity_score = 0",
    "DELETE FROM estimates",
    "TRUNCATE estimates",
    "DELETE FROM estimates WHERE false",                   # blocked even when no row matches
])
def test_triggers_block_changes_even_for_the_owner(loaded, sql):
    before = table_rows(loaded.owner, db.Estimate.__table__)
    with pytest.raises(IntegrityError, match=APPEND_ONLY):
        with loaded.owner.begin() as conn:
            conn.execute(text(sql))
    assert table_rows(loaded.owner, db.Estimate.__table__) == before


@pytest.mark.parametrize("sql", [
    "UPDATE estimates SET complexity_score = 0",
    "DELETE FROM estimates",
    "TRUNCATE estimates",
    "ALTER TABLE estimates DISABLE TRIGGER estimates_no_update",
    "DROP TABLE estimates",
    "INSERT INTO claims (claim_num, is_closed, has_financials) VALUES ('ClaimNum 99999', false, false)",
    "UPDATE claims SET status = 'Closed'",
    "DELETE FROM claims",
    "CREATE TABLE made_by_app (x integer)",
])
def test_app_role_cannot_update_or_delete_estimates(loaded, sql):
    before = {t.name: table_rows(loaded.owner, t) for t in TABLES}
    with pytest.raises(ProgrammingError) as err:
        with loaded.app.begin() as conn:
            conn.execute(text(sql))
    assert err.value.orig.sqlstate == "42501"              # insufficient_privilege
    assert {t.name: table_rows(loaded.owner, t) for t in TABLES} == before


def test_app_role_privileges_are_only_what_the_app_needs(loaded):
    with loaded.app.connect() as conn:
        def can(table, privilege):
            return conn.execute(text("SELECT has_table_privilege(current_user, :t, :p)"),
                                {"t": table, "p": privilege}).scalar_one()
        assert can("estimates", "SELECT") and can("estimates", "INSERT") and can("claims", "SELECT")
        assert not any(can("estimates", p) for p in ("UPDATE", "DELETE", "TRUNCATE", "TRIGGER", "REFERENCES"))
        assert not any(can("claims", p) for p in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER"))
        assert not conn.execute(text("SELECT has_database_privilege(current_user, current_database(), 'TEMP')")
                                ).scalar_one()
        assert not conn.execute(text("SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles "
                                     "WHERE rolname = current_user")).scalar_one()


def test_new_estimate_ids_come_from_the_database(loaded, feats, cfg):
    """A rolled-back insert uses up sequence values; the ids returned are still the stored ones."""
    rows = db.estimate_rows(scored(feats, cfg).head(3), cfg["version"], db.utcnow())
    before_max = max(r[0] for r in table_rows(loaded.owner, db.Estimate.__table__, ["id"]))
    with pytest.raises(RuntimeError):
        with loaded.app.begin() as conn:
            db.insert_estimates(conn, rows)
            raise RuntimeError("roll back")
    with loaded.app.begin() as conn:
        ids = db.insert_estimates(conn, rows)
    assert ids == [before_max + 4, before_max + 5, before_max + 6]     # after the skipped 1-3
    assert [r[0] for r in table_rows(loaded.owner, db.Estimate.__table__, ["id"])][-3:] == ids


# ---------------------------------------------------------------- copying the old SQLite database
def sqlite_rows(feats, cfg):
    """Claims and estimate history as an old SQLite file held them: an initial import, then
    later estimates whose ids skip numbers. Every row has an explicit id."""
    est = scored(feats, cfg)
    t0 = datetime(2025, 11, 2, 20, 9, 1, 123456)
    first = [dict(r, id=i) for i, r in enumerate(db.estimate_rows(est, 1, t0, db.INITIAL_IMPORT_KEY), start=1)]
    later = [dict(r, id=10_000 + 3 * i, created_at=t0 + timedelta(days=1, microseconds=i))
             for i, r in enumerate(db.estimate_rows(est.head(20), 2, t0))]
    return db.claim_rows(feats), first + later


def test_copy_sqlite_copies_every_row_unchanged(pg, tmp_path, feats, cfg):
    claims, estimates = sqlite_rows(feats, cfg)
    path = tmp_path / "estimates.db"
    sqlite_database(path, claims, estimates)
    file_before = path.read_bytes()
    source = {t.name: table_rows(copy_sqlite.open_sqlite(path), t) for t in TABLES}
    result = copy_sqlite.copy(path, pg.owner)
    assert result == {"claims": {"source": len(claims), "copied": len(claims)},
                      "estimates": {"source": len(estimates), "copied": len(estimates)}}
    for t in TABLES:                                      # same ids, timestamps and values
        assert table_rows(pg.owner, t) == source[t.name]
    assert path.read_bytes() == file_before               # opened read-only
    with pg.app.begin() as conn:                          # new estimates continue after the copied ids
        new = db.insert_estimates(conn, db.estimate_rows(scored(feats, cfg).head(1), 2, db.utcnow()))
    assert new == [max(r["id"] for r in estimates) + 1]


def test_copy_sqlite_refuses_a_database_that_is_not_empty(loaded, tmp_path, feats, cfg):
    claims, estimates = sqlite_rows(feats, cfg)
    sqlite_database(tmp_path / "estimates.db", claims, estimates)
    before = {t.name: table_rows(loaded.owner, t) for t in TABLES}
    with pytest.raises(copy_sqlite.CopyError, match="not empty"):
        copy_sqlite.copy(tmp_path / "estimates.db", loaded.owner)
    assert {t.name: table_rows(loaded.owner, t) for t in TABLES} == before


def test_copy_sqlite_copies_nothing_when_a_row_fails(pg, tmp_path, feats, cfg):
    """One transaction: an estimate whose claim is missing fails the copy, and no claims are
    left behind either."""
    claims, estimates = sqlite_rows(feats, cfg)
    orphan = dict(estimates[0], id=99_999, claim_num="ClaimNum 99999", import_key=None)
    sqlite_database(tmp_path / "estimates.db", claims, estimates + [orphan])  # SQLite did not check
    with pytest.raises(IntegrityError):
        copy_sqlite.copy(tmp_path / "estimates.db", pg.owner)
    assert counts(pg.owner) == {"claims": 0, "estimates": 0}


def test_copy_sqlite_refuses_columns_postgresql_lacks(pg, tmp_path, feats):
    path = tmp_path / "estimates.db"
    sqlite_database(path, db.claim_rows(feats.head(3)))
    con = sqlite3.connect(path)                           # a column the PostgreSQL schema does not have
    con.execute("ALTER TABLE claims ADD COLUMN surprise TEXT")
    con.commit()
    con.close()
    with pytest.raises(copy_sqlite.CopyError, match="surprise"):
        copy_sqlite.copy(path, pg.owner)
    assert counts(pg.owner) == {"claims": 0, "estimates": 0}


def test_cli_copy_sqlite_reports_row_counts(pg, tmp_path, feats, cfg, capsys):
    claims, estimates = sqlite_rows(feats, cfg)
    sqlite_database(tmp_path / "estimates.db", claims, estimates)
    cli.main(["copy-sqlite", "--sqlite", str(tmp_path / "estimates.db"), "--db", pg.name])
    out = capsys.readouterr().out
    assert f"claims: {len(claims)} rows in" in out and f"estimates: {len(estimates)} rows in" in out
    assert f"{len(estimates)} rows copied" in out
    assert counts(pg.owner) == {"claims": len(claims), "estimates": len(estimates)}


def test_cli_copy_sqlite_failure_shows_no_claim_data(pg, tmp_path, feats, cfg):
    claims, estimates = sqlite_rows(feats, cfg)
    orphan = dict(estimates[0], id=99_999, claim_num="ClaimNum 99999", import_key=None)
    sqlite_database(tmp_path / "estimates.db", claims, estimates + [orphan])
    with pytest.raises(SystemExit) as stop:
        cli.main(["copy-sqlite", "--sqlite", str(tmp_path / "estimates.db"), "--db", pg.name])
    message = str(stop.value)
    assert "ForeignKeyViolation" in message and "estimates_claim_num_fkey" in message
    assert "99999" not in message and "ClaimNum" not in message
    assert counts(pg.owner) == {"claims": 0, "estimates": 0}


# ---------------------------------------------------------------- init-db and backups
def write_clean_dir(path, cleaned, feats, cfg):
    _, diary, *_ = cleaned
    path.mkdir()
    feats.to_parquet(path / "features.parquet", index=False)
    diary.to_parquet(path / "diary_tasks.parquet", index=False)
    baseline.score(feats, baseline.build_tables(feats, cfg), cfg).to_parquet(path / "estimates.parquet")


def lookup_models_config(tmp_path):
    """config/models.yaml, but with the lookup models (they need no training)."""
    raw = yaml.safe_load((ROOT / "config" / "models.yaml").read_text())
    raw["cost_model"]["value"] = raw["complexity_model"]["value"] = "lookup"
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def test_init_db_fresh_backs_up_then_recreates(pg, tmp_path, monkeypatch, cleaned, feats, cfg, capsys):
    monkeypatch.chdir(tmp_path)                           # data/backups lands here, never in the real data/
    write_clean_dir(tmp_path / "clean", cleaned, feats, cfg)
    args = ["init-db", "--db", pg.name, "--clean-dir", str(tmp_path / "clean"),
            "--config", str(ROOT / "config" / "weights.yaml"), "--models-config", str(lookup_models_config(tmp_path))]
    cli.main(args + ["--fresh"])                          # an empty database: nothing to back up
    assert not (tmp_path / "data" / "backups").exists()
    assert counts(pg.owner) == {"claims": len(feats), "estimates": len(feats)}
    cli.main(args)
    cli.main(args)                                        # safe to rerun
    assert counts(pg.owner) == {"claims": len(feats), "estimates": len(feats)}
    with pg.app.begin() as conn:                          # history that a fresh start does not keep
        db.insert_estimates(conn, db.estimate_rows(scored(feats, cfg).head(1), 1, db.utcnow()))
    cli.main(args + ["--fresh"])
    dumps = list((tmp_path / "data" / "backups").glob(f"{pg.name}-*.dump"))
    assert len(dumps) == 1 and dumps[0].read_bytes()[:5] == b"PGDMP"     # pg_dump custom format
    if os.name == "posix":
        assert stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
    assert "backed up the database to" in capsys.readouterr().out
    assert counts(pg.owner) == {"claims": len(feats), "estimates": len(feats)}


def test_backup_restores_with_pg_restore(loaded, tmp_path, feats, cfg):
    """A backup restores with the command in the README (pg_restore --clean --if-exists)."""
    with loaded.app.begin() as conn:                      # an estimate only the backup will have
        db.insert_estimates(conn, db.estimate_rows(scored(feats, cfg).head(1), 1, db.utcnow()))
    before = counts(loaded.owner)
    path = backup.dump(loaded.owner, tmp_path)
    db.reset_schema(loaded.owner)
    assert counts(loaded.owner) == {"claims": 0, "estimates": 0}
    url = loaded.owner.url
    with loaded.owner.connect() as conn:
        major = int(conn.exec_driver_sql("SHOW server_version_num").scalar_one()) // 10000
    cmd, how = backup.pg_dump_command(url, major)          # pg_restore from the same place as pg_dump
    args = ["--clean", "--if-exists", "--single-transaction", "--exit-on-error",
            "--username", url.username, "--dbname", url.database]
    if how == "compose":
        cmd, env = cmd[:-1] + ["pg_restore", *args], None
    else:
        cmd = [str(Path(cmd[0]).with_name("pg_restore")), *args, "--host", url.host, "--port", str(url.port)]
        env = {**os.environ, "PGPASSWORD": url.password}
    with open(path, "rb") as fh:
        subprocess.run(cmd, stdin=fh, env=env, capture_output=True, check=True)
    assert counts(loaded.owner) == before
    with pytest.raises(IntegrityError, match=APPEND_ONLY):   # the triggers came back too
        with loaded.owner.begin() as conn:
            conn.execute(text("DELETE FROM estimates"))


def test_backup_with_pg_dump_on_this_machine(loaded, tmp_path, monkeypatch):
    """The pg_dump-on-the-machine route, which passes the password in a temporary password file."""
    exe = os.environ.get("PG_DUMP") or shutil.which("pg_dump")
    if not exe or backup._major_version(exe) < 17:
        pytest.skip("no pg_dump 17 or newer on this machine")
    monkeypatch.setenv("PG_DUMP", exe)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    path = backup.dump(loaded.owner, tmp_path / "backups")
    assert path.read_bytes()[:5] == b"PGDMP" and path.stat().st_size > 10_000


# ---------------------------------------------------------------- settings
def test_init_env_writes_new_passwords_and_never_overwrites(tmp_path):
    env = tmp_path / ".env"
    names = settings.write_env_file(env, ROOT / ".env.example")
    assert names == ["POSTGRES_PASSWORD", "DB_OWNER_PASSWORD", "DB_APP_PASSWORD"]
    values, example = dotenv_values(env), dotenv_values(ROOT / ".env.example")
    passwords = [values[n] for n in names]
    assert len(set(passwords)) == 3 and all(len(p) >= 40 for p in passwords) and "change-me" not in passwords
    assert {k: v for k, v in values.items() if k not in names} == {k: v for k, v in example.items() if k not in names}
    if os.name == "posix":
        assert stat.S_IMODE(env.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        settings.write_env_file(env, ROOT / ".env.example")
    assert dotenv_values(env) == values


def test_env_example_holds_names_and_placeholders_only():
    example = dotenv_values(ROOT / ".env.example")
    assert set(settings.REQUIRED) <= set(example)
    assert {k: v for k, v in example.items() if k.endswith("_PASSWORD")} == {
        "POSTGRES_PASSWORD": "change-me", "DB_OWNER_PASSWORD": "change-me", "DB_APP_PASSWORD": "change-me"}


def test_passwords_are_never_shown(pg):
    for role in ("owner", "app"):
        _, password = pg.settings.credentials(role)
        shown = [repr(pg.settings), str(pg.url(role)), repr(pg.url(role)), str(getattr(pg, role).url)]
        assert not any(password in s for s in shown)


@pytest.mark.parametrize("value", ["data/estimates.db", "estimates.db"])
def test_make_engine_points_sqlite_paths_to_copy_sqlite(value):
    with pytest.raises(ValueError, match="copy-sqlite"):
        db.make_engine(value)


def test_ci_uses_the_same_postgres_as_docker_compose():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["postgres"]
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]["backend"]["services"]["postgres"]
    assert re.fullmatch(r"postgres:17\.\d+", compose["image"]) and ci["image"] == compose["image"]
    assert ci["env"]["POSTGRES_INITDB_ARGS"] == compose["environment"]["POSTGRES_INITDB_ARGS"]
