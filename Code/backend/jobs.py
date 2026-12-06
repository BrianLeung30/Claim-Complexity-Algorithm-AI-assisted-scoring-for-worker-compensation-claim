"""Job queue for work too long for a request: the recalculation after a weights Save, batch
estimates, and the over-time paths of claims.

Jobs are rows in the PostgreSQL ``jobs`` table (migration 0002). The API queues them and answers
202 with the job id; workers (``python cli.py worker``, backend/worker.py) run them.

Everything else talks to the JobQueue interface, so the PostgreSQL queue can be replaced by a
managed queue (for example Amazon SQS on AWS) without changing the API or the workers. Such a
queue would keep the job records (status, result, error) in the database and use the managed
service only to deliver work: enqueue = add the record and send a message after commit;
claim = receive with a visibility timeout (the lease); heartbeat = extend the visibility;
fail = make the message visible again after the backoff, or delete it once the job has failed
for good; release = make it visible now; complete = record the result in the caller's
transaction, then delete the message.

Rules every implementation keeps:
  - one worker at a time runs a job (here: SELECT ... FOR UPDATE SKIP LOCKED);
  - each attempt has a time limit; a job past it is marked failed and retried with backoff until
    max_attempts, then it stays failed;
  - a running job whose worker stopped sending heartbeats can be claimed again after the lease
    timeout (counted as a failed attempt);
  - results are written in one transaction with the job's completion, after checking that the
    attempt still holds the job and is inside its time limit (verify, then complete), so a
    failed, timed-out or retried attempt never leaves partial or duplicate results;
  - job types in ``exclusive`` run one at a time, and a new job of a type in ``replaceable``
    replaces (cancels) the one still queued;
  - error summaries never contain claim values: only fixed texts, exception type names and
    database error codes.
"""
from __future__ import annotations

import logging
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import exists, func, insert, or_, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from backend.db import ROOT, Job

log = logging.getLogger(__name__)

DEFAULT_JOBS_CONFIG = ROOT / "config" / "jobs.yaml"

QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED = "queued", "running", "succeeded", "failed", "cancelled"
STATUSES = (QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED)
FINISHED = (SUCCEEDED, FAILED, CANCELLED)

# job types
RECALCULATE = "recalculate"          # after a weights Save: every open and reopened claim
ESTIMATE_BATCH = "estimate_batch"    # POST /estimate/batch
CLAIM_PATHS = "claim_paths"          # the over-time cost and complexity paths of some claims
JOB_TYPES = (RECALCULATE, ESTIMATE_BATCH, CLAIM_PATHS)

# claim order: higher first, then oldest first
PRIORITY_INTERACTIVE = 10            # someone is waiting on the page (an over-time card)
PRIORITY_NORMAL = 0
PRIORITY_BACKGROUND = -10            # paths filled in after estimates were made

TIME_LIMIT_EXCEEDED = "time limit of {:g} s exceeded"
WORKER_LOST = "worker stopped responding"
REPLACED = "replaced by a newer request"


# ---------------------------------------------------------------- settings
class JobSettingsError(ValueError):
    pass


