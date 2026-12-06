"""The job queue, workers, job endpoints and stored over-time paths (backend/jobs.py,
backend/worker.py, backend/paths.py). Synthetic data and fake models only, in the session's
throwaway PostgreSQL database (tests/conftest.py)."""
from __future__ import annotations

import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from backend import db, paths
from backend import jobs as jq
from backend.api import create_app
from backend.worker import Worker
from models import baseline
from models import complexity_estimators as cxe
from models import cost_estimators as ce
from models.complexity_estimators.base import weighted
from models.complexity_estimators.lookup import LookupComplexityEstimator
from models.cost_estimators.lookup import LookupCostEstimator
from tests.conftest import ROOT, run_jobs

FAST = {"heartbeat_seconds": 0.1, "lease_timeout_seconds": 1.0, "poll_seconds": 0.05,
        "retry_backoff_seconds": 0.05, "retry_backoff_max_seconds": 0.2, "shutdown_grace_seconds": 5.0}
NEW_W = {"duration": 0.7, "medical_intensity": 0.1, "time_loss": 0.1, "legal": 0.1}


def fast(**kw) -> jq.JobSettings:
    return jq.JobSettings(**{**FAST, **kw})


# ---------------------------------------------------------------- fake models with over-time paths
class PathCost(LookupCostEstimator):
    """Lookup cost estimates, plus a made-up two-day path per claim."""
    name, version = "fake_path_cost", "t1"

    def __init__(self):
        super().__init__()
        self.report = {"trained_at": "2026-01-01T00:00:00Z"}
        self.calls: Counter = Counter()

    def predict_path(self, data, claim_num, cfg, as_of=None):
        self.calls[claim_num] += 1
        return pd.DataFrame({"day": [0, 30], "low": [100.0, 200.0], "median": [500.0, 600.0],
                             "high": [900.0, 1000.0], "mean": [550.0, float("nan")],
                             "details": [{"p_zero": 0.1}, {"p_zero": 0.2}], "out_of_sample": [False, False]})


class PathComplexity(LookupComplexityEstimator):
    """Lookup complexity estimates, plus a made-up path whose sub-scores depend on the claim."""
    name, version = "fake_path_complexity", "t1"

    def __init__(self):
        super().__init__()
        self.calls: Counter = Counter()

    def predict_path(self, data, claim_num, cfg, as_of=None):
        self.calls[claim_num] += 1
        n = float(int(claim_num.split()[-1]) % 50)
        rows = [{"day": d, "subscores": {"duration": n + d, "medical_intensity": 20.0, "time_loss": 70.0, "legal": 5.0},
                 "details": {"p_time_loss": 0.3}, "out_of_sample": False} for d in (0, 30)]
        sub = pd.DataFrame([{f"subscore_{k}": v for k, v in r["subscores"].items()} for r in rows])
        for r, s in zip(rows, weighted(sub, cfg["weights"])):
            r["score"] = float(s)
        return {"rows": rows, "actual": None}


def write_jobs_config(path, **kw):
    path.write_text(yaml.safe_dump({k: {"value": v} for k, v in {**FAST, **kw}.items()}))
    return path


@pytest.fixture
def env(tmp_path, feats, pg):
    for name in ("weights.yaml", "workload.yaml"):
        shutil.copy(ROOT / "config" / name, tmp_path / name)
    cfg = baseline.load_config(tmp_path / "weights.yaml")
    cost, cx = PathCost(), PathComplexity()
    nums = list(feats["ClaimNum"])
    est = baseline.score(feats, baseline.build_tables(feats, cfg), cfg)
    est = ce.apply_cost(est, cost.predict(ce.ClaimData(feats), nums, cfg))
    est = cxe.apply_complexity(est, cx.predict(ce.ClaimData(feats), nums, cfg))
    db.init_db(pg.owner, feats, est, cfg["version"])
    app = create_app(pg.app, tmp_path / "weights.yaml", tmp_path / "workload.yaml", cost_estimator=cost,
                     complexity_estimator=cx, clean_dir=tmp_path / "no-clean-data",
                     jobs_config=write_jobs_config(tmp_path / "jobs.yaml"))
    open_ = feats.loc[feats["Status"].isin(db.OPEN_STATUSES), "ClaimNum"].tolist()
    return SimpleNamespace(client=TestClient(app), app=app, svc=app.state.service, queue=app.state.queue, pg=pg,
                           feats=feats, tmp=tmp_path, cost=cost, cx=cx, open=open_, cn=open_[0])


