"""FastAPI backend for the Claim Scorer, Workload Board and Cost and Risk Insights dashboards.

Complexity and cost are returned as separate objects and are never combined.
No accident descriptions or diary notes are stored in the database. The claim detail endpoint
alone can show one claim's description (and loss agent), read on request from the local cleaned
data (data/clean, identifiers already masked); start with show_descriptions=False to turn this off.
Lists, search, workload and analytics never include descriptions.
Cost estimates come from the cost model selected in config/models.yaml (models/cost_estimators).

Long work runs in workers (backend/worker.py), not in requests: the recalculation after a weights
Save, batch estimates and the over-time paths. Those endpoints answer 202 with the job (and a
Location header); GET /jobs/{id} gives its status and result. One claim's estimate (POST
/estimate) stays synchronous: it takes well under a second once the models are loaded.
"""
from __future__ import annotations

import json
import math
from enum import Enum
from pathlib import Path
from statistics import median

import pandas as pd
import yaml
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, func, select, true
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, aliased

from backend import config_store, paths
from backend import jobs as jq
from backend.db import OPEN_STATUSES, Claim, Estimate, check_schema, make_engine
from backend.service import ClaimNotFound, ScoringService
from models import complexity_estimators as cxe
from models import cost_estimators as ce

ALLOWED_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
MAX_PAGE_SIZE = 200
MAX_BATCH = 2000
MAX_JOB_ID = 2**31 - 1                     # the jobs.id column is an INTEGER


# ---------------------------------------------------------------- request models
class EstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_number: str = Field(min_length=1)


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_numbers: list[str] = Field(min_length=1, max_length=MAX_BATCH)


class WeightsUpdate(BaseModel):
    """Only these settings can change here. Cost percentiles cannot."""
    model_config = ConfigDict(extra="forbid")
    duration: float | None = Field(None, ge=0, allow_inf_nan=False)
    medical_intensity: float | None = Field(None, ge=0, allow_inf_nan=False)
    time_loss: float | None = Field(None, ge=0, allow_inf_nan=False)
    legal: float | None = Field(None, ge=0, allow_inf_nan=False)
    annual_inflation_rate: float | None = Field(
        None, ge=config_store.INFLATION_MIN, le=config_store.INFLATION_MAX, allow_inf_nan=False)


class SortBy(str, Enum):
    complexity = "complexity"
    cost = "cost"
    injury_date = "injury_date"


class Order(str, Enum):
    asc = "asc"
    desc = "desc"


class GroupBy(str, Enum):
    employer = "employer"
    tier_2 = "tier_2"
    loss_cause = "loss_cause"
    injury_year = "injury_year"


JobStatus = Enum("JobStatus", {s: s for s in jq.STATUSES}, type=str)
JobType = Enum("JobType", {t: t for t in jq.JOB_TYPES}, type=str)


# ---------------------------------------------------------------- helpers
def _num(v):
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


def _ts(dt):
    return None if dt is None else dt.isoformat(timespec="seconds") + "Z"


def normalise_claim_number(s: str) -> str:
    s = s.strip()
    return f"ClaimNum {s}" if s.isdigit() else s


def estimate_out(e) -> dict | None:
    if e is None or e.id is None:
        return None
    return {
        "estimate_id": e.id,
        "estimated_at": _ts(e.created_at),
        "weights_version": e.weights_version,
        "complexity": {
            "score": _num(e.complexity_score),
            "subscores": {
                "duration": _num(e.subscore_duration),
                "medical_intensity": _num(e.subscore_medical_intensity),
                "time_loss": _num(e.subscore_time_loss),
                "legal": _num(e.subscore_legal),
            },
            "reasons": [r for r in (e.reason_1, e.reason_2, e.reason_3) if r],
            "model": getattr(e, "complexity_model", None) or "lookup",
            "model_version": getattr(e, "complexity_model_version", None),
            "snapshot_day": getattr(e, "complexity_snapshot_day", None),
            "details": _details(getattr(e, "complexity_details", None)),
        },
        "cost": {
            "low": _num(e.cost_low),
            "median": _num(e.cost_median),
            "high": _num(e.cost_high),
            "confidence": _num(e.cost_confidence),
            "dollar_year": e.cost_dollar_year,
            "mean": _num(getattr(e, "cost_mean", None)),
            "model": getattr(e, "cost_model", None) or "lookup",   # rows from before models were swappable
            "model_version": getattr(e, "cost_model_version", None),
            "snapshot_day": getattr(e, "snapshot_day", None),
            "details": _details(getattr(e, "cost_details", None)),
            "reference_group": e.group_key,
            "reference_level": e.group_level,
        },
    }