@dataclass(frozen=True)
class JobSettings:
    """config/jobs.yaml."""
    time_limit_seconds: float = 600.0
    max_attempts: int = 3
    retry_backoff_seconds: float = 30.0
    retry_backoff_max_seconds: float = 600.0
    heartbeat_seconds: float = 10.0
    lease_timeout_seconds: float = 60.0
    poll_seconds: float = 1.0
    shutdown_grace_seconds: float = 30.0
    path_chunk_claims: int = 25

    _INTS = ("max_attempts", "path_chunk_claims")

    def __post_init__(self):
        for f in fields(self):
            if getattr(self, f.name) <= 0:
                raise JobSettingsError(f"job setting {f.name} must be greater than 0")
        if self.lease_timeout_seconds < 2 * self.heartbeat_seconds:
            raise JobSettingsError("job setting lease_timeout_seconds must be at least twice heartbeat_seconds")
        if self.retry_backoff_max_seconds < self.retry_backoff_seconds:
            raise JobSettingsError("job setting retry_backoff_max_seconds must not be below retry_backoff_seconds")

    @classmethod
    def load(cls, path: str | Path = DEFAULT_JOBS_CONFIG) -> JobSettings:
        raw = yaml.safe_load(Path(path).read_text()) or {}
        names = {f.name for f in fields(cls)}
        unknown = set(raw) - names
        if unknown:
            raise JobSettingsError(f"unknown job settings in {path}: {sorted(unknown)}")
        values = {}
        for k, entry in raw.items():
            v = entry["value"] if isinstance(entry, dict) else entry
            values[k] = int(v) if k in cls._INTS else float(v)
        return cls(**values)

    def backoff(self, attempts: int) -> float:
        """Seconds to wait before the next attempt, after ``attempts`` failed ones."""
        return min(self.retry_backoff_seconds * 2 ** max(attempts - 1, 0), self.retry_backoff_max_seconds)


