"""Workers: run queued jobs (model inference and estimate writes) outside the API's requests.

    python cli.py worker [--workers N]   N worker processes, until Ctrl+C or SIGTERM
    python cli.py serve                   the API, with one worker alongside (--workers N; 0 for none)

Each worker process loads the models once, then repeatedly: gives back the jobs of workers that
stopped (recover), claims the next due job, and runs it in a job thread while its main thread
sends heartbeats and watches the time limit and shutdown.

  - Time limit: at the deadline the main thread marks the job failed (retried with backoff while
    attempts remain). The job's results are refused, because they are written only after
    verify(). If the job thread is still busy after shutdown_grace_seconds, the worker process
    exits so its supervisor starts a fresh one (in-process workers, as in tests, wait instead).
  - Shutdown (Ctrl+C, SIGTERM, the supervisor stopping, or the supervisor process gone): no new
    jobs; the current one may finish for up to shutdown_grace_seconds, then it is released (back
    to the queue, not counted as an attempt). A second signal releases it at once.
  - A worker that dies holding a job stops sending heartbeats; after lease_timeout_seconds any
    worker's recover() makes the job claimable again (counted as an attempt).
  - Log lines name jobs by id and type only; error summaries never contain claim values.
  - Signal handlers only count signals: no locks or events are touched from inside a handler, and
    the pool and its workers share plain shared-memory flags, so a process that dies can never
    leave a lock held that another process waits on.
"""
from __future__ import annotations

import logging
import math
import multiprocessing
import os
import signal
import socket
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import pandas as pd
from sqlalchemy.engine import Connection, Engine

from backend import paths
from backend.jobs import (CLAIM_PATHS, DEFAULT_JOBS_CONFIG, ESTIMATE_BATCH, RECALCULATE, TIME_LIMIT_EXCEEDED,
                          JobError, JobQueue, JobRecord, JobSettings, JobSettingsError, Lease, LeaseLost,
                          PostgresJobQueue,
                          error_summary, versions_used)
from models import baseline

log = logging.getLogger(__name__)

EXIT_STARTUP = 78        # the worker cannot start (configuration, schema, untrained model): not restarted
EXIT_STUCK = 75          # a stopped job's thread would not finish: the supervisor starts a fresh worker
BATCH_CHUNK = 500        # claims scored at a time in a batch, so the job can stop between chunks


class JobAborted(JobError):
    def __init__(self):
        super().__init__("stopped before it finished")


@dataclass
class JobContext:
    """What a running job uses: check() between steps, commit() to write its results."""
    queue: JobQueue
    lease: Lease
    engine: Engine
    abort: threading.Event = field(default_factory=threading.Event)

    def check(self) -> None:
        """Raise JobAborted once the job has been stopped (time limit or shutdown)."""
        if self.abort.is_set():
            raise JobAborted()

    def commit(self, write: Callable[[Connection], dict], versions: dict) -> dict:
        """One transaction: check the attempt still holds the job inside its time limit, write the
        results (``write`` returns the result reference), mark the job succeeded."""
        self.check()
        with self.engine.begin() as conn:
            self.queue.verify(self.lease, conn)
            result = write(conn)
            self.queue.complete(self.lease, conn, result, versions)
        return result


Handler = Callable[["Worker", JobRecord, JobContext], None]


# ---------------------------------------------------------------- job types
def run_recalculate(worker: Worker, job: JobRecord, ctx: JobContext) -> None:
    """After a weights Save: every open and reopened claim, with the settings that Save recorded
    (carried in the job, so a later Save cannot change what this job computes)."""
    svc = worker.service
    cfg = baseline.config_from_dict(job.inputs["settings"])
    tables = baseline.build_tables(svc.features, cfg)
    targets = svc.open_claims()
    ctx.check()
    scored = svc.compute(targets, cfg, tables) if targets else None

    def write(conn):
        ids = svc.append(scored, cfg["version"], conn) if scored is not None else []
        follow = paths.queue_missing(worker.queue, conn, svc, targets)
        return {"claims_recalculated": len(targets), "weights_version": int(cfg["version"]),
                "estimate_ids": ids, "path_jobs": len(follow)}
    ctx.commit(write, versions_used(svc, cfg["version"]))


