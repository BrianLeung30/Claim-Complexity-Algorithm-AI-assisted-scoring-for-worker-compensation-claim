"""Swappable cost models: the contract every model must meet, the registry, and the backend
using a trained model. Synthetic fixtures only (no real data, no model download)."""
from __future__ import annotations

import shutil

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

pytest.importorskip("lightgbm")

from backend import db  # noqa: E402
from backend.api import create_app  # noqa: E402
from models import baseline  # noqa: E402
from models import cost_estimators as ce  # noqa: E402
from models.complexity_estimators.lookup import LookupComplexityEstimator  # noqa: E402
from models.cost_estimators.lookup import LookupCostEstimator  # noqa: E402
from models.cost_estimators.payout_mixture import PayoutMixtureEstimator  # noqa: E402
from tests.conftest import ROOT, run_jobs  # noqa: E402


def fake_embed(texts):
    return np.array([[len(t) % (k + 2) for k in range(8)] for t in texts], dtype=np.float32)


@pytest.fixture
def clean_dir(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    d = tmp_path / "clean"
    d.mkdir()
    feats.to_parquet(d / "features.parquet", index=False)
    diary.to_parquet(d / "diary_tasks.parquet", index=False)
    return d


@pytest.fixture
def data(clean_dir):
    return ce.ClaimData.from_clean_dir(clean_dir)


@pytest.fixture
def cfg():
    return baseline.load_config(ROOT / "config" / "weights.yaml")


def new_mixture():
    return PayoutMixtureEstimator(embed_fn=fake_embed, min_year_claims=10)


@pytest.fixture
def trained(data, cfg):
    est = new_mixture()
    est.fit(data, cfg)
    return est


def estimators(name, data, cfg):
    if name == "lookup":
        est = LookupCostEstimator()
        est.fit(data, cfg)
        return est
    est = new_mixture()
    est.fit(data, cfg)
    return est


# ---------------------------------------------------------------- contract (every model)
@pytest.mark.parametrize("name", list(ce.REGISTRY))
def test_contract(name, data, cfg, tmp_path):
    est = estimators(name, data, cfg)
    nums = list(data.features["ClaimNum"])
    out = est.predict(data, nums, cfg)
    assert list(out.columns) == ce.OUTPUT_COLUMNS
    assert out["ClaimNum"].tolist() == nums                       # one row per claim, same order
    assert ((out["cost_low"] <= out["cost_median"] + 1e-6) & (out["cost_median"] <= out["cost_high"] + 1e-6)).all()
    assert (out["cost_low"] >= 0).all()
    conf = out["cost_confidence"].dropna()                         # optional: empty if not validated
    assert conf.between(0, 100).all()
    if name == "payout_mixture":
        assert out["cost_confidence"].isna().all()                 # no made-up confidence
    assert (out["cost_model"] == est.name).all() and (out["cost_model_version"] == est.version).all()
    # a claim's own outcome is never an input: change what open claims have cost so far
    # (open claims are never training or reference data, so nothing else may move either)
    f2 = data.features.copy()
    is_open = ~f2["is_closed"].astype(bool)
    f2.loc[is_open, ["Total Incurred", "Medical Paid", "Indemnity Paid"]] = 9e9
    d2 = ce.ClaimData(f2, data.diary, source=data.source)
    pd.testing.assert_frame_equal(est.predict(d2, nums, cfg)[["cost_low", "cost_median", "cost_high"]],
                                  out[["cost_low", "cost_median", "cost_high"]])
    # save -> load gives the same predictions
    est.save(tmp_path / "saved")
    again = type(est).load(tmp_path / "saved")
    if name != "lookup":
        again.embed_fn = fake_embed
        pd.testing.assert_frame_equal(again.predict(data, nums, cfg), out)


# ---------------------------------------------------------------- the trained mixture model
def test_mixture_scores_closed_training_claims_out_of_sample(trained, data, cfg):
    f = data.features
    ref = set(baseline.reference_claims(f)["ClaimNum"])
    oof0 = trained._oof_day0()
    assert ref == set(oof0.index)                                  # every training claim has one
    out = trained.predict(data, list(f["ClaimNum"]), cfg).set_index("ClaimNum")
    closed = list(ref)
    assert (out.loc[closed, "snapshot_day"] == 0).all()
    np.testing.assert_allclose(out.loc[closed, "cost_median"], oof0.loc[closed, "median"])
    # the production model (which saw these claims) would give different numbers
    prod = trained.model.predict(trained._frame(trained._context(data, cfg),
                                                np.flatnonzero(f["ClaimNum"].isin(closed).to_numpy())), 0)
    assert not np.allclose(prod["median"], oof0.loc[f.loc[f["ClaimNum"].isin(closed), "ClaimNum"], "median"])


def test_open_claims_use_their_current_snapshot_day(trained, data, cfg):
    f = data.features
    open_ = f.loc[~f["is_closed"], "ClaimNum"].tolist()
    assert open_
    as_of = pd.Timestamp("2030-01-01")
    out = trained.predict(data, open_, cfg, as_of=as_of).set_index("ClaimNum")
    age = (as_of - f.loc[open_, "Date Of Injury"]).dt.days
    assert (out["snapshot_day"] == 365).all() and (age >= 365).all()
    out0 = trained.predict(data, open_, cfg, as_of=f.loc[open_, "Date Of Injury"].min()).set_index("ClaimNum")
    assert out0["snapshot_day"].min() == 0


def test_snapshot_day_rule(trained):
    doi = pd.Series(pd.to_datetime(["2025-01-01", "2024-12-15", "2024-01-01", None, "2026-01-01"]))
    got = trained.snapshot_day(doi, pd.Timestamp("2025-01-31"))
    assert got.tolist() == [30, 30, 365, 0, 0]  # 30 days, 47 days, 396 days, unknown, future


def test_mixture_report_has_validation_and_provenance(trained):
    r = trained.report
    assert r["by_day"] and r["data_fingerprint"] and r["dollar_year"]
    assert r["production_train_claims"] > r["train_claims"]


# ---------------------------------------------------------------- registry and promotion
def test_promotion_checks():
    rules = {"min_claims_per_day": 100, "min_share_inside_range": 0.65, "max_share_inside_range": 0.95,
             "min_bias_ratio": 0.6, "max_bias_ratio": 1.6, "max_miss_median": 3.0}
    ok = {"n": 500, "share_inside_range": 0.8, "bias_ratio": 1.0, "miss_median": 1.7}
    assert ce.promotion_failures({"by_day": {"0": ok}}, rules) == []
    bad = {**ok, "share_inside_range": 0.4}
    assert len(ce.promotion_failures({"by_day": {"0": bad}}, rules)) == 1
    assert ce.promotion_failures({"by_day": {"0": {**bad, "n": 50}}}, rules) == []   # too few claims to judge
    assert ce.promotion_failures({"by_day": {}}, rules) == ["no validation results"]


def test_train_and_save_promotes_only_when_checks_pass(data, cfg, tmp_path):
    mcfg = ce.read_models_config(ROOT / "config" / "models.yaml")
    mcfg["artifacts_dir"]["value"] = str(tmp_path / "artifacts")
    strict = {**mcfg, "promotion": {**mcfg["promotion"], "min_claims_per_day": 0, "max_miss_median": 0.0}}
    with pytest.raises(ce.ModelNotTrained):
        ce.load("payout_mixture", ce.artifacts_root(mcfg))
    res = ce.train_and_save(data, cfg, strict, estimator=new_mixture())
    assert not res["promoted"] and res["failed_checks"]
    with pytest.raises(ce.ModelNotTrained):                         # failed model is not used
        ce.load("payout_mixture", ce.artifacts_root(mcfg))
    res = ce.train_and_save(data, cfg, strict, estimator=new_mixture(), force=True)
    assert res["promoted"]
    loaded = ce.load("payout_mixture", ce.artifacts_root(mcfg))
    assert isinstance(loaded, PayoutMixtureEstimator) and loaded.report["by_day"]
    assert isinstance(ce.load("lookup", ce.artifacts_root(mcfg)), LookupCostEstimator)
    with pytest.raises(ValueError):
        ce.estimator_class("no_such_model")


def test_apply_cost_leaves_complexity_alone(data, cfg):
    f = data.features
    scored = baseline.score(f, baseline.build_tables(f, cfg), cfg)
    cost = LookupCostEstimator().predict(data, list(f["ClaimNum"]), cfg).assign(cost_median=123.0, cost_low=1.0,
                                                                                 cost_high=999.0)
    out = ce.apply_cost(scored, cost)
    for c in ["complexity_score", "subscore_duration", "reason_1"]:
        assert out[c].tolist() == scored[c].tolist()
    assert (out["cost_median"] == 123.0).all() and len(out) == len(scored)


# ---------------------------------------------------------------- backend with the trained model
@pytest.fixture
def app_env(tmp_path, feats, clean_dir, trained, cfg, pg):
    for name in ("weights.yaml", "workload.yaml"):
        shutil.copy(ROOT / "config" / name, tmp_path / name)
    est = baseline.score(feats, baseline.build_tables(feats, cfg), cfg)
    data = ce.ClaimData.from_clean_dir(clean_dir)
    est = ce.apply_cost(est, trained.predict(data, list(feats["ClaimNum"]), cfg))
    engine = pg.owner                    # PostgreSQL test database (tests/conftest.py)
    db.init_db(engine, feats, est, cfg["version"])
    app = create_app(pg.app, tmp_path / "weights.yaml", tmp_path / "workload.yaml",
                     cost_estimator=trained, clean_dir=clean_dir,
                     complexity_estimator=LookupComplexityEstimator())
    return {"client": TestClient(app), "engine": engine, "feats": feats, "tmp": tmp_path}


def test_backend_uses_the_selected_model(app_env):
    c, feats = app_env["client"], app_env["feats"]
    info = c.get("/cost-model").json()
    assert info["name"] == "payout_mixture" and info["supports_live_inflation"] is False and info["as_of_date"]
    cn = feats.loc[feats["Status"].isin(db.OPEN_STATUSES), "ClaimNum"].iloc[0]
    d = c.get(f"/claims/{cn}").json()
    assert d["cost"]["model"] == "payout_mixture" and d["cost"]["mean"] > 0
    assert d["cost"]["snapshot_day"] in (0, 30, 90, 180, 365)
    assert "score" in d["complexity"] and "mean" not in d["complexity"]
    r = c.post("/estimate", json={"claim_number": cn})
    assert r.status_code == 201 and r.json()["cost"]["model"] == "payout_mixture"
    a = c.get("/analytics").json()
    assert sum(g["claims_with_predicted_mean"] for g in a["groups"]) == len(feats)
    item = c.get("/claims", params={"page_size": 5}).json()["items"][0]
    assert item["cost_mean"] is not None


def test_backend_complexity_weights_change_complexity_not_cost(app_env):
    c, engine = app_env["client"], app_env["engine"]
    r = c.put("/weights", json={"duration": 0.7, "medical_intensity": 0.1, "time_loss": 0.1, "legal": 0.1})
    assert r.status_code == 202, r.text
    run_jobs(c.app)
    with engine.connect() as conn:
        e = pd.read_sql(select(db.Estimate).order_by(db.Estimate.id), conn)
    new = e[e["weights_version"] == 2].set_index("claim_num")
    old = e[e["weights_version"] == 1].set_index("claim_num").loc[new.index]
    for col in ["cost_low", "cost_median", "cost_high", "cost_mean"]:
        np.testing.assert_allclose(new[col], old[col], rtol=1e-9)
    assert not np.allclose(new["complexity_score"], old["complexity_score"])


def test_backend_rejects_live_inflation_change_for_trained_model(app_env):
    c, engine, tmp = app_env["client"], app_env["engine"], app_env["tmp"]
    before = (tmp / "weights.yaml").read_text()
    with engine.connect() as conn:
        n = conn.execute(select(func.count()).select_from(db.Estimate)).scalar_one()
    r = c.put("/weights", json={"annual_inflation_rate": 0.05})
    assert r.status_code == 422 and "train-cost-model" in r.json()["detail"]
    assert (tmp / "weights.yaml").read_text() == before
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(db.Estimate)).scalar_one() == n
    # re-sending the current rate along with weights is fine
    rate = baseline.load_config(tmp / "weights.yaml")["inflation"]
    assert c.put("/weights", json={"duration": 1, "annual_inflation_rate": rate}).status_code == 202