# ---------------------------------------------------------------- records
def _ts(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(timespec="seconds") + "Z"


@dataclass(frozen=True)
class JobRecord:
    id: int
    job_type: str
    status: str
    priority: int
    inputs: dict
    result: dict | None
    error_summary: str | None
    attempts: int
    max_attempts: int
    dedupe_key: str | None
    replaced_by: int | None
    weights_version: int | None
    cost_model: str | None
    cost_model_version: str | None
    complexity_model: str | None
    complexity_model_version: str | None
    worker_id: str | None
    created_at: datetime
    run_after: datetime
    started_at: datetime | None
    heartbeat_at: datetime | None
    deadline_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_row(cls, row) -> JobRecord:
        m = row._mapping
        return cls(**{f.name: m[f.name] for f in fields(cls)})

    @property
    def finished(self) -> bool:
        return self.status in FINISHED

    def public(self) -> dict:
        """What the API returns: status, attempts, times, versions used and the result reference.
        Inputs are left out (a recalculation carries the whole settings file)."""
        claims = self.inputs.get("claim_numbers") if isinstance(self.inputs, dict) else None
        model = lambda name, version: None if name is None else {"name": name, "version": version}  # noqa: E731
        return {
            "id": self.id, "type": self.job_type, "status": self.status,
            "attempts": self.attempts, "max_attempts": self.max_attempts,
            "claims": None if claims is None else len(claims),
            "created_at": _ts(self.created_at), "started_at": _ts(self.started_at),
            "finished_at": _ts(self.finished_at),
            "retry_at": _ts(self.run_after) if self.status == QUEUED and self.attempts else None,
            "error": self.error_summary, "replaced_by": self.replaced_by,
            "weights_version": self.weights_version,
            "models": {"cost": model(self.cost_model, self.cost_model_version),
                       "complexity": model(self.complexity_model, self.complexity_model_version)},
            "result": self.result,
        }


@dataclass(frozen=True)
class Lease:
    """One attempt at one job, held by one worker. ``deadline`` is on time.monotonic()."""
    job: JobRecord
    token: str
    worker_id: str
    deadline: float


# ---------------------------------------------------------------- errors
class JobError(Exception):
    """A failure whose message is a fixed text, safe to store as the error summary."""


class LeaseLost(JobError):
    def __init__(self):
        super().__init__("this attempt no longer holds the job")


class TimeLimitExceeded(JobError):
    def __init__(self, seconds: float):
        super().__init__(TIME_LIMIT_EXCEEDED.format(seconds))


class JobNotFound(KeyError):
    pass


class NotCancellable(JobError):
    def __init__(self, status: str):
        self.status = status
        super().__init__(f"only a queued job can be cancelled; this one is {status}")


def error_summary(exc: BaseException) -> str:
    """A short description of a failure that never includes claim values. Exception messages
    are left out (they can quote a claim number or a value): only our own fixed texts, the
    exception type, and for database errors the SQLSTATE and constraint name."""
    if isinstance(exc, JobError):
        return str(exc)
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate:
        diag = getattr(orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None) if diag is not None else None
        return f"{type(orig).__name__} (SQLSTATE {sqlstate}{f', constraint {constraint}' if constraint else ''})"
    return type(exc).__name__


# ---------------------------------------------------------------- interface
class JobQueue(ABC):
    """What the API and the workers use. ``conn`` arguments are the caller's open transaction:
    the change commits or rolls back with it."""
    settings: JobSettings

    @abstractmethod
    def enqueue(self, job_type: str, inputs: dict, *, priority: int = PRIORITY_NORMAL,
                dedupe_key: str | None = None, weights_version: int | None = None,
                conn: Connection | None = None) -> JobRecord:
        """Queue a job. With ``dedupe_key``, a queued or running job with the same key is
        returned instead of a new one. A type in ``replaceable`` cancels its queued job."""

    @abstractmethod
    def claim(self, worker_id: str, job_types: tuple[str, ...] | None = None) -> Lease | None:
        """Start the next job that is due, or None. Never gives one job to two workers."""

    @abstractmethod
    def heartbeat(self, lease: Lease) -> bool:
        """Confirm the worker is alive; False if the attempt no longer holds the job."""

    @abstractmethod
    def verify(self, lease: Lease, conn: Connection) -> None:
        """Lock the job in ``conn``; raise LeaseLost or TimeLimitExceeded unless the attempt
        still holds it and is inside its time limit. Call before writing results."""

    @abstractmethod
    def complete(self, lease: Lease, conn: Connection, result: dict, versions: dict) -> JobRecord:
        """Mark the job succeeded in ``conn``, the transaction holding its results."""

    @abstractmethod
    def fail(self, lease: Lease, summary: str) -> str | None:
        """End a failed attempt: queue a retry after the backoff, or fail for good after
        max_attempts. Returns the new status, or None if the attempt no longer held the job."""

    @abstractmethod
    def release(self, lease: Lease) -> str | None:
        """Give the job back without counting the attempt (worker shutting down)."""

    @abstractmethod
    def recover(self) -> int:
        """Retry or fail running jobs whose worker stopped responding. Returns how many."""

    @abstractmethod
    def cancel(self, job_id: int) -> JobRecord:
        """Cancel a queued job (JobNotFound, NotCancellable)."""

    @abstractmethod
    def get(self, job_id: int) -> JobRecord | None: ...

    @abstractmethod
    def list(self, limit: int = 50, status: str | None = None, job_type: str | None = None) -> list[JobRecord]:
        """Most recent first."""


# ---------------------------------------------------------------- PostgreSQL
class PostgresJobQueue(JobQueue):
    def __init__(self, engine: Engine, settings: JobSettings | None = None,
                 exclusive: tuple[str, ...] = (RECALCULATE,), replaceable: tuple[str, ...] = (RECALCULATE,)):
        self.engine = engine
        self.settings = settings or JobSettings()
        self.exclusive = tuple(exclusive)
        self.replaceable = tuple(replaceable)
        self.t = Job.__table__

    # ------------------------------------------------------------ queueing
    def enqueue(self, job_type, inputs, *, priority=PRIORITY_NORMAL, dedupe_key=None, weights_version=None,
                conn=None) -> JobRecord:
        if conn is None:
            with self.engine.begin() as c:
                return self._enqueue(c, job_type, inputs, priority, dedupe_key, weights_version)
        return self._enqueue(conn, job_type, inputs, priority, dedupe_key, weights_version)

    def _active(self, conn, dedupe_key):
        t = self.t
        row = conn.execute(select(t).where(t.c.dedupe_key == dedupe_key, t.c.status.in_((QUEUED, RUNNING)))).first()
        return None if row is None else JobRecord.from_row(row)

    def _enqueue(self, conn, job_type, inputs, priority, dedupe_key, weights_version) -> JobRecord:
        t = self.t
        if job_type not in JOB_TYPES:
            raise ValueError(f"unknown job type {job_type!r}")
        if dedupe_key is not None and (found := self._active(conn, dedupe_key)) is not None:
            return found
        replaced = []
        if job_type in self.replaceable:
            replaced = conn.execute(
                update(t).where(t.c.job_type == job_type, t.c.status == QUEUED)
                .values(status=CANCELLED, finished_at=func.now(), error_summary=REPLACED).returning(t.c.id)
            ).scalars().all()
        try:
            with conn.begin_nested():                       # a savepoint: a lost race leaves the rest intact
                row = conn.execute(insert(t).values(
                    job_type=job_type, status=QUEUED, priority=int(priority), inputs=inputs, attempts=0,
                    max_attempts=self.settings.max_attempts, dedupe_key=dedupe_key,
                    weights_version=weights_version).returning(t)).one()
        except IntegrityError:
            # a concurrent request queued the same job first (unique dedupe key)
            if dedupe_key is None or (found := self._active(conn, dedupe_key)) is None:
                raise
            return found
        if replaced:
            conn.execute(update(t).where(t.c.id.in_(replaced)).values(replaced_by=row.id))
        return JobRecord.from_row(row)

    # ------------------------------------------------------------ running
    def claim(self, worker_id, job_types=None) -> Lease | None:
        t = self.t
        cond = [t.c.status == QUEUED, t.c.run_after <= func.now()]
        if job_types is not None:
            cond.append(t.c.job_type.in_(job_types))
        if self.exclusive:
            other = t.alias("other")
            busy = exists().where(other.c.job_type == t.c.job_type, other.c.status == RUNNING)
            cond.append(or_(t.c.job_type.not_in(self.exclusive), ~busy))
        pick = (select(t.c.id).where(*cond).order_by(t.c.priority.desc(), t.c.id).limit(1)
                .with_for_update(skip_locked=True))
        token = uuid.uuid4().hex
        limit = self.settings.time_limit_seconds
        try:
            with self.engine.begin() as conn:
                job_id = conn.execute(pick).scalar()
                if job_id is None:
                    return None
                row = conn.execute(update(t).where(t.c.id == job_id).values(
                    status=RUNNING, attempts=t.c.attempts + 1, started_at=func.now(), heartbeat_at=func.now(),
                    deadline_at=func.now() + timedelta(seconds=limit), finished_at=None,
                    worker_id=worker_id, lease_token=token).returning(t)).one()
        except IntegrityError:
            return None                                       # another worker started the exclusive job first
        return Lease(JobRecord.from_row(row), token, worker_id, time.monotonic() + limit)

    def _held(self, lease: Lease):
        t = self.t
        return (t.c.id == lease.job.id) & (t.c.lease_token == lease.token) & (t.c.status == RUNNING)

    def heartbeat(self, lease) -> bool:
        with self.engine.begin() as conn:
            n = conn.execute(update(self.t).where(self._held(lease)).values(heartbeat_at=func.now())).rowcount
        return n == 1

    def verify(self, lease, conn) -> None:
        t = self.t
        row = conn.execute(select(t.c.status, t.c.lease_token, (t.c.deadline_at > func.now()).label("in_time"))
                           .where(t.c.id == lease.job.id).with_for_update()).first()
        if row is None or row.status != RUNNING or row.lease_token != lease.token:
            raise LeaseLost()
        if not row.in_time:
            raise TimeLimitExceeded(self.settings.time_limit_seconds)

    def complete(self, lease, conn, result, versions) -> JobRecord:
        row = conn.execute(update(self.t).where(self._held(lease)).values(
            status=SUCCEEDED, result=result, error_summary=None, finished_at=func.now(), lease_token=None,
            heartbeat_at=None, **versions).returning(self.t)).first()
        if row is None:
            raise LeaseLost()
        return JobRecord.from_row(row)

    def _end_attempt(self, conn, row, summary: str | None, counted: bool) -> str:
        """Move a running job on after an attempt that wrote nothing. ``counted=False`` (released)
        gives the attempt back."""
        t = self.t
        attempts = row.attempts if counted else max(row.attempts - 1, 0)
        newer = None
        if row.job_type in self.replaceable:
            newer = conn.execute(select(t.c.id).where(t.c.job_type == row.job_type, t.c.status == QUEUED,
                                                      t.c.id != row.id)).scalar()
        if newer is not None:
            status, extra = CANCELLED, {"finished_at": func.now(), "replaced_by": newer}
        elif counted and attempts >= row.max_attempts:
            status, extra = FAILED, {"finished_at": func.now()}
        else:
            wait = self.settings.backoff(attempts) if counted else 0.0
            status, extra = QUEUED, {"run_after": func.now() + timedelta(seconds=wait)}
        if summary is not None:
            extra["error_summary"] = summary
        conn.execute(update(t).where(t.c.id == row.id).values(
            status=status, attempts=attempts, lease_token=None, heartbeat_at=None, deadline_at=None, **extra))
        return status

    def _end_held(self, lease: Lease, summary: str | None, counted: bool) -> str | None:
        t = self.t
        for attempt in range(2):                              # once more if a concurrent Save raced us
            try:
                with self.engine.begin() as conn:
                    row = conn.execute(select(t).where(self._held(lease)).with_for_update()).first()
                    return None if row is None else self._end_attempt(conn, row, summary, counted)
            except IntegrityError:
                if attempt:
                    raise
        return None

    def fail(self, lease, summary) -> str | None:
        return self._end_held(lease, summary, counted=True)

    def release(self, lease) -> str | None:
        return self._end_held(lease, None, counted=False)

    def recover(self) -> int:
        t = self.t
        stale = func.now() - timedelta(seconds=self.settings.lease_timeout_seconds)
        overdue = (t.c.deadline_at < stale).label("overdue")
        n = 0
        with self.engine.begin() as conn:
            rows = conn.execute(select(t, overdue).where(
                t.c.status == RUNNING, or_(t.c.heartbeat_at < stale, t.c.deadline_at < stale))
                .with_for_update(skip_locked=True)).all()
            for row in rows:
                summary = (TIME_LIMIT_EXCEEDED.format(self.settings.time_limit_seconds) if row.overdue
                           else WORKER_LOST)
                status = self._end_attempt(conn, row, summary, counted=True)
                log.warning("job %s: %s; now %s", row.id, summary, status)
                n += 1
        return n

    # ------------------------------------------------------------ reading and cancelling
    def cancel(self, job_id) -> JobRecord:
        t = self.t
        with self.engine.begin() as conn:
            row = conn.execute(update(t).where(t.c.id == job_id, t.c.status == QUEUED).values(
                status=CANCELLED, finished_at=func.now(), error_summary="cancelled").returning(t)).first()
            if row is not None:
                return JobRecord.from_row(row)
            current = conn.execute(select(t.c.status).where(t.c.id == job_id)).scalar()
        if current is None:
            raise JobNotFound(job_id)
        raise NotCancellable(current)

    def get(self, job_id) -> JobRecord | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(self.t).where(self.t.c.id == job_id)).first()
        return None if row is None else JobRecord.from_row(row)

    def list(self, limit=50, status=None, job_type=None) -> list[JobRecord]:
        t = self.t
        q = select(t).order_by(t.c.id.desc()).limit(limit)
        if status is not None:
            q = q.where(t.c.status == status)
        if job_type is not None:
            q = q.where(t.c.job_type == job_type)
        with self.engine.connect() as conn:
            return [JobRecord.from_row(r) for r in conn.execute(q)]


def versions_used(svc: Any, weights_version: int | None) -> dict:
    """The model and weights versions a job used (columns of the jobs table)."""
    from backend.paths import model_build
    return {"weights_version": weights_version,
            "cost_model": svc.cost.name, "cost_model_version": model_build(svc.cost),
            "complexity_model": svc.complexity.name, "complexity_model_version": model_build(svc.complexity)}