def run_estimate_batch(worker: Worker, job: JobRecord, ctx: JobContext) -> None:
    """POST /estimate/batch, with the saved settings."""
    svc = worker.service
    state = svc.sync_config()
    wanted = list(job.inputs["claim_numbers"])
    known = svc.estimable(wanted)
    errors = [{"claim_number": c, "error": "claim not found"} for c in wanted if c not in set(known)]
    parts = []
    for i in range(0, len(known), BATCH_CHUNK):
        ctx.check()
        parts.append(svc.compute(known[i:i + BATCH_CHUNK], state.cfg, state.tables))
    scored = pd.concat(parts, ignore_index=True) if parts else None

    def write(conn):
        ids = svc.append(scored, state.cfg["version"], conn) if scored is not None else []
        follow = paths.queue_missing(worker.queue, conn, svc, known)
        return {"created": len(ids), "estimate_ids": ids, "errors": errors, "path_jobs": len(follow)}
    ctx.commit(write, versions_used(svc, state.cfg["version"]))


def run_claim_paths(worker: Worker, job: JobRecord, ctx: JobContext) -> None:
    """The over-time cost and complexity paths of some claims."""
    svc = worker.service
    cfg = svc.sync_config().cfg
    claims = list(job.inputs["claim_numbers"])
    rows = []
    for cn in claims:
        ctx.check()
        if cn in svc.features.index:
            rows.extend(paths.compute(svc, cn, cfg))
    ctx.commit(lambda conn: {"claims": len(claims), "paths_stored": paths.store(conn, rows, job.id)},
               versions_used(svc, cfg["version"]))


HANDLERS: dict[str, Handler] = {
    RECALCULATE: run_recalculate,
    ESTIMATE_BATCH: run_estimate_batch,
    CLAIM_PATHS: run_claim_paths,
}


# ---------------------------------------------------------------- worker
class Worker:
    """Runs jobs one at a time. ``service`` is a backend.service.ScoringService."""

    def __init__(self, queue: JobQueue, service, settings: JobSettings | None = None, worker_id: str | None = None,
                 handlers: dict[str, Handler] | None = None, exit_when_stuck: bool = False,
                 should_stop: Callable[[], bool] | None = None, should_release: Callable[[], bool] | None = None):
        self.queue = queue
        self.service = service
        self.settings = settings or queue.settings
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.handlers = dict(HANDLERS if handlers is None else handlers)
        self.exit_when_stuck = exit_when_stuck
        self.should_stop = should_stop or (lambda: False)          # e.g. the supervisor is stopping
        self.should_release = should_release or (lambda: False)    # e.g. the supervisor's second signal
        self._stop_requests = 0              # finish (or release after the grace period), then stop
        self._release_now = False            # release the current job now

    @property
    def stopping(self) -> bool:
        return self._stop_requests > 0 or self.should_stop()

    def stop(self, release: bool = False) -> None:
        """Stop after the current job. A second call (or ``release``) releases it at once. Safe in a
        signal handler: it takes no lock."""
        self._stop_requests += 1
        if release or self._stop_requests > 1:
            self._release_now = True

    # ------------------------------------------------------------ loop
    def run(self) -> None:
        log.info("worker %s started", self.worker_id)
        while not self.stopping:
            try:
                job = self.run_once()
            except Exception as e:           # the database is unreachable, say: wait and try again
                log.error("worker %s: %s; trying again", self.worker_id, error_summary(e))
                job = None
            if job is None and not self.stopping:
                time.sleep(self.settings.poll_seconds)
        log.info("worker %s stopped", self.worker_id)

    def run_once(self) -> JobRecord | None:
        """Recover stalled jobs, then claim and run one job. Returns it as it ended, or None."""
        self.queue.recover()
        lease = self.queue.claim(self.worker_id, tuple(self.handlers))
        if lease is None:
            return None
        self._supervise(lease)
        return self.queue.get(lease.job.id)

    def run_until_idle(self, max_jobs: int = 1000) -> list[JobRecord]:
        """Run jobs until none is due (tests and scripts)."""
        done: list[JobRecord] = []
        while len(done) < max_jobs and (job := self.run_once()) is not None:
            done.append(job)
        return done

    # ------------------------------------------------------------ one job
    def _supervise(self, lease: Lease) -> None:
        job, s = lease.job, self.settings
        ctx = JobContext(self.queue, lease, self.service.engine)
        thread = threading.Thread(target=self._execute, args=(self.handlers[job.job_type], job, ctx),
                                  name=f"job-{job.id}", daemon=True)
        log.info("job %s (%s) started, attempt %s of %s", job.id, job.job_type, job.attempts, job.max_attempts)
        thread.start()
        next_beat = time.monotonic() + s.heartbeat_seconds
        grace_end = math.inf
        while True:
            now = time.monotonic()
            thread.join(max(0.0, min(next_beat, lease.deadline, grace_end, now + s.poll_seconds) - now))
            if not thread.is_alive():
                return
            now = time.monotonic()
            if now >= lease.deadline:
                ctx.abort.set()
                status = self._safely(self.queue.fail, lease, TIME_LIMIT_EXCEEDED.format(s.time_limit_seconds))
                if status is not None:           # None: it committed its results just in time
                    log.warning("job %s (%s): time limit exceeded; now %s", job.id, job.job_type, status)
                self._finish(thread)
                return
            if self._release_now or self.should_release() or now >= grace_end:
                ctx.abort.set()
                status = self._safely(self.queue.release, lease)
                log.info("job %s (%s) released at shutdown; now %s", job.id, job.job_type, status)
                if not self.exit_when_stuck:
                    thread.join()
                return                                   # a worker process exits; the thread goes with it
            if self.stopping and grace_end == math.inf:
                grace_end = now + s.shutdown_grace_seconds
                log.info("job %s (%s): stopping; waiting up to %g s for it to finish",
                         job.id, job.job_type, s.shutdown_grace_seconds)
            if now >= next_beat:
                if not self._safely(self.queue.heartbeat, lease):
                    log.warning("job %s (%s): this attempt no longer holds the job", job.id, job.job_type)
                    ctx.abort.set()
                next_beat = now + s.heartbeat_seconds

    def _finish(self, thread: threading.Thread) -> None:
        """Wait for a stopped job's thread. In a worker process, give up after the grace period and
        exit so the supervisor starts a fresh worker."""
        if not self.exit_when_stuck:
            thread.join()
            return
        thread.join(self.settings.shutdown_grace_seconds)
        if thread.is_alive():
            log.error("worker %s: a stopped job did not finish; restarting the worker", self.worker_id)
            logging.shutdown()
            os._exit(EXIT_STUCK)

    @staticmethod
    def _safely(fn, *args):
        try:
            return fn(*args)
        except Exception as e:               # the lease expires and recover() deals with the job
            log.error("job queue: %s", error_summary(e))
            return None

    def _execute(self, handler: Handler, job: JobRecord, ctx: JobContext) -> None:
        try:
            handler(self, job, ctx)
            log.info("job %s (%s) succeeded", job.id, job.job_type)
        except JobAborted:
            pass                                 # the main thread has failed or released it
        except LeaseLost:
            log.warning("job %s (%s): results not written; the attempt no longer held the job",
                        job.id, job.job_type)
        except Exception as e:
            if ctx.abort.is_set():
                return
            summary = error_summary(e)
            status = self._safely(self.queue.fail, ctx.lease, summary)
            # the stack (code lines) without the exception message, which could quote claim data
            log.error("job %s (%s) failed: %s; now %s\n%s", job.id, job.job_type, summary, status,
                      "".join(traceback.format_tb(e.__traceback__)).rstrip())