def n_estimates(engine, where=None) -> int:
    q = select(func.count()).select_from(db.Estimate)
    if where is not None:
        q = q.where(where)
    with engine.connect() as conn:
        return conn.execute(q).scalar_one()


def backdate(pg, job_id, **columns):
    """Move a job's times into the past (as the owner role), as if time had passed."""
    with pg.owner.begin() as conn:
        conn.execute(update(db.Job).where(db.Job.id == job_id).values(**columns))


# ---------------------------------------------------------------- claiming
def test_concurrent_workers_never_share_a_job(env):
    ids = {env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [f"x{i}"]}).id for i in range(60)}
    taken: list[list[int]] = [[] for _ in range(6)]
    start = threading.Barrier(6)

    def grab(k):
        q = jq.PostgresJobQueue(env.pg.app, fast())
        start.wait()
        while (lease := q.claim(f"worker-{k}")) is not None:
            taken[k].append(lease.job.id)

    threads = [threading.Thread(target=grab, args=(k,)) for k in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    every = [i for t in taken for i in t]
    assert len(every) == len(set(every)) == len(ids) and set(every) == ids      # each job once, none twice
    assert sum(1 for t in taken if t) > 1                                        # several workers took jobs
    with env.pg.owner.connect() as conn:
        rows = conn.execute(select(db.Job.worker_id, db.Job.attempts).where(db.Job.id.in_(ids))).all()
    assert all(a == 1 for _, a in rows)
    assert {w for w, _ in rows} == {f"worker-{k}" for k, t in enumerate(taken) if t}


def test_a_locked_job_is_skipped_not_waited_for(env):
    first = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": ["a"]})
    second = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": ["b"]})
    with env.pg.app.begin() as conn:                     # another transaction holds the first job
        conn.execute(select(db.Job.id).where(db.Job.id == first.id).with_for_update())
        lease = env.queue.claim("w")
        assert lease is not None and lease.job.id == second.id
    assert env.queue.claim("w").job.id == first.id


def test_jobs_run_by_priority_then_age(env):
    low = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": ["a"]}, priority=jq.PRIORITY_BACKGROUND)
    normal = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": ["b"]})
    urgent = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": ["c"]}, priority=jq.PRIORITY_INTERACTIVE)
    assert [env.queue.claim("w").job.id for _ in range(3)] == [urgent.id, normal.id, low.id]


# ---------------------------------------------------------------- time limit, retries, recovery
def test_a_job_past_its_time_limit_is_marked_failed_and_writes_nothing(env):
    settings = fast(time_limit_seconds=1.0, max_attempts=1)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    job = queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": [env.cn]})
    before = n_estimates(env.pg.owner)

    def slow(worker, job, ctx):                          # ignores ctx.check(): runs past the limit
        scored = worker.service.compute([env.cn])
        time.sleep(1.5)
        ctx.commit(lambda conn: {"estimate_ids": worker.service.append(scored, 1, conn)}, {})

    ended = Worker(queue, env.svc, settings, handlers={jq.ESTIMATE_BATCH: slow}).run_once()
    assert ended.id == job.id and ended.status == "failed" and ended.error_summary == "time limit of 1 s exceeded"
    assert n_estimates(env.pg.owner) == before          # the late results were refused


def test_results_after_the_deadline_are_refused_by_the_database(env):
    queue = jq.PostgresJobQueue(env.pg.app, fast(time_limit_seconds=1.0))
    queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    lease = queue.claim("w")
    time.sleep(1.1)
    with pytest.raises(jq.TimeLimitExceeded):
        with env.pg.app.begin() as conn:
            queue.verify(lease, conn)


def test_a_timed_out_job_is_retried_with_backoff(env):
    settings = fast(time_limit_seconds=1.0, max_attempts=2)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})

    def loop(worker, job, ctx):                          # cooperative: stops when told
        while True:
            ctx.check()
            time.sleep(0.02)

    ended = Worker(queue, env.svc, settings, handlers={jq.CLAIM_PATHS: loop}).run_once()
    assert ended.status == "queued" and ended.attempts == 1 and ended.error_summary.startswith("time limit")
    assert ended.public()["retry_at"] is not None


