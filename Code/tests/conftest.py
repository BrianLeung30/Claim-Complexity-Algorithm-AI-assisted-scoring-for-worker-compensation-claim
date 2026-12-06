"""Synthetic fixture shaped like the raw joined extract. Never touches the real file.

Database tests run in a throwaway PostgreSQL database that the test session creates and drops
(fixtures pg_test_db and pg), on the server from the settings (environment variables over .env);
never the development database.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import (Column, ForeignKeyConstraint, Index, MetaData, Table, UniqueConstraint, create_engine,
                        select)
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from backend import db
from backend.settings import DatabaseSettings, SettingsError
from models import baseline
from pipeline import clean, features

ROOT = Path(__file__).resolve().parents[1]

RAW_COLUMNS = [
    "Insured Division", "Insured Name", "ClaimNum", "Claimant_x", "Adjuster", "Date Of Injury",
    "Claim Type", "Date Reported", "Entry Date", "FROI Received Date", "Status_x", "Status Date",
    "Accident Description_x", "Claimant_y", "Department Name", "Claim Status", "Date of Loss",
    "Hire Date", "Closure Date", "Period Paid", "Total Outstanding Reserves", "Total Incurred",
    "Accident Description_y", "Loss Type", "Loss Cause", "Loss Nature", "Body Part", "Birth Date",
    "Tier 2", "Tier 3", "Tier 4", "Tier 5", "Tier 6", "Rehab Paid", "Rehab Reserve", "Medical Paid",
    "Medical Reserve", "Indemnity Paid", "Indemnity Reserve", "Expense Paid", "Expense Reserve",
    "Task Number", "Diary Name", "Diary Type", "Priority", "User", "Status_y", "Due Date",
]


LEGIT_CODE = "4500012345"   # synthetic long numeric code, must survive cleaning
IDENTIFIER = "98765432"     # synthetic identifier, listed in TEST_MASKS
SSN_FORMAT = "123-45-6789"  # synthetic SSN-format string
TEST_MASKS = [
    {"claim": "ClaimNum 00008", "column": "Accident Description", "occurrence": 2, "length": 8,
     "status": "confirmed_identifying"},
]


def make_raw(n_claims: int = 240, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    loss_types = ["Medical only", "Indemnity"]
    causes = ["Lifting", "Fall", "Struck by"]
    natures = ["Strain", "Contusion"]
    task = 0
    for i in range(1, n_claims + 1):
        doi = pd.Timestamp("2021-01-01") + pd.Timedelta(days=int(rng.integers(0, 1700)))
        closed = rng.random() < 0.8
        close = doi + pd.Timedelta(days=int(rng.integers(10, 600)))
        has_fin = i % 9 != 0
        lt = loss_types[i % 2]
        paid = {
            "Rehab": float(rng.integers(0, 3)) * 100,
            "Medical": round(float(rng.gamma(2, 1500)), 2),
            "Indemnity": round(float(rng.gamma(2, 4000)), 2) if lt == "Indemnity" else 0.0,
            "Expense": round(float(rng.gamma(2, 300)), 2),
        }
        reserve = {k: 0.0 if closed else round(float(rng.gamma(2, 500)), 2) for k in paid}
        desc = f"Employee xxxx while lifting xxxx Loss_Agent: {100 + i % 7} - Agent {i % 7}"
        if i == 5:
            desc = "test claim"  # junk test claim
        if i == 7:  # legitimate long code: must be kept exactly
            desc = f"Employee xxxx part {LEGIT_CODE} broke Loss_Agent: 101 - Agent 1"
        if i == 8:  # second run is listed in TEST_MASKS as identifying
            desc = f"Employee xxxx ref {LEGIT_CODE} and {IDENTIFIER} Loss_Agent: 101 - Agent 1"
        if i == 10:  # identifying format
            desc = f"Employee xxxx gave {SSN_FORMAT} Loss_Agent: 101 - Agent 1"
        base = {
            "Insured Division": f"Insured Division {i % 4:05d}",
            "Insured Name": f"Insured Name {i % 3:05d}",
            "ClaimNum": f"ClaimNum {i:05d}",
            "Claimant_x": f"Claimant_x {(i % 200):05d}",  # some repeat claimants
            "Adjuster": f"Adjuster {i % 5:05d}",
            "Date Of Injury": doi.strftime("%Y-%m-%d"),
            "Claim Type": "Indemnity",
            "Entry Date": (doi + pd.Timedelta(days=3)).strftime("%Y-%m-%d"),
            "FROI Received Date": (doi + pd.Timedelta(days=int(rng.integers(0, 30)))).strftime("%Y-%m-%d"),
            "Status_x": "Closed" if closed else "Open",
            "Status Date": close.strftime("%Y-%m-%d") if closed else doi.strftime("%Y-%m-%d"),
            "Accident Description_x": desc,
            "Hire Date": (doi - pd.Timedelta(days=int(rng.integers(30, 4000)))).strftime("%Y-%m-%d"),
        }
        if has_fin:
            base.update({
                "Claimant_y": f"Claimant_y {(i % 200):05d}",
                "Claim Status": base["Status_x"],
                "Date of Loss": base["Date Of Injury"],
                "Closure Date": base["Status Date"] if closed else None,
                "Accident Description_y": desc,
                "Loss Type": lt,
                "Loss Cause": causes[i % 3],
                "Loss Nature": natures[i % 2],
                "Birth Date": f"Birth Date {i:05d}",
                **{f"{k} Paid": f"{v:.2f}" for k, v in paid.items()},
                **{f"{k} Reserve": f"{v:.2f}" for k, v in reserve.items()},
                "Period Paid": f"{sum(paid.values()):.2f}",
                "Total Outstanding Reserves": f"{sum(reserve.values()):.2f}",
                "Total Incurred": f"{sum(paid.values()) + sum(reserve.values()):.2f}",
            })
        n_tasks = int(rng.integers(0, 3))
        if n_tasks == 0:
            rows.append(base)
        for t in range(n_tasks):
            task += 1
            legal = i % 6 == 0 and t == 0
            due = doi + pd.Timedelta(days=30 * (t + 1))
            rows.append({**base,
                         "Task Number": f"Task Number {task:05d}",
                         "Diary Name": "BIIA appeal review" if legal else "Check medical",
                         "Diary Type": "Legal" if legal else "Medical",
                         "Priority": "Normal", "User": f"User {t:05d}", "Status_y": "Open",
                         "Due Date": due.strftime("%Y-%m-%d %H:%M:%S") if t else due.strftime("%Y-%m-%d")})
    return pd.DataFrame(rows).reindex(columns=RAW_COLUMNS).astype("string").astype(object).where(lambda d: d.notna(), None)


@pytest.fixture(scope="session")
def raw() -> pd.DataFrame:
    return make_raw()


@pytest.fixture(scope="session")
def cleaned(raw):
    claims, diary, dropped, review, rep = clean.clean(raw, TEST_MASKS, use_dictionary=False)
    return claims, diary, dropped, rep, review


@pytest.fixture(scope="session")
def feats(cleaned):
    claims, diary, *_ = cleaned
    return features.build_features(claims, diary)


@pytest.fixture
def cfg():
    c = baseline.load_config(ROOT / "config" / "weights.yaml")
    c["min_n"] = 10
    return c


# ---------------------------------------------------------------- PostgreSQL test database
@dataclass
class PgDatabase:
    """The test database: an owner engine (migrations, loading data) and an app engine (what
    the backend connects as). Reset to an empty, current schema for each test."""
    name: str
    settings: DatabaseSettings
    owner: Engine
    app: Engine

    def url(self, role: str = "app") -> URL:
        return self.settings.url(role, self.name)


@pytest.fixture(scope="session")
def pg_test_db():
    """A throwaway database for this test session, created by the owner role on the server in
    the settings and dropped at the end. Never the development database."""
    try:
        settings = DatabaseSettings.load()
    except SettingsError as e:
        pytest.fail(f"{e} The database tests need PostgreSQL: `docker compose up -d --wait`.", pytrace=False)
    name = f"{settings.database}_test_{uuid.uuid4().hex[:10]}"
    assert name != settings.database
    admin = create_engine(settings.url("owner", "postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    q = admin.dialect.identifier_preparer.quote
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE {q(name)} TEMPLATE template0 ENCODING 'UTF8' LOCALE 'C'")
            # the same database privileges as the development database (docker/postgres/initdb)
            conn.exec_driver_sql(f"REVOKE ALL ON DATABASE {q(name)} FROM PUBLIC")
            conn.exec_driver_sql(f"GRANT CONNECT ON DATABASE {q(name)} TO {q(settings.app_user)}")
    except OperationalError as e:
        reason = str(e.orig).strip().splitlines()[0] if e.orig else type(e).__name__
        pytest.fail(f"cannot use PostgreSQL at {settings.host}:{settings.port} as {settings.owner_user} "
                    f"({reason}). Start it with `docker compose up -d --wait`.", pytrace=False)
    try:
        yield name, settings
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS {q(name)} WITH (FORCE)")
        admin.dispose()


@pytest.fixture
def pg(pg_test_db):
    """The session's test database with an empty, current schema."""
    name, settings = pg_test_db
    owner = db.make_engine(settings.url("owner", name))
    app = db.make_engine(settings.url("app", name))
    try:
        db.reset_schema(owner)
        yield PgDatabase(name, settings, owner, app)
    finally:
        app.dispose()
        owner.dispose()