def test_old_database_gains_new_columns(tmp_path, feats, cfg, pg):
    """A SQLite database from before cost models were swappable comes into PostgreSQL (the
    copy-sqlite step that replaced the in-place upgrade) with every current column; its rows keep
    their values and the newer columns are empty."""
    from sqlalchemy import inspect
    from backend import copy_sqlite
    from tests.conftest import LATER_ESTIMATE_COLUMNS, sqlite_database
    old = {"id": 1, "claim_num": "x", "complexity_score": 50.0, "subscore_duration": 50.0,
           "subscore_medical_intensity": 50.0, "subscore_time_loss": 50.0, "subscore_legal": 50.0,
           "cost_low": 1.0, "cost_median": 5.0, "cost_high": 9.0, "cost_confidence": 40.0,
           "weights_version": 1, "created_at": db.utcnow()}
    sqlite_database(tmp_path / "old.db", [{"claim_num": "x", "is_closed": False, "has_financials": False}],
                    [old], later_columns=False, confidence_required=True)
    copy_sqlite.copy(tmp_path / "old.db", pg.owner)
    with pg.owner.connect() as conn:
        cols = {c["name"] for c in inspect(conn).get_columns("estimates")}
        kept = conn.exec_driver_sql("SELECT cost_median, cost_model FROM estimates").all()
    assert set(LATER_ESTIMATE_COLUMNS) <= cols and kept == [(5.0, None)]