def test_failed_jobs_retry_then_stay_failed_without_claim_values_in_the_error(env):
    settings = fast(max_attempts=3)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    job = queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": [env.cn]})
    attempts = []

    def broken(worker, job, ctx):
        attempts.append(job.attempts)
        raise ValueError(f"cannot score {env.cn}: value 1234.56")       # a message quoting claim data

    w = Worker(queue, env.svc, settings, handlers={jq.ESTIMATE_BATCH: broken})
    seen = []
    for _ in range(3):
        time.sleep(0.25)                                 # past the backoff
        seen.append(w.run_once())
    assert [j.status for j in seen] == ["queued", "queued", "failed"] and attempts == [1, 2, 3]
    final = queue.get(job.id)
    assert final.attempts == 3 and final.error_summary == "ValueError" and final.finished_at is not None
    assert env.cn not in final.error_summary and "1234" not in final.error_summary
    time.sleep(0.25)
    assert w.run_once() is None                          # failed for good: never claimed again
    assert [settings.backoff(n) for n in (1, 2, 3, 4)] == [0.05, 0.1, 0.2, 0.2]   # doubles, up to the cap


def test_a_retry_can_succeed(env):
    settings = fast(max_attempts=3)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    job = queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})

    def flaky(worker, job, ctx):
        if job.attempts == 1:
            raise RuntimeError("first attempt fails")
        ctx.commit(lambda conn: {"ok": True}, {})

    w = Worker(queue, env.svc, settings, handlers={jq.CLAIM_PATHS: flaky})
    assert w.run_once().status == "queued"
    time.sleep(0.1)
    ended = w.run_once()
    assert ended.status == "succeeded" and ended.attempts == 2 and ended.result == {"ok": True}
    assert ended.error_summary is None and queue.get(job.id).status == "succeeded"


def test_a_failed_attempt_leaves_no_partial_estimates(env):
    settings = fast(max_attempts=2)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": env.open[:5]})
    before = n_estimates(env.pg.owner)

    def half(worker, job, ctx):
        scored = worker.service.compute(env.open[:5])

        def write(conn):
            worker.service.append(scored, 1, conn)       # rows written...
            raise RuntimeError("then the attempt fails")  # ...and rolled back with the job's transaction
        ctx.commit(write, {})

    ended = Worker(queue, env.svc, settings, handlers={jq.ESTIMATE_BATCH: half}).run_once()
    assert ended.status == "queued" and ended.error_summary == "RuntimeError"
    assert n_estimates(env.pg.owner) == before
    time.sleep(0.1)
    assert Worker(queue, env.svc, settings).run_once().status == "succeeded"      # the real job, retried
    assert n_estimates(env.pg.owner) == before + 5                                 # once, not twice


def test_a_job_whose_worker_died_is_claimed_again_and_the_dead_worker_cannot_write(env):
    job = env.queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": [env.cn]})
    dead = env.queue.claim("dead-worker")                # took the job, then stopped (no heartbeat)
    assert env.queue.claim("other") is None              # not claimable while its lease is fresh
    assert env.queue.recover() == 0
    backdate(env.pg, job.id, heartbeat_at=func.now() - timedelta(minutes=2))
    assert env.queue.recover() == 1                      # claimable again after the retry wait
    before = n_estimates(env.pg.owner)
    time.sleep(0.1)
    ended = Worker(env.queue, env.svc, worker_id="other").run_once()
    assert ended.id == job.id and ended.status == "succeeded" and ended.attempts == 2
    assert ended.worker_id == "other" and ended.error_summary is None
    assert n_estimates(env.pg.owner) == before + 1
    with pytest.raises(jq.LeaseLost):                    # the old attempt's late results are refused
        with env.pg.app.begin() as conn:
            env.queue.verify(dead, conn)
    assert env.queue.heartbeat(dead) is False