# ---------------------------------------------------------------- worker processes
@dataclass(frozen=True)
class WorkerOptions:
    db: str | None = None                      # database name (default POSTGRES_DB)
    config: str = "config/weights.yaml"
    models_config: str = "config/models.yaml"
    clean_dir: str = "data/clean"
    jobs_config: str = str(DEFAULT_JOBS_CONFIG)


def build_worker(options: WorkerOptions, **kwargs) -> Worker:
    """A worker connected as the app role, with the models in config/models.yaml."""
    from backend.db import check_schema, make_engine
    from backend.service import ScoringService
    engine = make_engine(options.db, role="app")
    check_schema(engine)
    settings = JobSettings.load(options.jobs_config)
    service = ScoringService(engine, options.config, models_config=options.models_config,
                             clean_dir=options.clean_dir)
    return Worker(PostgresJobQueue(engine, settings), service, settings, **kwargs)


def _startup_message(e: Exception) -> str:
    from backend.db import SchemaNotCurrent
    from backend.settings import SettingsError
    from models.cost_estimators import ModelNotTrained
    ours = (SchemaNotCurrent, SettingsError, ModelNotTrained, FileNotFoundError, JobSettingsError)
    return str(e) if isinstance(e, ours) else error_summary(e)        # other messages could quote data