def test_run_init_uses_given_model(tmp_path, clean_dir, feats, cfg, pg):
    baseline.score(feats, baseline.build_tables(feats, cfg), cfg).to_parquet(clean_dir / "estimates.parquet")
    res = db.run_init(clean_dir, pg.owner, ROOT / "config" / "weights.yaml",
                      cost_estimator=LookupCostEstimator(), complexity_estimator=LookupComplexityEstimator())
    assert res["estimates_imported"] == len(feats)
    with pg.owner.connect() as conn:
        models = {r[0] for r in conn.exec_driver_sql("SELECT DISTINCT cost_model FROM estimates")}
    assert models == {"lookup"}


# ---------------------------------------------------------------- extra outputs: outcome chances, per-day path
def test_mixture_gives_outcome_chances(trained, data, cfg):
    import json
    out = trained.predict(data, list(data.features["ClaimNum"]), cfg)
    det = [json.loads(d) for d in out["cost_details"]]
    assert all(set(d) == {"p_zero", "p_medical_only", "p_time_loss"} for d in det)
    assert all(abs(sum(d.values()) - 1) < 1e-3 for d in det)
    assert LookupCostEstimator().predict(data, list(data.features["ClaimNum"]), cfg)["cost_details"].isna().all()


def test_path_for_open_claim_runs_to_its_current_day(trained, data, cfg):
    f = data.features
    cn = f.loc[~f["is_closed"], "ClaimNum"].iloc[0]
    as_of = f.loc[cn, "Date Of Injury"] + pd.Timedelta(days=100)
    path = trained.predict_path(data, cn, cfg, as_of=as_of)
    assert path["day"].tolist() == [0, 30, 90] and not path["out_of_sample"].any()
    now = trained.predict(data, [cn], cfg, as_of=as_of).iloc[0]
    assert path.iloc[-1]["median"] == pytest.approx(now["cost_median"])  # last step = current estimate
    assert ((path["low"] <= path["median"]) & (path["median"] <= path["high"])).all()