def test_a_job_that_keeps_losing_its_worker_ends_failed(env):
    queue = jq.PostgresJobQueue(env.pg.app, fast(max_attempts=1))
    job = queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    queue.claim("dead-worker")
    backdate(env.pg, job.id, heartbeat_at=func.now() - timedelta(minutes=2))
    assert queue.recover() == 1
    ended = queue.get(job.id)
    assert ended.status == "failed" and ended.error_summary == "worker stopped responding"


# ---------------------------------------------------------------- shutdown
def test_shutdown_lets_the_current_job_finish(env):
    started = threading.Event()

    def slow_ok(worker, job, ctx):
        started.set()
        time.sleep(0.5)
        ctx.commit(lambda conn: {"ok": True}, {})

    job = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    w = Worker(env.queue, env.svc, handlers={jq.CLAIM_PATHS: slow_ok})
    t = threading.Thread(target=w.run)
    t.start()
    assert started.wait(10)
    w.stop()
    t.join(10)
    assert not t.is_alive() and env.queue.get(job.id).status == "succeeded"


@pytest.mark.parametrize("second_stop", [False, True])
def test_shutdown_releases_a_job_that_does_not_finish(env, second_stop):
    settings = fast(shutdown_grace_seconds=0.3 if not second_stop else 30.0)
    queue = jq.PostgresJobQueue(env.pg.app, settings)
    started = threading.Event()

    def endless(worker, job, ctx):
        started.set()
        while True:
            ctx.check()
            time.sleep(0.02)

    job = queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": [env.cn]})
    w = Worker(queue, env.svc, settings, handlers={jq.ESTIMATE_BATCH: endless})
    t = threading.Thread(target=w.run)
    t.start()
    assert started.wait(10)
    t0 = time.monotonic()
    w.stop()
    if second_stop:                                      # a second signal releases at once
        w.stop()
    t.join(10)
    assert not t.is_alive() and time.monotonic() - t0 < 5
    back = queue.get(job.id)
    assert back.status == "queued" and back.attempts == 0 and back.error_summary is None   # not counted
    assert queue.claim("next").job.id == job.id          # another worker can take it straight away


