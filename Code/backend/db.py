"""PostgreSQL database: one row per claim, and append-only estimate history.

Tables
  claims     one row per ClaimNum. Only the fields needed for search, filters, workload,
             analytics and baseline reference statistics. No accident descriptions, diary
             notes, claimant, birth date or other unneeded confidential fields.
  estimates  append-only history. Every calculation inserts a new row. Triggers block UPDATE,
             DELETE and TRUNCATE, and the app role the backend connects as has no UPDATE or
             DELETE privilege. The latest estimate for a claim is the row with the highest id
             (indexed on claim_num, id).
  jobs       the job queue (backend/jobs.py): recalculations, batch estimates and over-time
             paths, run by workers (backend/worker.py). Inputs, a result reference (e.g. the ids
             of the estimates written), an error summary without claim values, attempts, times,
             and the model and weights versions used.
  claim_paths  each claim's over-time cost and complexity paths (backend/paths.py), keyed by
             claim, kind, model and model version.

The schema is created and changed only by Alembic migrations (backend/migrations), run as the
owner role. Connection settings come from backend/settings.py (environment variables over .env).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from sqlalchemy import (JSON, Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Index, Integer,
                        PrimaryKeyConstraint, String, UniqueConstraint, create_engine, func, inspect, select, text)
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import declarative_base

from backend.settings import DatabaseSettings

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = ROOT / "alembic.ini"
INITIAL_IMPORT_KEY = "initial_import"
OPEN_STATUSES = ("Open", "Reopened")

Base = declarative_base()


class Claim(Base):
    __tablename__ = "claims"
    claim_num = Column(String, primary_key=True)          # e.g. "ClaimNum 00001", text keeps zeros
    status = Column(String, index=True)
    is_closed = Column(Boolean, nullable=False)
    adjuster = Column(String, index=True)
    employer = Column(String, index=True)                  # cleaned "Insured Name" token
    insured_division = Column(String)
    tier_2 = Column(String)
    loss_type = Column(String, index=True)
    loss_cause = Column(String)
    loss_nature = Column(String)
    date_of_injury = Column(Date)
    injury_year = Column(Integer)
    closure_date = Column(Date)
    # financials: NULL when the claim has no financial record (distinct from $0)
    has_financials = Column(Boolean, nullable=False)
    total_incurred = Column(Float)
    period_paid = Column(Float)
    total_outstanding_reserves = Column(Float)
    medical_paid = Column(Float)
    indemnity_paid = Column(Float)
    # outcome features, used only for reference statistics from other closed claims
    days_to_close = Column(Float)
    legal_flag = Column(Boolean)
    time_loss_flag = Column(Boolean)


class Estimate(Base):
    __tablename__ = "estimates"
    id = Column(Integer, primary_key=True, autoincrement=True)
    claim_num = Column(String, ForeignKey("claims.claim_num"), nullable=False)
    # complexity estimate
    complexity_score = Column(Float, nullable=False)
    subscore_duration = Column(Float, nullable=False)
    subscore_medical_intensity = Column(Float, nullable=False)
    subscore_time_loss = Column(Float, nullable=False)
    subscore_legal = Column(Float, nullable=False)
    reason_1 = Column(String)
    reason_2 = Column(String)
    reason_3 = Column(String)
    # cost estimate (separate; never combined with complexity)
    cost_low = Column(Float, nullable=False)
    cost_median = Column(Float, nullable=False)
    cost_high = Column(Float, nullable=False)
    cost_confidence = Column(Float)                        # empty when the cost model has no validated measure
    cost_dollar_year = Column(Integer)
    cost_mean = Column(Float)                              # average (expected) cost, if the model gives one
    cost_model = Column(String)                            # which cost model made this estimate
    cost_model_version = Column(String)
    snapshot_day = Column(Integer)                         # days after injury the cost was estimated as of
    cost_details = Column(String)                          # JSON: extra model outputs (e.g. outcome chances)
    complexity_model = Column(String)                      # which complexity model made this estimate
    complexity_model_version = Column(String)
    complexity_snapshot_day = Column(Integer)
    complexity_details = Column(String)                    # JSON: e.g. the chance of each complexity factor
    group_level = Column(String)
    group_key = Column(String)
    # provenance
    weights_version = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False)          # UTC
    import_key = Column(String)                            # set only for repeatable imports
    __table_args__ = (
        UniqueConstraint("claim_num", "import_key", name="uq_estimate_import"),
        Index("ix_estimates_claim_latest", "claim_num", "id"),
    )


JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")


class Job(Base):
    """One unit of queued work. Workers claim jobs with SELECT ... FOR UPDATE SKIP LOCKED."""
    __tablename__ = "jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    job_type = Column(String, nullable=False)              # recalculate, estimate_batch, claim_paths
    status = Column(String, nullable=False)                # JOB_STATUSES
    priority = Column(Integer, nullable=False)             # higher runs first
    inputs = Column(JSON, nullable=False)
    result = Column(JSON)                                  # result reference, e.g. the estimate ids written
    error_summary = Column(String)                         # never contains claim values
    attempts = Column(Integer, nullable=False)             # attempts started
    max_attempts = Column(Integer, nullable=False)
    dedupe_key = Column(String)                            # one queued or running job per key
    replaced_by = Column(Integer, ForeignKey("jobs.id"))   # the newer job that cancelled this one
    # versions used
    weights_version = Column(Integer)
    cost_model = Column(String)
    cost_model_version = Column(String)
    complexity_model = Column(String)
    complexity_model_version = Column(String)
    # the attempt in progress
    worker_id = Column(String)
    lease_token = Column(String)
    # times (database clock, with time zone)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    run_after = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at = Column(DateTime(timezone=True))
    heartbeat_at = Column(DateTime(timezone=True))
    deadline_at = Column(DateTime(timezone=True))
    finished_at = Column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="ck_jobs_status"),
        CheckConstraint("attempts >= 0 AND max_attempts >= 1", name="ck_jobs_attempts"),
        Index("ix_jobs_status_run_after", "status", "run_after"),
        Index("uq_jobs_active_dedupe_key", "dedupe_key", unique=True,
              postgresql_where=text("dedupe_key IS NOT NULL AND status IN ('queued', 'running')")),
        # one recalculation queued and one running at most
        Index("uq_jobs_one_queued_recalculate", "job_type", unique=True,
              postgresql_where=text("job_type = 'recalculate' AND status = 'queued'")),
        Index("uq_jobs_one_running_recalculate", "job_type", unique=True,
              postgresql_where=text("job_type = 'recalculate' AND status = 'running'")),
    )


class ClaimPath(Base):
    """A claim's estimate at each snapshot day it has reached (cost or complexity), stored when its
    estimates are made so the API never runs a model for it."""
    __tablename__ = "claim_paths"
    claim_num = Column(String, ForeignKey("claims.claim_num"), nullable=False)
    kind = Column(String, nullable=False)                  # cost or complexity
    model = Column(String, nullable=False)
    model_version = Column(String, nullable=False)         # version, plus when it was trained
    supported = Column(Boolean, nullable=False)            # false: the model gives no path for this claim
    as_of_date = Column(Date)                              # the data's as-of date it was computed for
    rows = Column(JSON, nullable=False)                    # one entry per snapshot day
    actual = Column(JSON)                                  # complexity, closed claims: what happened
    weights_version = Column(Integer)
    job_id = Column(Integer, ForeignKey("jobs.id"))
    computed_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        PrimaryKeyConstraint("claim_num", "kind", "model", "model_version", name="claim_paths_pkey"),
        CheckConstraint("kind IN ('cost', 'complexity')", name="ck_claim_paths_kind"),
    )


def make_engine(db: str | URL | None = None, role: str = "app") -> Engine:
    """Engine for PostgreSQL database ``db``: a database name on the server in the settings
    (default POSTGRES_DB), or a full URL. ``role`` is "app" (the backend: read claims, read and
    add estimates) or "owner" (migrations and loading data); it is ignored for a full URL."""
    if isinstance(db, URL) or (isinstance(db, str) and "://" in db):
        url = make_url(db)
    else:
        if isinstance(db, Path) or (db and (db.endswith(".db") or "/" in db or "\\" in db)):
            raise ValueError(f"the database is now PostgreSQL, so give a database name, not a file ({db}). "
                             "To bring an old SQLite file over, run `python cli.py copy-sqlite --sqlite PATH`.")
        url = DatabaseSettings.load().url(role, db)
    # hide_parameters: claim values never appear in logs or error messages
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)


def _alembic_config(connection):
    from alembic.config import Config
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["connection"] = connection
    cfg.attributes["configure_logger"] = False      # keep the caller's logging as it is
    return cfg


def ensure_schema(engine: Engine) -> None:
    """Bring the database to the current schema by running every Alembic migration not yet
    applied (owner role). Safe to rerun."""
    from alembic import command
    with engine.begin() as conn:
        command.upgrade(_alembic_config(conn), "head")


def reset_schema(engine: Engine) -> None:
    """Drop everything the migrations created and create it again, empty, in one transaction
    (owner role). `cli.py init-db --fresh` writes a pg_dump backup first."""
    from alembic import command
    with engine.begin() as conn:
        cfg = _alembic_config(conn)
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


class SchemaNotCurrent(RuntimeError):
    pass


def check_schema(engine: Engine) -> None:
    """Raise SchemaNotCurrent unless the database is at the newest migration. Read-only, so the
    app role can run it when the backend starts."""
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    head = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()
    try:
        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()
    except ProgrammingError as e:
        if getattr(e.orig, "sqlstate", None) != "42501":      # anything but insufficient_privilege
            raise
        raise SchemaNotCurrent(f"{engine.url.username} may not read the schema version, so the migrations "
                               "have not been applied for it: run `python cli.py init-db` first") from None
    if current != head:
        raise SchemaNotCurrent(f"the database schema is at migration {current or '(none)'}, not {head}: "
                               "run `python cli.py init-db` first")


def claim_count(engine: Engine) -> int:
    """Claims in the database; 0 when its tables do not exist yet. Estimates always belong to a
    claim, so 0 also means there is nothing to back up."""
    if not inspect(engine).has_table(Claim.__tablename__):
        return 0
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(Claim)).scalar_one()


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _none(v):
    if v is None or v is pd.NA or v is pd.NaT:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    return v.item() if hasattr(v, "item") else v


def _date(v):
    v = _none(v)
    return None if v is None else pd.Timestamp(v).date()


def claim_rows(feats: pd.DataFrame) -> list[dict]:
    """Map the cleaned feature table to claims-table rows (one per ClaimNum)."""
    if not feats["ClaimNum"].is_unique:
        raise ValueError("features must have one row per ClaimNum")
    rows = []
    for r in feats.to_dict("records"):
        fin = bool(r["has_financials"])
        money = lambda k: _none(r.get(k)) if fin else None  # noqa: E731
        rows.append({
            "claim_num": str(r["ClaimNum"]),
            "status": _none(r.get("Status")),
            "is_closed": bool(r["is_closed"]),
            "adjuster": _none(r.get("Adjuster")),
            "employer": _none(r.get("Insured Name")),
            "insured_division": _none(r.get("Insured Division")),
            "tier_2": _none(r.get("Tier 2")),
            "loss_type": _none(r.get("Loss Type")),
            "loss_cause": _none(r.get("Loss Cause")),
            "loss_nature": _none(r.get("Loss Nature")),
            "date_of_injury": _date(r.get("Date Of Injury")),
            "injury_year": _none(r.get("injury_year")),
            "closure_date": _date(r.get("Closure Date")),
            "has_financials": fin,
            "total_incurred": money("Total Incurred"),
            "period_paid": money("Period Paid"),
            "total_outstanding_reserves": money("Total Outstanding Reserves"),
            "medical_paid": money("Medical Paid"),
            "indemnity_paid": money("Indemnity Paid"),
            "days_to_close": _none(r.get("days_to_close")),
            "legal_flag": _none(r.get("legal_flag")),
            "time_loss_flag": _none(r.get("time_loss_flag")),
        })
    return rows


ESTIMATE_FIELDS = [
    "complexity_score", "subscore_duration", "subscore_medical_intensity", "subscore_time_loss",
    "subscore_legal", "reason_1", "reason_2", "reason_3", "cost_low", "cost_median", "cost_high",
    "cost_confidence", "cost_dollar_year", "group_level", "group_key",
    "cost_mean", "cost_model", "cost_model_version", "snapshot_day", "cost_details",
    "complexity_model", "complexity_model_version", "complexity_snapshot_day", "complexity_details",
]


def estimate_rows(scored: pd.DataFrame, weights_version: int, created_at: datetime,
                  import_key: str | None = None) -> list[dict]:
    """Map baseline.score() output to estimates-table rows."""
    out = []
    for r in scored.to_dict("records"):
        row = {k: _none(r.get(k)) for k in ESTIMATE_FIELDS}
        for k in ("snapshot_day", "complexity_snapshot_day"):
            if row[k] is not None:
                row[k] = int(row[k])
        row.update(claim_num=str(r["ClaimNum"]), weights_version=int(weights_version),
                   created_at=created_at, import_key=import_key)
        out.append(row)
    return out


def _chunks(rows: list[dict], n: int = 500):
    for i in range(0, len(rows), n):
        yield rows[i:i + n]


def _insert(conn, table):
    """INSERT with ON CONFLICT support. PostgreSQL and SQLite offer the same API for it."""
    if conn.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif conn.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise NotImplementedError(f"ON CONFLICT inserts are not set up for {conn.dialect.name}")
    return insert(table)


def upsert_claims(conn, rows: list[dict]) -> None:
    cols = [c.name for c in Claim.__table__.columns if c.name != "claim_num"]
    for chunk in _chunks(rows):
        stmt = _insert(conn, Claim.__table__).values(chunk)
        conn.execute(stmt.on_conflict_do_update(
            index_elements=["claim_num"], set_={c: stmt.excluded[c] for c in cols}))


def insert_estimates(conn, rows: list[dict], ignore_duplicate_imports: bool = False) -> list[int]:
    """Append estimate rows. Returns the ids the database gave the inserted rows, in insertion
    order (ids can skip numbers, e.g. after a rolled-back insert, so they are read back)."""
    ids: list[int] = []
    for chunk in _chunks(rows):
        stmt = _insert(conn, Estimate.__table__).values(chunk)
        if ignore_duplicate_imports:
            stmt = stmt.on_conflict_do_nothing(index_elements=["claim_num", "import_key"])
        ids.extend(conn.execute(stmt.returning(Estimate.id)).scalars())
    return sorted(ids)


def init_db(engine: Engine, features: pd.DataFrame, estimates: pd.DataFrame | None,
            weights_version: int, estimates_time: datetime | None = None) -> dict:
    """Run migrations, upsert claims and import initial estimates once (repeatable).
    Needs the owner role."""
    ensure_schema(engine)
    with engine.begin() as conn:
        upsert_claims(conn, claim_rows(features))
        imported = 0
        if estimates is not None:
            known = set(features["ClaimNum"])
            est = estimates[estimates["ClaimNum"].isin(known)]
            rows = estimate_rows(est, weights_version, estimates_time or utcnow(), INITIAL_IMPORT_KEY)
            imported = len(insert_estimates(conn, rows, ignore_duplicate_imports=True))
        n_claims = conn.execute(select(func.count()).select_from(Claim)).scalar_one()
        n_est = conn.execute(select(func.count()).select_from(Estimate)).scalar_one()
    return {"claims": n_claims, "estimates_imported": imported, "estimates_total": n_est}


class _ImportModels:
    """What backend.paths reads about the models in use: the models and their data's as-of date."""

    def __init__(self, cost, complexity, data):
        self.cost, self.complexity, self._data = cost, complexity, data

    def as_of(self, model):
        # as ScoringService.as_of: models that read only the database's claims (no dates) are as of today
        data = self._data if getattr(model, "needs_clean_data", False) else type(self._data)(self._data.features[["ClaimNum"]])
        return data.as_of.date()