def test_path_for_closed_claim_is_out_of_sample_while_it_was_open(trained, data, cfg):
    f = data.features
    ref = baseline.reference_claims(f)
    cn = ref.loc[ref["days_to_close"] > 100, "ClaimNum"].iloc[0]
    path = trained.predict_path(data, cn, cfg)
    dtc = f.loc[cn, "days_to_close"]
    assert path["out_of_sample"].all() and path["day"].iloc[0] == 0
    assert all(d == 0 or d < dtc for d in path["day"])               # only days it was still open
    assert path.iloc[0]["median"] == pytest.approx(trained._oof_day0().loc[cn, "median"])
    assert LookupCostEstimator().predict_path(data, cn, cfg) is None


def test_api_shows_outcome_chances_and_path(app_env):
    c, feats = app_env["client"], app_env["feats"]
    cn = feats.loc[feats["Status"].isin(db.OPEN_STATUSES), "ClaimNum"].iloc[0]
    d = c.get(f"/claims/{cn}").json()
    assert set(d["cost"]["details"]) == {"p_zero", "p_medical_only", "p_time_loss"}
    assert c.get(f"/claims/{cn}/cost-path").status_code == 202       # not stored yet: queued
    run_jobs(c.app)
    p = c.get(f"/claims/{cn}/cost-path").json()
    assert p["supported"] and p["rows"] and p["final_cost"] is None
    assert p["rows"][-1]["day"] == d["cost"]["snapshot_day"]
    assert c.get("/claims/ClaimNum 99999/cost-path").status_code == 404
    closed = feats.loc[feats["is_closed"] & feats["has_financials"], "ClaimNum"].iloc[0]
    assert c.get(f"/claims/{closed}/cost-path").status_code == 202
    run_jobs(c.app)
    pc = c.get(f"/claims/{closed}/cost-path").json()
    assert pc["final_cost"] is not None and all(r["out_of_sample"] for r in pc["rows"])