# ---------------------------------------------------------------- cancelling and the job endpoints
def test_cancel_a_queued_job_only(env):
    c = env.client
    job = env.queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": [env.cn]})
    r = c.post(f"/jobs/{job.id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["finished_at"]
    assert Worker(env.queue, env.svc).run_once() is None                 # nothing left to run
    assert c.post(f"/jobs/{job.id}/cancel").status_code == 409          # already cancelled
    running = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    env.queue.claim("w")
    r = c.post(f"/jobs/{running.id}/cancel")
    assert r.status_code == 409 and "running" in r.json()["detail"]
    assert c.post("/jobs/999999/cancel").status_code == 404


def test_job_endpoints_list_and_show_jobs(env):
    c = env.client
    a = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    b = env.queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": env.open[:3]})
    assert [j["id"] for j in c.get("/jobs").json()["items"]] == [b.id, a.id]           # newest first
    assert [j["id"] for j in c.get("/jobs", params={"type": "estimate_batch"}).json()["items"]] == [b.id]
    assert c.get("/jobs", params={"status": "succeeded"}).json()["items"] == []
    assert [j["id"] for j in c.get("/jobs", params={"limit": 1}).json()["items"]] == [b.id]
    j = c.get(f"/jobs/{b.id}").json()
    assert j["type"] == "estimate_batch" and j["status"] == "queued" and j["claims"] == 3
    assert j["attempts"] == 0 and j["max_attempts"] == 3 and j["created_at"].endswith("Z")
    assert "inputs" not in j and "lease_token" not in j
    assert c.get("/jobs/999999").status_code == 404
    for bad in ("/jobs/0", "/jobs/abc", "/jobs?status=paused", "/jobs?type=train", "/jobs?limit=0"):
        assert c.get(bad).status_code == 422, bad


def test_job_records_the_versions_used(env):
    r = env.client.post("/estimate/batch", json={"claim_numbers": env.open[:2]})
    run_jobs(env.app)
    j = env.client.get(f"/jobs/{r.json()['job']['id']}").json()
    assert j["status"] == "succeeded" and j["weights_version"] == 1
    assert j["models"] == {"cost": {"name": "fake_path_cost", "version": "t1+2026-01-01T00:00:00Z"},
                           "complexity": {"name": "fake_path_complexity", "version": "t1"}}
    assert j["result"]["created"] == 2 and len(j["result"]["estimate_ids"]) == 2
    assert [x["claim_number"] for x in j["results"]] == env.open[:2]


# ---------------------------------------------------------------- weights Save
def test_save_records_the_weights_at_once_and_estimates_appear_after_the_job(env):
    c, owner = env.client, env.pg.owner
    before = n_estimates(owner)
    r = c.put("/weights", json=NEW_W)
    assert r.status_code == 202 and r.headers["location"] == f"/jobs/{r.json()['job']['id']}"
    body = r.json()
    assert body["settings"]["version"] == 2 and body["job"]["type"] == "recalculate"
    assert body["job"]["status"] == "queued" and body["job"]["weights_version"] == 2
    assert c.get("/weights").json()["version"] == 2                                   # recorded right away
    assert baseline.load_config(env.tmp / "weights.yaml")["weights"]["duration"] == pytest.approx(0.7)
    assert n_estimates(owner) == before                                               # nothing yet
    ran = run_jobs(env.app)
    assert ran[0].id == body["job"]["id"] and ran[0].status == "succeeded"
    j = c.get(f"/jobs/{body['job']['id']}").json()
    assert j["result"]["claims_recalculated"] == len(env.open) and j["weights_version"] == 2
    assert n_estimates(owner, db.Estimate.weights_version == 2) == len(env.open)
    assert c.get(f"/claims/{env.cn}").json()["latest_estimate"]["weights_version"] == 2


def test_a_newer_save_replaces_a_queued_recalculation(env):
    c, owner = env.client, env.pg.owner
    first = c.put("/weights", json=NEW_W).json()["job"]
    second = c.put("/weights", json={"duration": 0.1, "medical_intensity": 0.1, "time_loss": 0.1, "legal": 0.7}).json()["job"]
    old = c.get(f"/jobs/{first['id']}").json()
    assert old["status"] == "cancelled" and old["replaced_by"] == second["id"]
    assert old["error"] == "replaced by a newer request"
    ran = run_jobs(env.app)
    assert [j.job_type for j in ran if j.job_type == jq.RECALCULATE] == [jq.RECALCULATE]   # one recalculation
    assert n_estimates(owner, db.Estimate.weights_version == 2) == 0
    assert n_estimates(owner, db.Estimate.weights_version == 3) == len(env.open)
    assert c.get("/weights").json()["version"] == 3


def test_only_one_recalculation_runs_at_a_time(env):
    c = env.client
    first = c.put("/weights", json=NEW_W).json()["job"]
    running = env.queue.claim("w1", (jq.RECALCULATE,))
    assert running.job.id == first["id"]
    second = c.put("/weights", json={"duration": 1, "medical_intensity": 1, "time_loss": 1, "legal": 2}).json()["job"]
    assert c.get(f"/jobs/{first['id']}").json()["status"] == "running"     # a running one is not replaced
    assert env.queue.claim("w2", (jq.RECALCULATE,)) is None               # the newer one waits
    other = env.queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [env.cn]})
    assert env.queue.claim("w2").job.id == other.id                       # other work still runs
    with pytest.raises(IntegrityError):                                   # the database rule behind it
        with env.pg.owner.begin() as conn:
            conn.execute(update(db.Job).where(db.Job.id == second["id"]).values(status="running"))
    assert env.queue.fail(running, "RuntimeError") == "cancelled"         # a newer Save is waiting: no retry
    assert c.get(f"/jobs/{first['id']}").json()["replaced_by"] == second["id"]
    assert env.queue.claim("w2", (jq.RECALCULATE,)).job.id == second["id"]