def queue_initial_paths(engine: Engine, data, cost, complexity, claim_nums: list[str],
                        jobs_config: str | Path | None = None) -> int:
    """Queue background jobs for the over-time paths of newly imported claims (missing ones only;
    nothing for models without paths). Workers compute them. Returns the number of jobs."""
    from backend import jobs, paths
    if not any(paths.supports_path(m, kind) for kind, m in ((paths.COST, cost), (paths.COMPLEXITY, complexity))):
        return 0
    queue = jobs.PostgresJobQueue(engine, jobs.JobSettings.load(jobs_config or jobs.DEFAULT_JOBS_CONFIG))
    with engine.begin() as conn:
        return len(paths.queue_missing(queue, conn, _ImportModels(cost, complexity, data), claim_nums))


def run_init(clean_dir: str | Path, db: str | Engine | None, config_path: str | Path,
             models_config: str | Path | None = None, cost_estimator=None, complexity_estimator=None,
             jobs_config: str | Path | None = None) -> dict:
    """Load claims, and import initial estimates: complexity and cost each from the model
    selected in config/models.yaml (separately; neither reads the other). ``db`` is an owner
    engine, or a database name (default POSTGRES_DB) to connect to as the owner role. After an
    import, the claims' over-time paths are queued for the workers (models that give them only)."""
    from models import baseline, complexity_estimators as cxe, cost_estimators as ce

    d = Path(clean_dir)
    feats = pd.read_parquet(d / "features.parquet")
    est_path = d / "estimates.parquet"
    est = pd.read_parquet(est_path) if est_path.exists() else None
    cfg = baseline.load_config(config_path)
    if est is not None:
        model = cost_estimator or ce.load_selected(models_config or ce.DEFAULT_MODELS_CONFIG)
        data = ce.ClaimData.from_clean_dir(d)
        known = est["ClaimNum"][est["ClaimNum"].isin(data.features.index)].tolist()
        est = ce.apply_cost(est[est["ClaimNum"].isin(known)], model.predict(data, known, cfg))
        cx = complexity_estimator or cxe.load_selected(models_config or ce.DEFAULT_MODELS_CONFIG)
        cx_data = data if cx.needs_clean_data else ce.ClaimData(data.features)
        est = cxe.apply_complexity(est, cx.predict(cx_data, known, cfg))
        log.info("initial estimates: cost from %s, complexity from %s", model.name, cx.name)
    when = (datetime.fromtimestamp(est_path.stat().st_mtime, timezone.utc).replace(tzinfo=None)
            if est is not None else None)
    engine = db if isinstance(db, Engine) else make_engine(db, role="owner")
    result = init_db(engine, feats, est, cfg["version"], when)
    if est is not None and result["estimates_imported"]:
        result["path_jobs"] = queue_initial_paths(engine, data, model, cx, known, jobs_config)
    log.info("database initialised: %s", result)
    return result
