"""Over-time paths: a claim's cost and complexity estimates at each snapshot day it has reached,
as known on that day.

Workers compute them (job type claim_paths) and store them in ``claim_paths``, keyed by claim,
kind (cost or complexity), model and model version. The API serves them from there and never
runs a model for them: a missing or out-of-date path is queued as a job.

  - The stored model version includes when a trained model was trained, so a retrained model
    gets new paths.
  - A stored path is current while the data's as-of date (the extract's latest date) is the one
    it was computed for.
  - Complexity paths keep the sub-scores. The overall score is the weighted average of the
    sub-scores with the saved weights (the models' own formula), applied when the path is
    served, so a weights Save never makes a stored path out of date.
  - Paths are computed when a claim's estimates are made (POST /estimate, a batch, the
    recalculation after a Save, init-db): those queue claim_paths jobs for the claims whose
    paths are missing, in the same transaction as the estimates.
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from backend.db import ClaimPath, _insert
from backend.jobs import CLAIM_PATHS, PRIORITY_BACKGROUND, JobQueue
from models.complexity_estimators import base as cx_base
from models.cost_estimators import base as cost_base

COST, COMPLEXITY = "cost", "complexity"
KINDS = (COST, COMPLEXITY)
_BASES = {COST: cost_base.CostEstimator, COMPLEXITY: cx_base.ComplexityEstimator}
_KEY = ("claim_num", "kind", "model", "model_version")


def supports_path(model: Any, kind: str) -> bool:
    """True if the model gives a path: it overrides predict_path (the base returns None)."""
    return getattr(type(model), "predict_path", None) is not getattr(_BASES[kind], "predict_path")


def model_build(model: Any) -> str:
    """The model's version, plus when it was trained for trained models."""
    trained = (getattr(model, "report", None) or {}).get("trained_at")
    return f"{model.version}+{trained}" if trained else str(model.version)


def models(svc: Any) -> dict[str, Any]:
    return {COST: svc.cost, COMPLEXITY: svc.complexity}


def dedupe_key(claim_num: str) -> str:
    return f"{CLAIM_PATHS}:{claim_num}"


def _clean(v):
    """JSON-safe: numpy scalars to Python, NaN to None."""
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, np.generic):
        v = v.item()
    if isinstance(v, float) and math.isnan(v):
        return None
    return v


def _num(v):
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


def cost_row(r: dict) -> dict:
    return {"day": int(r["day"]), "low": _num(r["low"]), "median": _num(r["median"]), "high": _num(r["high"]),
            "mean": _num(r["mean"]), "details": _clean(r["details"]) or None, "out_of_sample": bool(r["out_of_sample"])}


# ---------------------------------------------------------------- computing (workers only)
def compute(svc: Any, claim_num: str, cfg: dict) -> list[dict]:
    """claim_paths rows for one claim, one per kind whose model gives a path. Runs the models."""
    out = []
    for kind, model in models(svc).items():
        if not supports_path(model, kind):
            continue
        data = svc.data_for(model)
        row = {"claim_num": claim_num, "kind": kind, "model": model.name, "model_version": model_build(model),
               "as_of_date": svc.as_of(model), "weights_version": int(cfg["version"]),
               "supported": False, "rows": [], "actual": None}
        path = model.predict_path(data, claim_num, cfg) if claim_num in data.features.index else None
        if path is not None and kind == COST:
            row.update(supported=True, rows=[cost_row(r) for r in path.to_dict("records")])
        elif path is not None:
            row.update(supported=True, rows=_clean(path["rows"]), actual=_clean(path["actual"]))
        out.append(row)
    return out


def store(conn: Connection, rows: list[dict], job_id: int | None = None) -> int:
    """Insert or replace paths (the newest computation of a key wins)."""
    latest = {tuple(r[k] for k in _KEY): r for r in rows}
    if not latest:
        return 0
    t = ClaimPath.__table__
    stmt = _insert(conn, t).values([{**r, "job_id": job_id} for r in latest.values()])
    keep = ("supported", "as_of_date", "rows", "actual", "weights_version", "job_id")
    conn.execute(stmt.on_conflict_do_update(index_elements=list(_KEY),
                                            set_={**{c: stmt.excluded[c] for c in keep}, "computed_at": func.now()}))
    return len(latest)


# ---------------------------------------------------------------- reading (API and workers)
def load(conn: Connection, svc: Any, claim_num: str, kind: str):
    """The stored path of the model in use, if it is current; else None."""
    model = models(svc)[kind]
    t = ClaimPath.__table__
    row = conn.execute(select(t).where(t.c.claim_num == claim_num, t.c.kind == kind, t.c.model == model.name,
                                       t.c.model_version == model_build(model))).first()
    return row if row is not None and row.as_of_date == svc.as_of(model) else None


def missing(conn: Connection, svc: Any, claim_nums: list[str]) -> list[str]:
    """The claims (in the given order) lacking a current path of any kind the models give."""
    t = ClaimPath.__table__
    need: set[str] = set()
    wanted = list(dict.fromkeys(claim_nums))
    for kind, model in models(svc).items():
        if not supports_path(model, kind):
            continue
        have = set(conn.execute(select(t.c.claim_num).where(
            t.c.kind == kind, t.c.model == model.name, t.c.model_version == model_build(model),
            t.c.as_of_date == svc.as_of(model))).scalars())
        need.update(c for c in wanted if c not in have)
    return [c for c in wanted if c in need]


def queue_missing(queue: JobQueue, conn: Connection, svc: Any, claim_nums: list[str],
                  priority: int = PRIORITY_BACKGROUND) -> list[int]:
    """Queue claim_paths jobs (in ``conn``) for the claims whose paths are missing, in chunks of
    path_chunk_claims. A single claim reuses its queued or running job. Returns the job ids."""
    todo = missing(conn, svc, claim_nums)
    n = queue.settings.path_chunk_claims
    ids = []
    for i in range(0, len(todo), n):
        chunk = todo[i:i + n]
        key = dedupe_key(chunk[0]) if len(chunk) == 1 else None
        ids.append(queue.enqueue(CLAIM_PATHS, {"claim_numbers": chunk}, priority=priority, dedupe_key=key,
                                 conn=conn).id)
    return ids


def as_of_text(d: date | None) -> str | None:
    return None if d is None else d.isoformat()


def complexity_rows(rows: list[dict], weights: dict) -> list[dict]:
    """Stored complexity rows, each scored with ``weights`` (sum(w * s) / sum(w), 0-100)."""
    if not rows:
        return []
    sub = pd.DataFrame([{f"subscore_{s}": (r.get("subscores") or {}).get(s, np.nan) for s in cx_base.SLOTS}
                        for r in rows]).astype(float)
    scores = cx_base.weighted(sub, weights)
    return [{**r, "score": _num(s)} for r, s in zip(rows, scores)]