def test_invalid_save_queues_nothing(env):
    before = (env.tmp / "weights.yaml").read_text()
    assert env.client.put("/weights", json={"duration": -1}).status_code == 422
    assert env.queue.list() == [] and (env.tmp / "weights.yaml").read_text() == before


# ---------------------------------------------------------------- over-time paths
def test_paths_are_queued_when_missing_then_served_from_storage(env):
    c, cn = env.client, env.cn
    r = c.get(f"/claims/{cn}/cost-path")
    assert r.status_code == 202 and r.headers["location"] == f"/jobs/{r.json()['job']['id']}"
    job = r.json()["job"]
    assert job["type"] == "claim_paths" and job["claims"] == 1 and r.json()["model"] == "fake_path_cost"
    assert c.get(f"/claims/{cn}/complexity-path").json()["job"]["id"] == job["id"]    # one job for both
    assert c.get(f"/claims/{cn}/cost-path").json()["job"]["id"] == job["id"]          # not queued twice
    assert env.cost.calls[cn] == 0 and env.cx.calls[cn] == 0                          # the API ran no model
    run_jobs(env.app)
    p = c.get(f"/claims/{cn}/cost-path")
    assert p.status_code == 200
    p = p.json()
    assert p["supported"] and [r["day"] for r in p["rows"]] == [0, 30] and p["rows"][0]["median"] == 500.0
    assert p["rows"][1]["mean"] is None and p["rows"][0]["details"] == {"p_zero": 0.1}
    assert p["as_of_date"] == env.svc.as_of(env.cost).isoformat() and p["final_cost"] is None
    q = c.get(f"/claims/{cn}/complexity-path").json()
    assert q["supported"] and q["actual"] is None and [r["day"] for r in q["rows"]] == [0, 30]
    calls = (env.cost.calls[cn], env.cx.calls[cn])
    assert calls == (1, 1)
    for _ in range(3):
        assert c.get(f"/claims/{cn}/cost-path").status_code == 200
        assert c.get(f"/claims/{cn}/complexity-path").status_code == 200
    assert (env.cost.calls[cn], env.cx.calls[cn]) == calls                            # served from storage
    with env.pg.owner.connect() as conn:
        stored = conn.execute(select(db.ClaimPath.kind, db.ClaimPath.job_id).where(db.ClaimPath.claim_num == cn)).all()
    assert sorted(stored) == [("complexity", job["id"]), ("cost", job["id"])]


def test_stored_complexity_paths_use_the_saved_weights_without_recomputing(env):
    c, cn = env.client, env.cn
    c.get(f"/claims/{cn}/complexity-path")
    run_jobs(env.app)
    before = c.get(f"/claims/{cn}/complexity-path").json()["rows"]
    c.put("/weights", json=NEW_W)
    run_jobs(env.app)
    after = c.get(f"/claims/{cn}/complexity-path").json()["rows"]
    assert env.cx.calls[cn] == 1                                         # not computed again
    for b, a in zip(before, after):
        s = a["subscores"]
        assert a["subscores"] == b["subscores"]
        assert a["score"] == pytest.approx(sum(NEW_W[k] * s[k] for k in NEW_W))   # today's saved weights
        assert a["score"] != pytest.approx(b["score"])


def test_out_of_date_paths_are_computed_again(env):
    c, cn = env.client, env.cn
    c.get(f"/claims/{cn}/cost-path")
    run_jobs(env.app)
    with env.pg.owner.begin() as conn:                   # computed for an older extract
        conn.execute(update(db.ClaimPath).where(db.ClaimPath.claim_num == cn).values(as_of_date=date(2000, 1, 1)))
    assert c.get(f"/claims/{cn}/cost-path").status_code == 202
    run_jobs(env.app)
    assert c.get(f"/claims/{cn}/cost-path").status_code == 200 and env.cost.calls[cn] == 2
    env.cost.report = {"trained_at": "2026-06-01T00:00:00Z"}            # the model was retrained
    assert c.get(f"/claims/{cn}/cost-path").status_code == 202