def _details(raw) -> dict | None:
    """Extra outputs a cost model stored with an estimate (e.g. the chance of each outcome)."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def accepted(body: dict, job: jq.JobRecord) -> JSONResponse:
    """202: the work was queued as ``job``."""
    return JSONResponse(status_code=202, content={**body, "job": job.public()},
                        headers={"Location": f"/jobs/{job.id}"})


def latest_estimate():
    """(subquery of latest estimate id per claim, aliased Estimate)."""
    ids = (select(Estimate.claim_num, func.max(Estimate.id).label("eid"))
           .group_by(Estimate.claim_num).subquery())
    return ids, aliased(Estimate)


def preview_weights(
    w_duration: float | None = Query(None, description="Preview weight (read-only, not saved)"),
    w_medical_intensity: float | None = Query(None),
    w_time_loss: float | None = Query(None),
    w_legal: float | None = Query(None),
) -> dict | None:
    """Optional unsaved complexity weights for a read-only preview. All four or none."""
    vals = {"duration": w_duration, "medical_intensity": w_medical_intensity,
            "time_loss": w_time_loss, "legal": w_legal}
    if all(v is None for v in vals.values()):
        return None
    if any(v is None for v in vals.values()):
        raise HTTPException(422, detail="all four preview weights are required")
    if any(not math.isfinite(v) or v < 0 for v in vals.values()):
        raise HTTPException(422, detail="preview weights must be finite and not negative")
    total = sum(vals.values())
    if total <= 0:
        raise HTTPException(422, detail="preview weights must not sum to zero")
    return {k: v / total for k, v in vals.items()}


def complexity_expr(L, weights: dict | None):
    """Stored complexity, or the same weighted average as models/baseline.score() for a preview."""
    if weights is None:
        return L.complexity_score
    expr = (weights["duration"] * L.subscore_duration
            + weights["medical_intensity"] * L.subscore_medical_intensity
            + weights["time_loss"] * L.subscore_time_loss
            + weights["legal"] * L.subscore_legal)
    # clip(0, 100). CASE works in every database and stays NULL for a claim with no estimate
    # (PostgreSQL's GREATEST/LEAST would skip the NULL and give 100).
    return case((expr < 0.0, 0.0), (expr > 100.0, 100.0), else_=expr)


def _load_workload_config(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text())
    return {k: raw[k] for k in ("high_complexity_threshold", "warning_load_ratio", "warning_high_claims")}


# ---------------------------------------------------------------- app
def create_app(db: str | Engine | None = None,
               config_path: str | Path = "config/weights.yaml",
               workload_config_path: str | Path = "config/workload.yaml",
               cost_estimator: ce.CostEstimator | None = None,
               models_config: str | Path | None = None,
               clean_dir: str | Path = "data/clean",
               show_descriptions: bool = True,
               complexity_estimator: cxe.ComplexityEstimator | None = None,
               jobs_config: str | Path = jq.DEFAULT_JOBS_CONFIG) -> FastAPI:
    """``db``: an engine, or a PostgreSQL database name (default POSTGRES_DB) to connect to as
    the app role. The schema must already be migrated (`python cli.py init-db`). Jobs it queues
    are run by workers (`python cli.py worker`, or the one `serve` starts)."""
    engine = db if isinstance(db, Engine) else make_engine(db, role="app")
    check_schema(engine)
    svc = ScoringService(engine, config_path, cost_estimator, models_config, clean_dir, complexity_estimator)
    queue = jq.PostgresJobQueue(engine, jq.JobSettings.load(jobs_config))
    workload_path = Path(workload_config_path)

    app = FastAPI(title="Penser Claim Complexity API", version="1B")
    app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_methods=["GET", "POST", "PUT"],
                       allow_headers=["Content-Type"])
    app.state.service = svc
    app.state.queue = queue

    narrative: dict = {}

    def narrative_for(cn: str) -> dict:
        """Description and loss agent of one claim, from the local cleaned data (loaded once,
        only these columns). Empty if the data or the claim is missing."""
        if "table" not in narrative:
            path = Path(clean_dir) / "features.parquet"
            cols = ["ClaimNum", "Accident Description", "Loss Agent"]
            narrative["table"] = (pd.read_parquet(path, columns=cols).set_index("ClaimNum")
                                  if path.exists() else None)
        t = narrative["table"]
        if t is None or cn not in t.index:
            return {"description": None, "loss_agent": None}
        row = t.loc[cn]
        clean = lambda v: None if v is None or pd.isna(v) or not str(v).strip() else str(v).strip()  # noqa: E731
        return {"description": clean(row["Accident Description"]), "loss_agent": clean(row["Loss Agent"])}

    def fetch_estimates(ids: list[int]) -> list[dict]:
        with engine.connect() as conn:
            rows = conn.execute(select(Estimate).where(Estimate.id.in_(ids)).order_by(Estimate.id)).all()
        by_id = {r.id: r for r in rows}
        return [dict(claim_number=by_id[i].claim_num, **estimate_out(by_id[i])) for i in ids]

    # ------------------------------------------------------------ claims
    @app.get("/claims")
    def list_claims(
        search: str | None = Query(None, description="ClaimNum contains this text"),
        status: list[str] | None = Query(None, description="One or more statuses"),
        loss_type: str | None = None,
        adjuster: str | None = None,
        employer: str | None = None,
        unassigned: bool = Query(False, description="Only claims with no adjuster"),
        sort_by: SortBy = SortBy.complexity,
        order: Order = Order.desc,
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    ):
        ids, L = latest_estimate()
        conds = []
        if search:   # case-insensitive, as SQLite's LIKE was
            conds.append(Claim.claim_num.icontains(search.strip()))
        if status:
            conds.append(Claim.status.in_(status))
        for col, val in ((Claim.loss_type, loss_type), (Claim.adjuster, adjuster), (Claim.employer, employer)):
            if val is not None:
                conds.append(col == val)
        if unassigned:
            conds.append(Claim.adjuster.is_(None))
        where = and_(*conds) if conds else true()
        sort_col = {SortBy.complexity: L.complexity_score, SortBy.cost: L.cost_median,
                    SortBy.injury_date: Claim.date_of_injury}[sort_by]
        sort_expr = (sort_col.desc() if order == Order.desc else sort_col.asc()).nulls_last()
        base = (select(Claim, L).outerjoin(ids, ids.c.claim_num == Claim.claim_num)
                .outerjoin(L, L.id == ids.c.eid).where(where))
        with Session(engine) as session:
            total = session.execute(select(func.count()).select_from(Claim).where(where)).scalar_one()
            rows = session.execute(base.order_by(sort_expr, Claim.claim_num)
                                   .offset((page - 1) * page_size).limit(page_size)).all()
        items = []
        for r in rows:
            c, e = r[0], r[1]
            items.append({
                "claim_number": c.claim_num, "status": c.status, "adjuster": c.adjuster,
                "employer": c.employer, "loss_type": c.loss_type,
                "injury_date": c.date_of_injury.isoformat() if c.date_of_injury else None,
                "complexity_score": _num(e.complexity_score) if e else None,
                "cost_low": _num(e.cost_low) if e else None,
                "cost_median": _num(e.cost_median) if e else None,
                "cost_high": _num(e.cost_high) if e else None,
                "cost_confidence": _num(e.cost_confidence) if e else None,
                "cost_mean": _num(e.cost_mean) if e else None,
                "subscores": ({"duration": _num(e.subscore_duration),
                               "medical_intensity": _num(e.subscore_medical_intensity),
                               "time_loss": _num(e.subscore_time_loss),
                               "legal": _num(e.subscore_legal)} if e else None),
            })
        return {"items": items, "pagination": {
            "page": page, "page_size": page_size, "total": total,
            "total_pages": math.ceil(total / page_size) if total else 0}}

    @app.get("/filters")
    def filter_options():
        """Distinct values for the claim filters. No narrative or financial fields."""
        def distinct(col):
            with engine.connect() as conn:
                return [r[0] for r in conn.execute(select(col).where(col.is_not(None)).distinct().order_by(col))]
        with engine.connect() as conn:
            no_adjuster = conn.execute(select(func.count()).select_from(Claim)
                                       .where(Claim.adjuster.is_(None))).scalar_one()
        return {"statuses": distinct(Claim.status), "loss_types": distinct(Claim.loss_type),
                "adjusters": distinct(Claim.adjuster), "employers": distinct(Claim.employer),
                "claims_without_adjuster": no_adjuster}

    @app.get("/claims/{claim_number}")
    def claim_detail(claim_number: str):
        cn = normalise_claim_number(claim_number)
        with engine.connect() as conn:
            c = conn.execute(select(Claim).where(Claim.claim_num == cn)).first()
            if c is None:
                raise HTTPException(404, detail=f"claim not found: {cn}")
            hist = conn.execute(select(Estimate).where(Estimate.claim_num == cn)
                                .order_by(Estimate.id.desc())).all()
        latest = estimate_out(hist[0]) if hist else None
        return {
            "claim": {
                "claim_number": c.claim_num, "status": c.status, "adjuster": c.adjuster,
                "employer": c.employer, "insured_division": c.insured_division, "tier_2": c.tier_2,
                "loss_type": c.loss_type, "loss_cause": c.loss_cause, "loss_nature": c.loss_nature,
                "injury_date": c.date_of_injury.isoformat() if c.date_of_injury else None,
                "injury_year": c.injury_year,
                **(narrative_for(cn) if show_descriptions else {}),
            },
            "historical_costs": {
                "has_financials": c.has_financials,
                "incurred_to_date": _num(c.total_incurred),
                "final_cost": _num(c.total_incurred) if c.is_closed and c.has_financials else None,
            },
            "complexity": latest["complexity"] if latest else None,
            "cost": latest["cost"] if latest else None,
            "latest_estimate": ({k: latest[k] for k in ("estimate_id", "estimated_at", "weights_version")}
                                if latest else None),
            "history": [estimate_out(h) for h in hist[1:]],
        }

    def path_response(cn: str, kind: str, extra: dict):
        """A stored over-time path, or 202 and the job computing it. Never runs a model."""
        model = paths.models(svc)[kind]
        head = {"claim_number": cn, "model": model.name, "model_version": model.version, **extra}
        data = svc.data_for(model)
        if not paths.supports_path(model, kind) or cn not in data.features.index:
            return {**head, "supported": False, "as_of_date": data.as_of.date().isoformat(), "rows": [],
                    **({"actual": None} if kind == paths.COMPLEXITY else {})}
        with engine.begin() as conn:
            row = paths.load(conn, svc, cn, kind)
            if row is None:
                job = queue.enqueue(jq.CLAIM_PATHS, {"claim_numbers": [cn]}, priority=jq.PRIORITY_INTERACTIVE,
                                    dedupe_key=paths.dedupe_key(cn), conn=conn)
        if row is None:
            return accepted(head, job)
        body = {**head, "supported": row.supported, "as_of_date": paths.as_of_text(row.as_of_date),
                "rows": row.rows}
        if kind == paths.COMPLEXITY:             # scored with the saved weights, as the model scores
            body.update(rows=paths.complexity_rows(row.rows, svc.cfg["weights"]), actual=row.actual)
        return body

    @app.get("/claims/{claim_number}/cost-path")
    def cost_path(claim_number: str):
        """The cost estimate at each snapshot day the claim has reached, as known on that day,
        from storage. 202 with a job while it is being computed. supported=false (and no rows)
        for models whose estimate does not change over a claim's life."""
        cn = normalise_claim_number(claim_number)
        with engine.connect() as conn:
            c = conn.execute(select(Claim).where(Claim.claim_num == cn)).first()
        if c is None:
            raise HTTPException(404, detail=f"claim not found: {cn}")
        final = _num(c.total_incurred) if c.is_closed and c.has_financials else None
        return path_response(cn, paths.COST, {"final_cost": final})

    @app.get("/claims/{claim_number}/complexity-path")
    def complexity_path(claim_number: str):
        """The complexity estimate at each snapshot day the claim has reached, as known on that day,
        from storage and scored with the saved weights; for closed claims, which factors actually
        happened. 202 with a job while it is being computed. supported=false for models whose
        estimate does not change over time."""
        cn = normalise_claim_number(claim_number)
        with engine.connect() as conn:
            if conn.execute(select(Claim.claim_num).where(Claim.claim_num == cn)).first() is None:
                raise HTTPException(404, detail=f"claim not found: {cn}")
        return path_response(cn, paths.COMPLEXITY, {})

    # ------------------------------------------------------------ estimates
    @app.post("/estimate", status_code=201)
    def create_estimate(req: EstimateRequest):
        """One claim, synchronously. Its over-time paths are queued if missing."""
        cn = normalise_claim_number(req.claim_number)
        try:
            with engine.begin() as conn:
                ids = svc.estimate([cn], conn)
                paths.queue_missing(queue, conn, svc, [cn], priority=jq.PRIORITY_NORMAL)
        except ClaimNotFound:
            raise HTTPException(404, detail=f"claim not found: {cn}")
        return fetch_estimates(ids)[0]

    @app.post("/estimate/batch")
    def create_estimates(req: BatchRequest):
        """Queued as a job (202). Claims that are not in the database are listed in ``errors`` at
        once; the job's result has the estimates. 200 with nothing created if no claim is known."""
        wanted = list(dict.fromkeys(normalise_claim_number(raw) for raw in req.claim_numbers))
        errors = [{"claim_number": c, "error": "claim not found"} for c in wanted if c not in svc.features.index]
        if len(errors) == len(wanted):
            return {"results": [], "errors": errors, "created": 0}
        job = queue.enqueue(jq.ESTIMATE_BATCH, {"claim_numbers": wanted})
        return accepted({"errors": errors}, job)

    # ------------------------------------------------------------ workload
    @app.get("/workload")
    def workload(pw: dict | None = Depends(preview_weights)):
        cfg = _load_workload_config(workload_path)
        hi = float(cfg["high_complexity_threshold"]["value"])
        ids, L = latest_estimate()
        q = (select(Claim.adjuster, complexity_expr(L, pw))
             .outerjoin(ids, ids.c.claim_num == Claim.claim_num).outerjoin(L, L.id == ids.c.eid)
             .where(Claim.status.in_(OPEN_STATUSES)))
        with engine.connect() as conn:
            rows = conn.execute(q).all()
        groups: dict = {}
        for adj, score in rows:
            g = groups.setdefault(adj, {"n": 0, "scored": 0, "total": 0.0, "high": 0})
            g["n"] += 1
            if score is not None:
                g["scored"] += 1
                g["total"] += score
                g["high"] += score >= hi
        assigned_totals = [g["total"] for a, g in groups.items() if a is not None]
        med = median(assigned_totals) if assigned_totals else 0.0
        ratio = float(cfg["warning_load_ratio"]["value"])
        max_high = int(cfg["warning_high_claims"]["value"])
        out = []
        for adj, g in groups.items():
            reasons = []
            if adj is not None:
                if med > 0 and g["total"] > ratio * med:
                    reasons.append(f"total complexity above {ratio:g}x the team median")
                if g["high"] >= max_high:
                    reasons.append(f"{max_high}+ high-complexity claims")
            out.append({
                "adjuster": adj, "unassigned": adj is None,
                "assigned_claims": g["n"],
                "total_complexity": round(g["total"], 2),
                "average_complexity": round(g["total"] / g["scored"], 2) if g["scored"] else None,
                "high_complexity_claims": g["high"],
                "workload_warning": bool(reasons), "warning_reasons": reasons,
            })
        out.sort(key=lambda r: (r["unassigned"], -r["total_complexity"]))
        return {"statuses_included": list(OPEN_STATUSES), "team_median_total_complexity": round(med, 2),
                "thresholds": cfg, "preview_weights": pw, "adjusters": out}

    # ------------------------------------------------------------ analytics
    @app.get("/analytics")
    def analytics(group_by: GroupBy = GroupBy.employer, pw: dict | None = Depends(preview_weights)):
        col = getattr(Claim, group_by.value)
        ids, L = latest_estimate()
        fin = Claim.has_financials.is_(True)
        closed_fin = and_(Claim.is_closed.is_(True), fin)
        q = (select(
                col.label("group"),
                func.count(Claim.claim_num).label("claim_count"),
                func.count(L.id).label("claims_with_estimates"),
                func.avg(complexity_expr(L, pw)).label("average_complexity"),
                func.sum(L.cost_median).label("total_predicted_median_cost"),
                func.sum(L.cost_mean).label("total_predicted_mean_cost"),
                func.count(L.cost_mean).label("claims_with_predicted_mean"),
                func.sum(case((fin, 1), else_=0)).label("claims_with_financials"),
                func.sum(case((fin, Claim.total_incurred), else_=None)).label("total_incurred_to_date"),
                func.sum(case((closed_fin, 1), else_=0)).label("closed_claims_with_final_cost"),
                func.sum(case((closed_fin, Claim.total_incurred), else_=None)).label("total_final_cost"),
             )
             .outerjoin(ids, ids.c.claim_num == Claim.claim_num).outerjoin(L, L.id == ids.c.eid)
             .group_by(col).order_by(func.count(Claim.claim_num).desc(), col))
        with engine.connect() as conn:
            rows = conn.execute(q).mappings().all()
        groups = [{
            "group": r["group"],
            "claim_count": r["claim_count"],
            "claims_with_estimates": r["claims_with_estimates"],
            "average_complexity": None if r["average_complexity"] is None else round(r["average_complexity"], 2),
            "total_predicted_median_cost": _num(r["total_predicted_median_cost"]),
            "total_predicted_mean_cost": _num(r["total_predicted_mean_cost"]),
            "claims_with_predicted_mean": r["claims_with_predicted_mean"],
            "claims_with_financials": r["claims_with_financials"],
            "total_incurred_to_date": _num(r["total_incurred_to_date"]),
            "closed_claims_with_final_cost": r["closed_claims_with_final_cost"],
            "total_final_cost": _num(r["total_final_cost"]),
        } for r in rows]
        return {
            "group_by": group_by.value,
            "preview_weights": pw,
            "definitions": {
                "total_incurred_to_date": "paid plus outstanding reserves, all claims with financial records",
                "total_final_cost": "total incurred on closed claims with financial records",
                "total_predicted_median_cost": "sum of latest predicted median cost",
                "total_predicted_mean_cost": "sum of latest predicted average (expected) cost, "
                                             "for claims whose cost model gives one",
            },
            "groups": groups,
        }

    # ------------------------------------------------------------ cost model
    @app.get("/cost-model")
    def cost_model():
        """Which cost model is in use and how it was validated (summary numbers only)."""
        return {**svc.cost.info(), "as_of_date": svc.claim_data.as_of.date().isoformat(),
                "needs_training": svc.cost.needs_training}

    @app.get("/complexity-model")
    def complexity_model():
        """Which complexity model is in use, what its sub-scores mean, and how it was validated."""
        return {**svc.complexity.info(), "needs_training": svc.complexity.needs_training,
                "as_of_date": svc.data_for(svc.complexity).as_of.date().isoformat()}

    # ------------------------------------------------------------ weights
    @app.get("/weights")
    def get_weights():
        return config_store.public_view(svc.raw_config)

    @app.put("/weights")
    def put_weights(req: WeightsUpdate):
        """Records the confirmed change at once, then queues the recalculation of every open and
        reopened claim (202 with the job). A newer Save replaces a recalculation still queued."""
        changes = req.model_dump(exclude_none=True)
        try:
            raw, job = svc.save_config(changes, queue)
        except config_store.ConfigError as e:
            raise HTTPException(422, detail=str(e))
        return accepted({"settings": config_store.public_view(raw)}, job)

    # ------------------------------------------------------------ jobs
    @app.get("/jobs")
    def list_jobs(limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE), status: JobStatus | None = None,
                  type: JobType | None = None):  # noqa: A002  (the query parameter's name)
        """Most recent first."""
        found = queue.list(limit, status.value if status else None, type.value if type else None)
        return {"items": [j.public() for j in found]}

    @app.get("/jobs/{job_id}")
    def get_job(job_id: int = PathParam(ge=1, le=MAX_JOB_ID)):
        """A job's status and result. A finished batch also lists its estimates."""
        job = queue.get(job_id)
        if job is None:
            raise HTTPException(404, detail=f"job not found: {job_id}")
        out = job.public()
        if job.job_type == jq.ESTIMATE_BATCH and job.status == jq.SUCCEEDED:
            out["results"] = fetch_estimates(list((job.result or {}).get("estimate_ids") or []))
        return out

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: int = PathParam(ge=1, le=MAX_JOB_ID)):
        """Cancel a queued job (409 once it is running or finished)."""
        try:
            return queue.cancel(job_id).public()
        except jq.JobNotFound:
            raise HTTPException(404, detail=f"job not found: {job_id}")
        except jq.NotCancellable as e:
            raise HTTPException(409, detail=str(e))

    return app