def test_old_database_with_required_confidence_is_upgraded(tmp_path, feats, cfg, data, pg):
    """An older SQLite database required cost_confidence; it comes into PostgreSQL once (the
    copy-sqlite step that replaced the in-place rebuild) with every row kept."""
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import DBAPIError
    from backend import copy_sqlite
    from tests.conftest import sqlite_database, table_rows
    est = baseline.score(feats, baseline.build_tables(feats, cfg), cfg)
    est = ce.apply_cost(est, LookupCostEstimator().predict(data, list(feats["ClaimNum"]), cfg))
    rows = [dict(r, id=i) for i, r in enumerate(db.estimate_rows(est, cfg["version"], db.utcnow(),
                                                                  db.INITIAL_IMPORT_KEY), start=1)]
    old = tmp_path / "old.db"   # the table as an older database had it: confidence NOT NULL
    sqlite_database(old, db.claim_rows(feats), rows, confidence_required=True)
    before = table_rows(copy_sqlite.open_sqlite(old), db.Estimate.__table__)
    copy_sqlite.copy(old, pg.owner)
    with pg.owner.connect() as conn:
        nullable = {c["name"]: c["nullable"] for c in inspect(conn).get_columns("estimates")}
    assert nullable["cost_confidence"] is True
    assert table_rows(pg.owner, db.Estimate.__table__) == before          # same rows, same ids
    with pytest.raises(DBAPIError):                                       # still append-only
        with pg.owner.begin() as conn:
            conn.execute(text("DELETE FROM estimates"))
    with pytest.raises(copy_sqlite.CopyError):                            # second run changes nothing
        copy_sqlite.copy(old, pg.owner)
    assert table_rows(pg.owner, db.Estimate.__table__) == before