def test_making_estimates_queues_the_missing_paths(env):
    c, cn = env.client, env.cn
    before = n_estimates(env.pg.owner)
    r = c.post("/estimate", json={"claim_number": cn})                   # one claim: still synchronous
    assert r.status_code == 201 and n_estimates(env.pg.owner) == before + 1
    queued = env.queue.list(job_type=jq.CLAIM_PATHS)
    assert len(queued) == 1 and queued[0].inputs == {"claim_numbers": [cn]}
    assert c.get(f"/claims/{cn}/cost-path").json()["job"]["id"] == queued[0].id
    c.put("/weights", json=NEW_W)                                        # a recalculation: every open claim
    ran = run_jobs(env.app)
    recalc = next(j for j in ran if j.job_type == jq.RECALCULATE)
    chunk = env.queue.settings.path_chunk_claims
    assert recalc.result["path_jobs"] == math.ceil((len(env.open) - 1) / chunk)   # cn's job already ran
    with env.pg.owner.connect() as conn:
        have = set(conn.execute(select(db.ClaimPath.claim_num).where(db.ClaimPath.kind == "cost")).scalars())
    assert set(env.open) <= have
    c.put("/weights", json={"duration": 1, "medical_intensity": 1, "time_loss": 1, "legal": 1})
    ran = run_jobs(env.app)
    assert [j.job_type for j in ran] == [jq.RECALCULATE]                # paths are current: none queued


def test_init_db_queues_the_paths_of_imported_claims(pg, tmp_path, cleaned, feats, cfg):
    _, diary, *_ = cleaned
    clean = tmp_path / "clean"
    clean.mkdir()
    feats.to_parquet(clean / "features.parquet", index=False)
    diary.to_parquet(clean / "diary_tasks.parquet", index=False)
    baseline.score(feats, baseline.build_tables(feats, cfg), cfg).to_parquet(clean / "estimates.parquet")
    jobs_yaml = write_jobs_config(tmp_path / "jobs.yaml", path_chunk_claims=50)
    args = (clean, pg.owner, ROOT / "config" / "weights.yaml")
    res = db.run_init(*args, cost_estimator=PathCost(), complexity_estimator=PathComplexity(), jobs_config=jobs_yaml)
    assert res["estimates_imported"] == len(feats) and res["path_jobs"] == math.ceil(len(feats) / 50)
    queue = jq.PostgresJobQueue(pg.app, jq.JobSettings.load(jobs_yaml))
    queued = queue.list(limit=200)
    assert {j.job_type for j in queued} == {jq.CLAIM_PATHS} and {j.priority for j in queued} == {jq.PRIORITY_BACKGROUND}
    assert sorted(c for j in queued for c in j.inputs["claim_numbers"]) == sorted(feats["ClaimNum"])
    again = db.run_init(*args, cost_estimator=PathCost(), complexity_estimator=PathComplexity(), jobs_config=jobs_yaml)
    assert again["estimates_imported"] == 0 and "path_jobs" not in again and len(queue.list(limit=200)) == len(queued)
    db.reset_schema(pg.owner)
    lookup = db.run_init(*args, cost_estimator=LookupCostEstimator(), complexity_estimator=LookupComplexityEstimator(),
                         jobs_config=jobs_yaml)
    assert lookup["estimates_imported"] == len(feats) and lookup["path_jobs"] == 0   # lookup models give no paths
    assert queue.list() == []


# ---------------------------------------------------------------- database rules
def test_app_role_may_queue_and_update_jobs_but_not_delete_them(pg):
    with pg.app.connect() as conn:
        def can(table, privilege):
            return conn.execute(text("SELECT has_table_privilege(current_user, :t, :p)"),
                                {"t": table, "p": privilege}).scalar_one()
        for table in ("jobs", "claim_paths"):
            assert all(can(table, p) for p in ("SELECT", "INSERT", "UPDATE")), table
            assert not any(can(table, p) for p in ("DELETE", "TRUNCATE", "TRIGGER", "REFERENCES")), table