def run_jobs(app) -> list:
    """Run every job that is due, in this process, as a worker would (backend/worker.py), with the
    app's queue and scoring service. Returns the jobs as they ended."""
    from backend.worker import Worker
    return Worker(app.state.queue, app.state.service, worker_id="test-worker").run_until_idle()


# ---------------------------------------------------------------- old SQLite databases
# estimate columns added when the cost and complexity models became swappable
LATER_ESTIMATE_COLUMNS = ("cost_mean", "cost_model", "cost_model_version", "snapshot_day", "cost_details",
                          "complexity_model", "complexity_model_version", "complexity_snapshot_day",
                          "complexity_details")


def sqlite_database(path, claims=(), estimates=(), *, later_columns: bool = True,
                    confidence_required: bool = False) -> None:
    """Write a SQLite database shaped like the ones the app used before PostgreSQL, with its
    append-only triggers and the given rows (as db.claim_rows / db.estimate_rows make them).
    later_columns=False leaves out LATER_ESTIMATE_COLUMNS, and confidence_required=True makes
    cost_confidence NOT NULL, as older databases had them."""
    md = MetaData()
    claims_t = db.Claim.__table__.to_metadata(md)
    cols = [Column(c.name, c.type, primary_key=c.primary_key,
                   nullable=c.nullable and not (confidence_required and c.name == "cost_confidence"))
            for c in db.Estimate.__table__.columns if later_columns or c.name not in LATER_ESTIMATE_COLUMNS]
    est_t = Table("estimates", md, *cols, ForeignKeyConstraint(["claim_num"], ["claims.claim_num"]),
                  UniqueConstraint("claim_num", "import_key", name="uq_estimate_import"),
                  Index("ix_estimates_claim_latest", "claim_num", "id"))
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
    try:
        md.create_all(engine)
        with engine.begin() as conn:
            for event in ("UPDATE", "DELETE"):
                conn.exec_driver_sql(f"CREATE TRIGGER estimates_no_{event.lower()} BEFORE {event} ON estimates "
                                     "BEGIN SELECT RAISE(ABORT, 'estimates are append-only'); END")
            if claims:
                conn.execute(claims_t.insert(), list(claims))
            if estimates:
                keep = set(est_t.c.keys())
                conn.execute(est_t.insert(), [{k: v for k, v in r.items() if k in keep} for r in estimates])
    finally:
        engine.dispose()


def table_rows(engine: Engine, table: Table, columns: list[str] | None = None) -> list[tuple]:
    """Every row of ``table`` (typed as in backend/db.py), in primary key order."""
    cols = [table.c[c] for c in (columns or table.c.keys())]
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(select(*cols).order_by(*table.primary_key.columns))]