def worker_process(options: WorkerOptions, stop_flag, release_flag, index: int) -> None:
    """Entry point of one worker process (started by WorkerPool). It stops when signalled, when
    the pool stops, or when the process that started it is gone (e.g. ended by Stop-Process).
    ``stop_flag`` and ``release_flag`` are shared-memory values the pool sets (no locks)."""
    logging.basicConfig(level=logging.INFO, format=f"%(levelname)s worker-{index} %(name)s: %(message)s")
    parent = multiprocessing.parent_process()
    try:
        worker = build_worker(
            options, exit_when_stuck=True, should_release=lambda: bool(release_flag.value),
            should_stop=lambda: bool(stop_flag.value) or (parent is not None and not parent.is_alive()))
    except Exception as e:
        log.error("worker could not start: %s", _startup_message(e))
        sys.exit(EXIT_STARTUP)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):          # SIGBREAK: Ctrl+Break on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: worker.stop())
    worker.run()


class WorkerPool:
    """Starts ``count`` worker processes and restarts any that crash. stop() asks them to finish
    or release their jobs, waits, and ends any that are left."""

    def __init__(self, count: int, options: WorkerOptions, restart_delay: float = 5.0):
        self.count = count
        self.options = options
        self.restart_delay = restart_delay
        self.ctx = multiprocessing.get_context("spawn")        # the same on macOS, Linux and Windows
        self.stop_flag = self.ctx.RawValue("b", 0)     # workers finish or release their jobs, then stop
        self.release_flag = self.ctx.RawValue("b", 0)  # workers release their jobs now
        self.signals = 0                               # Ctrl+C / SIGTERM received (see handle_signals)
        self.procs: dict[int, multiprocessing.process.BaseProcess] = {}
        self.failed = False                            # a worker could not start
        self._stopping = False
        self._watcher: threading.Thread | None = None

    def _spawn(self, i: int) -> None:
        p = self.ctx.Process(target=worker_process, args=(self.options, self.stop_flag, self.release_flag, i),
                             name=f"worker-{i}")
        p.start()
        self.procs[i] = p

    def start(self) -> None:
        for i in range(self.count):
            self._spawn(i)
        log.info("started %d worker process(es)", self.count)
        self._watcher = threading.Thread(target=self._watch, name="worker-pool", daemon=True)
        self._watcher.start()

    def _pause(self, seconds: float) -> bool:
        """Sleep; True if the pool started stopping meanwhile."""
        end = time.monotonic() + seconds
        while not self._stopping and time.monotonic() < end:
            time.sleep(0.2)
        return self._stopping

    def _watch(self) -> None:
        while not self._pause(1.0):
            for i, p in list(self.procs.items()):
                if p.is_alive() or p.exitcode == 0:            # 0: it stopped when asked
                    continue
                if p.exitcode == EXIT_STARTUP:
                    log.error("worker %d could not start (see above); no worker is running", i)
                    self.failed = True
                    return
                log.warning("worker %d exited (code %s); starting a new one", i, p.exitcode)
                if self._pause(self.restart_delay):
                    return
                self._spawn(i)

    @property
    def running(self) -> bool:
        return any(p.is_alive() for p in self.procs.values())

    def handle_signals(self) -> None:
        """Count Ctrl+C / SIGTERM: wait() returns on the first; during stop() a second one makes the
        workers release their jobs at once. Installed before uvicorn runs, these are also what
        uvicorn restores, and re-raises its captured signal into, when it shuts down. The handler
        only counts: it takes no lock."""
        def on_signal(*_):
            self.signals += 1

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):          # SIGBREAK: Ctrl+Break on Windows
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), on_signal)

    def wait(self) -> None:
        """Until a signal arrives or a worker could not start."""
        while not self.signals and not self.failed:
            time.sleep(0.2)

    def stop(self, timeout: float | None = None) -> None:
        self._stopping = True
        if self._watcher is not None:                   # no restarts from here on
            self._watcher.join(5)
        self.stop_flag.value = 1
        if timeout is None:
            timeout = JobSettings.load(self.options.jobs_config).shutdown_grace_seconds + 15
        end = time.monotonic() + timeout
        for p in self.procs.values():
            while p.is_alive() and time.monotonic() < end:
                if self.signals > 1:                            # a second Ctrl+C: release now
                    self.release_flag.value = 1
                p.join(0.2)
        for i, p in self.procs.items():
            if p.is_alive():
                log.warning("worker %d did not stop in time; ending it (its job is retried later)", i)
                p.terminate()
                p.join(5)


def run_pool(count: int, options: WorkerOptions) -> int:
    """``python cli.py worker``: run until Ctrl+C or SIGTERM. Returns the exit code."""
    pool = WorkerPool(count, options)
    pool.handle_signals()
    pool.start()
    pool.wait()
    pool.stop()
    return 1 if pool.failed else 0