def test_database_errors_are_summarised_without_values(env):
    with pytest.raises(Exception) as err:
        with env.pg.app.begin() as conn:
            paths.store(conn, [{"claim_num": "ClaimNum 99999", "kind": "cost", "model": "m", "model_version": "1",
                                "supported": False, "as_of_date": None, "rows": [], "actual": None,
                                "weights_version": 1}])
    summary = jq.error_summary(err.value)
    assert summary == "ForeignKeyViolation (SQLSTATE 23503, constraint claim_paths_claim_num_fkey)"
    assert "99999" not in summary


def test_job_settings_are_validated(tmp_path):
    assert jq.JobSettings.load(ROOT / "config" / "jobs.yaml").time_limit_seconds == 600
    with pytest.raises(ValueError, match="twice"):
        jq.JobSettings(heartbeat_seconds=40, lease_timeout_seconds=60)
    with pytest.raises(ValueError, match="greater than 0"):
        jq.JobSettings(max_attempts=0)
    (tmp_path / "bad.yaml").write_text(yaml.safe_dump({"time_limit_minutes": {"value": 10}}))
    with pytest.raises(ValueError, match="unknown"):
        jq.JobSettings.load(tmp_path / "bad.yaml")


# ---------------------------------------------------------------- the real commands
def lookup_models_config(tmp_path):
    raw = yaml.safe_load((ROOT / "config" / "models.yaml").read_text())
    raw["cost_model"]["value"] = raw["complexity_model"]["value"] = "lookup"
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def wait_for(fn, timeout=60.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if (v := fn()) is not None:
            return v
        time.sleep(0.2)
    raise AssertionError("timed out")


def command(tmp_path, pg, *args):
    return [sys.executable, "cli.py", *args, "--db", pg.name, "--config", str(tmp_path / "weights.yaml"),
            "--models-config", str(lookup_models_config(tmp_path)), "--jobs-config", str(tmp_path / "jobs.yaml"),
            "--clean-dir", str(tmp_path / "no-clean-data")]


def stop_group(proc):
    """If the command is still running (the test failed), end it and its worker processes."""
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(10)


@pytest.mark.skipif(os.name != "posix", reason="sends SIGTERM")
def test_worker_command_runs_jobs_and_stops_cleanly(env):
    job = env.queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": env.open[:3]})
    proc = subprocess.Popen(command(env.tmp, env.pg, "worker", "--workers", "2"), cwd=ROOT, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        done = wait_for(lambda: j if (j := env.queue.get(job.id)).finished else None)
        assert done.status == "succeeded" and done.result["created"] == 3
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
    finally:
        stop_group(proc)
    assert proc.returncode == 0, out
    assert "started 2 worker process(es)" in out and f"job {job.id} (estimate_batch) succeeded" in out
    assert out.count("stopped") >= 2 and "ClaimNum" not in out              # no claim values in the logs


@pytest.mark.skipif(os.name != "posix", reason="sends SIGTERM")
def test_serve_starts_a_worker_alongside_the_api(env):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(command(env.tmp, env.pg, "serve", "--port", str(port)), cwd=ROOT, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    try:
        def up():
            try:
                return httpx.get(f"{base}/weights", timeout=2).status_code == 200 or None
            except httpx.TransportError:
                return None
        wait_for(up)
        r = httpx.put(f"{base}/weights", json=NEW_W, timeout=10)
        assert r.status_code == 202
        url = base + r.headers["location"]
        done = wait_for(lambda: j if (j := httpx.get(url, timeout=5).json())["status"] in jq.FINISHED else None)
        assert done["status"] == "succeeded" and done["result"]["claims_recalculated"] == len(env.open)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
    finally:
        stop_group(proc)
    assert proc.returncode == 0, out
    assert "started 1 worker process(es)" in out and "ClaimNum" not in out
