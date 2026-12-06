"""Complexity model: labels, factor models, sub-scores, the swappable interface and the backend.
Synthetic fixtures only (no real data, no model download)."""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

pytest.importorskip("lightgbm")

from tests.conftest import ROOT, run_jobs  # noqa: E402

CX_DIR = ROOT / "models" / "complexity-model"
if str(CX_DIR) not in sys.path:
    sys.path.insert(0, str(CX_DIR))

import complexity_eval as cxe_eval  # noqa: E402
import complexity_model as cxm  # noqa: E402
import experiments as ex  # noqa: E402
from backend import db  # noqa: E402
from backend.api import create_app  # noqa: E402
from models import baseline  # noqa: E402
from models import complexity_estimators as cxe  # noqa: E402
from models import cost_estimators as ce  # noqa: E402
from models.complexity_estimators.lookup import LookupComplexityEstimator  # noqa: E402
from models.complexity_estimators.risk_factors import RiskFactorEstimator  # noqa: E402
from models.cost_estimators.lookup import LookupCostEstimator  # noqa: E402

YEARS = [2024, 2025]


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


@pytest.fixture
def ctx(clean_dir):
    c = ex.load_context(clean_dir, ROOT / "config" / "weights.yaml", embed_fn=fake_embed)
    c.args.min_category_count, c.args.device = 1, "cpu"
    diary = pd.read_parquet(clean_dir / "diary_tasks.parquet")
    import dataclasses
    return dataclasses.replace(c, df=cxm.add_labels(c.df, diary))


def new_risk():
    return RiskFactorEstimator(embed_fn=fake_embed, min_year_claims=10)


@pytest.fixture
def trained(data, cfg):
    est = new_risk()
    est.fit(data, cfg)
    return est


# ---------------------------------------------------------------- labels and known factors
def test_labels_by_hand():
    df = pd.DataFrame({
        "ClaimNum": ["a", "b", "c", "d"], "is_closed": [True, True, True, False], "has_financials": [True] * 4,
        "Total Incurred": [100.0, 9000.0, 50.0, 10.0], "Indemnity Paid": [0.0, 500.0, 0.0, 0.0],
        "Medical Paid": [100.0, 8000.0, 50.0, 10.0], "Rehab Paid": [0.0, 0.0, 10.0, 0.0],
        "days_to_close": [30.0, 400.0, 90.0, np.nan], "legal_flag": [False, False, False, False]})
    diary = pd.DataFrame({"ClaimNum": ["a", "b"], "Diary Name": ["Schedule IME", "Call claimant"],
                          "Diary Type": ["Medical", "General"]})
    out = cxm.add_labels(df, diary)
    assert out["lab_time_loss"].tolist()[:3] == [0, 1, 0]
    assert out["lab_heavy_medical"].tolist()[:3] == [0, 1, 0]               # above $5,000
    assert out["lab_long_duration"].tolist()[:3] == [0, 1, 0]               # over 365 days
    assert out["lab_escalation"].tolist()[:3] == [1, 0, 1]                  # IME task / rehab paid
    assert out.loc[3, [f"lab_{f}" for f in cxm.FACTORS]].isna().all()       # open: no label


def test_known_factors_by_day():
    frame = pd.DataFrame({"time_loss": [1.0, 0.0, np.nan], "legal_first_day": [20.0, np.nan, 200.0]})
    k0, k30, k365 = cxm.known_at(frame, 0), cxm.known_at(frame, 30), cxm.known_at(frame, 365)
    assert np.isnan(k0["time_loss"]).all() and k30["time_loss"][:2].tolist() == [1.0, 0.0]
    assert np.isnan(k30["time_loss"][2])                                     # no financial record
    assert k30["escalation"][0] == 1 and np.isnan(k30["escalation"][1:]).all()
    assert (k365["long_duration"] == 1).all() and np.isnan(k30["long_duration"]).all()
    assert np.isnan(k365["heavy_medical"]).all()                             # never assumed


def test_subscores_overall_and_reasons_by_hand():
    ref = {0: {f: np.array([0.1, 0.2, 0.3, 0.4]) for f in cxm.FACTORS},
           365: {f: np.array([0.0, 1.0, 1.0, 1.0]) for f in cxm.FACTORS}}   # e.g. known at a year
    probs = {f: np.array([0.25, 1.0]) for f in cxm.FACTORS}
    probs.update({f"known_{f}": np.array([False, f == "time_loss"]) for f in cxm.FACTORS})
    sub = cxm.subscores(probs, ref, 0)
    assert sub["time_loss"].tolist() == [50.0, 100.0]
    # ranked against claims of the same age; ties take the middle rank
    later = cxm.subscores(probs, ref, np.array([0, 365]))
    assert later["time_loss"].tolist() == [50.0, 62.5]          # (1 below + 3 equal / 2) / 4
    w = {"duration": 3, "medical_intensity": 1, "time_loss": 0, "legal": 0}
    assert cxm.overall(sub, w).tolist() == [50.0, 100.0]
    r = cxm.reasons(probs, later, {"duration": 1, "medical_intensity": 0, "time_loss": 2, "legal": 0},
                    days=np.array([0, 365]))
    assert r[1][0] == "Time loss: already happened"
    assert r[0][0] == "Time loss: 25% chance (above 50% of new claims)"
    assert cxm.reasons({**probs, "known_time_loss": np.array([False, False])}, later,
                       {"duration": 0, "medical_intensity": 0, "time_loss": 1, "legal": 0},
                       days=np.array([0, 365]))[1][0].endswith("of claims at day 365)")


def test_auc_and_calibration_by_hand():
    assert cxe_eval.auc(np.array([0.1, 0.4, 0.35, 0.8]), np.array([0, 0, 1, 1])) == pytest.approx(0.75)
    c = cxe_eval.calib(np.array([0.2, 0.2, 0.8, 0.8]), np.array([0, 0, 1, 1]), bins=2)
    assert c["predicted_over_observed"] == pytest.approx(1.0) and c["ece"] == pytest.approx(0.2)


# ---------------------------------------------------------------- the factor models
def test_model_chances_valid_and_known_factors_certain(ctx):
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    m = cxm.ComplexityModel(ctx).fit(tr)
    test = m.fctx.df.loc[te]
    for day in ctx.stages:
        e = ex.tp.eligible(test, day)
        if not e.any():
            continue
        p = m.predict(test.loc[e], day)
        for f in cxm.FACTORS:
            assert ((p[f] >= 0) & (p[f] <= 1)).all()
        if day >= 30:
            tl = test.loc[e, "time_loss"].to_numpy()
            known = ~np.isnan(tl)
            assert (p["time_loss"][known] == tl[known]).all() and p["known_time_loss"][known].all()
    assert set(m.reference) <= set(ctx.stages) and 0 in m.reference
    assert all(set(r) == set(cxm.FACTORS) for r in m.reference.values())


def test_intake_chance_ignores_later_information(ctx):
    """No leak: a test claim's Loss Type, time loss and legal involvement can't move its intake score."""
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    m = cxm.ComplexityModel(ctx).fit(tr)
    test = m.fctx.df.loc[te].copy()
    a = m.predict(test, 0)
    rng = np.random.default_rng(0)
    for c in ("Loss Type", "time_loss", "legal_first_day"):
        test[c] = test[c].to_numpy()[rng.permutation(len(test))]
    b = m.predict(test, 0)
    for f in cxm.FACTORS:
        np.testing.assert_allclose(a[f], b[f])


def test_touch_points_are_not_inputs(ctx):
    _, tr, _ = ex.folds(ctx.df, YEARS)[-1]
    m = cxm.ComplexityModel(ctx).fit(tr)
    names = " ".join(b.name for b in m.blocks).lower()
    assert "diary" not in names and "task" not in names and "legal" not in names


# ---------------------------------------------------------------- the swappable interface (both models)
@pytest.mark.parametrize("name", list(cxe.REGISTRY))
def test_contract(name, data, cfg, tmp_path):
    est = LookupComplexityEstimator() if name == "lookup" else new_risk()
    est.fit(data, cfg)
    nums = list(data.features["ClaimNum"])
    out = est.predict(data, nums, cfg)
    assert list(out.columns) == cxe.OUTPUT_COLUMNS and out["ClaimNum"].tolist() == nums
    subs = out[[f"subscore_{s}" for s in cxe.SLOTS]]
    assert subs.stack().between(0, 100).all() and out["complexity_score"].between(0, 100).all()
    w = cfg["weights"]
    expect = sum(w[s] * out[f"subscore_{s}"] for s in cxe.SLOTS) / sum(w.values())
    np.testing.assert_allclose(out["complexity_score"], expect.clip(0, 100), rtol=1e-6)  # the dashboard formula
    assert (out["complexity_model"] == est.name).all()
    # a claim's own final outcome is never an input: change open claims' final cost and closing
    # (time loss recorded so far is current information and is allowed from day 30, tested below)
    f2 = data.features.copy()
    is_open = ~f2["is_closed"].astype(bool)
    f2.loc[is_open, ["Total Incurred", "Medical Paid", "Rehab Paid"]] = 9e9
    f2.loc[is_open, "days_to_close"] = 9999.0
    again = est.predict(ce.ClaimData(f2, data.diary, source=data.source), nums, cfg)
    np.testing.assert_allclose(again["complexity_score"], out["complexity_score"])
    # different weights change the score, never the sub-scores
    w2 = {**cfg, "weights": {**w, "duration": 5.0}}
    out2 = est.predict(data, nums, w2)
    np.testing.assert_allclose(out2[subs.columns], subs)
    if name != "lookup":
        est.save(tmp_path / "saved")
        loaded = type(est).load(tmp_path / "saved")
        loaded.embed_fn = fake_embed
        pd.testing.assert_frame_equal(loaded.predict(data, nums, cfg), out)


def test_risk_model_details_and_out_of_sample_closed_claims(trained, data, cfg):
    f = data.features
    out = trained.predict(data, list(f["ClaimNum"]), cfg).set_index("ClaimNum")
    det = json.loads(out["complexity_details"].iloc[0])
    assert {f"p_{x}" for x in cxm.FACTORS} | {f"known_{x}" for x in cxm.FACTORS} == set(det)
    ref = list(baseline.reference_claims(f)["ClaimNum"])
    assert set(ref) == set(trained._oof_day0().index) and (out.loc[ref, "complexity_snapshot_day"] == 0).all()
    assert out["reason_1"].notna().all()
    assert {"validation_year", "by_factor"} <= set(trained.report)


def test_apply_complexity_leaves_cost_alone(data, cfg):
    f = data.features
    scored = baseline.score(f, baseline.build_tables(f, cfg), cfg)
    cx = LookupComplexityEstimator().predict(data, list(f["ClaimNum"]), cfg).assign(complexity_score=7.0)
    out = cxe.apply_complexity(scored, cx)
    assert (out["complexity_score"] == 7.0).all()
    for c in ("cost_low", "cost_median", "cost_high"):
        assert out[c].tolist() == scored[c].tolist()


def test_promotion_and_registry(data, cfg, tmp_path):
    mcfg = ce.read_models_config(ROOT / "config" / "models.yaml")
    mcfg["complexity_artifacts_dir"] = {"value": str(tmp_path / "cx")}
    rules = mcfg["complexity_promotion"]
    good = {"by_factor": {"time_loss": {"0": {"n": 500, "positives": 100, "observed_rate": 0.2, "auc": 0.7,
                                               "predicted_over_observed": 1.1}}}}
    assert cxe.promotion_failures(good, rules) == []
    bad = json.loads(json.dumps(good)); bad["by_factor"]["time_loss"]["0"]["auc"] = 0.5
    assert len(cxe.promotion_failures(bad, rules)) == 1
    with pytest.raises(ce.ModelNotTrained):
        cxe.load("risk_factors", cxe.artifacts_root(mcfg))
    strict = {**mcfg, "complexity_promotion": {**rules, "min_claims": 0, "min_positives": 0, "min_auc": 0.999}}
    res = cxe.train_and_save(data, cfg, strict, estimator=new_risk())
    assert not res["promoted"]
    with pytest.raises(ce.ModelNotTrained):
        cxe.load("risk_factors", cxe.artifacts_root(mcfg))
    assert cxe.train_and_save(data, cfg, strict, estimator=new_risk(), force=True)["promoted"]
    assert isinstance(cxe.load("risk_factors", cxe.artifacts_root(mcfg)), RiskFactorEstimator)


# ---------------------------------------------------------------- backend with the trained complexity model
@pytest.fixture
def app_env(tmp_path, feats, clean_dir, trained, cfg, pg):
    for name in ("weights.yaml", "workload.yaml"):
        shutil.copy(ROOT / "config" / name, tmp_path / name)
    data = ce.ClaimData.from_clean_dir(clean_dir)
    est = baseline.score(feats, baseline.build_tables(feats, cfg), cfg)
    est = ce.apply_cost(est, LookupCostEstimator().predict(data, list(feats["ClaimNum"]), cfg))
    est = cxe.apply_complexity(est, trained.predict(data, list(feats["ClaimNum"]), cfg))
    engine = pg.owner                    # PostgreSQL test database (tests/conftest.py)
    db.init_db(engine, feats, est, cfg["version"])
    app = create_app(pg.app, tmp_path / "weights.yaml", tmp_path / "workload.yaml",
                     cost_estimator=LookupCostEstimator(), complexity_estimator=trained, clean_dir=clean_dir)
    return {"client": TestClient(app), "engine": engine, "feats": feats}


def test_backend_serves_the_complexity_model(app_env):
    c, feats = app_env["client"], app_env["feats"]
    info = c.get("/complexity-model").json()
    assert info["name"] == "risk_factors" and info["slot_labels"]["legal"] == "Escalation"
    cn = feats.loc[feats["Status"].isin(db.OPEN_STATUSES), "ClaimNum"].iloc[0]
    d = c.get(f"/claims/{cn}").json()
    assert d["complexity"]["model"] == "risk_factors" and "p_time_loss" in d["complexity"]["details"]
    assert "p_time_loss" not in (d["cost"].get("details") or {})          # separate from cost
    r = c.post("/estimate", json={"claim_number": cn})
    assert r.status_code == 201 and r.json()["complexity"]["model"] == "risk_factors"


def test_backend_weights_change_complexity_not_cost(app_env):
    c, engine = app_env["client"], app_env["engine"]
    r = c.put("/weights", json={"duration": 0.7, "medical_intensity": 0.1, "time_loss": 0.1, "legal": 0.1})
    assert r.status_code == 202, r.text
    run_jobs(c.app)
    with engine.connect() as conn:
        e = pd.read_sql(select(db.Estimate).order_by(db.Estimate.id), conn)
    new = e[e["weights_version"] == 2].set_index("claim_num")
    old = e[e["weights_version"] == 1].set_index("claim_num").loc[new.index]
    for col in ["cost_low", "cost_median", "cost_high"]:
        np.testing.assert_allclose(new[col], old[col])
    for s in cxe.SLOTS:
        np.testing.assert_allclose(new[f"subscore_{s}"], old[f"subscore_{s}"])   # sub-scores unchanged
    assert not np.allclose(new["complexity_score"], old["complexity_score"])
    # the stored overall score equals the dashboard's preview formula with the new weights
    w = {"duration": 0.7, "medical_intensity": 0.1, "time_loss": 0.1, "legal": 0.1}
    expect = sum(w[s] * new[f"subscore_{s}"] for s in cxe.SLOTS) / sum(w.values())
    np.testing.assert_allclose(new["complexity_score"], expect, rtol=1e-6)


def test_recorded_time_loss_makes_the_factor_certain_for_open_claims(trained, data, cfg):
    f = data.features
    cn = f.loc[~f["is_closed"].astype(bool), "ClaimNum"].iloc[0]
    as_of = f.loc[cn, "Date Of Injury"] + pd.Timedelta(days=100)        # day 90 snapshot
    f2 = f.copy()
    f2.loc[cn, ["Indemnity Paid", "has_financials"]] = [1234.0, True]   # wage replacement already paid
    out = trained.predict(ce.ClaimData(f2, data.diary, source=data.source), [cn], cfg, as_of=as_of)
    det = json.loads(out["complexity_details"].iloc[0])
    assert det["known_time_loss"] is True and det["p_time_loss"] == 1.0
    f3 = f.copy()
    f3.loc[cn, ["Indemnity Paid", "has_financials"]] = [0.0, True]       # recorded: no time loss
    none = trained.predict(ce.ClaimData(f3, data.diary, source=data.source), [cn], cfg, as_of=as_of)
    assert out["subscore_time_loss"].iloc[0] > none["subscore_time_loss"].iloc[0]


def test_long_open_claims_are_not_all_pushed_to_the_top(trained, data, cfg):
    """At a year every open claim is long-running, so that factor is typical (50), not 100."""
    f = data.features
    open_ = f.loc[~f["is_closed"].astype(bool), "ClaimNum"].tolist()
    as_of = f.loc[open_, "Date Of Injury"].max() + pd.Timedelta(days=800)   # all past a year
    out = trained.predict(data, open_, cfg, as_of=as_of)
    assert (out["complexity_snapshot_day"] == 365).all()
    assert (out["subscore_duration"] == 50.0).all()
    assert out["complexity_score"].nunique() > 1


# ---------------------------------------------------------------- complexity at each snapshot day
def test_path_for_open_claim_ends_at_the_current_estimate(trained, data, cfg):
    f = data.features
    cn = f.loc[~f["is_closed"].astype(bool), "ClaimNum"].iloc[0]
    as_of = f.loc[cn, "Date Of Injury"] + pd.Timedelta(days=100)
    path = trained.predict_path(data, cn, cfg, as_of=as_of)
    assert [r["day"] for r in path["rows"]] == [0, 30, 90] and path["actual"] is None
    now = trained.predict(data, [cn], cfg, as_of=as_of).iloc[0]
    last = path["rows"][-1]
    assert last["score"] == pytest.approx(now["complexity_score"])
    assert last["subscores"]["legal"] == pytest.approx(now["subscore_legal"])
    assert all(0 <= r["score"] <= 100 and not r["out_of_sample"] for r in path["rows"])


def test_path_for_closed_claim_is_out_of_sample_with_actual_outcomes(trained, data, cfg):
    f = data.features
    ref = baseline.reference_claims(f)
    cn = ref.loc[ref["days_to_close"] > 100, "ClaimNum"].iloc[0]
    path = trained.predict_path(data, cn, cfg)
    days = [r["day"] for r in path["rows"]]
    assert days[0] == 0 and all(d == 0 or d < f.loc[cn, "days_to_close"] for d in days)
    assert all(r["out_of_sample"] for r in path["rows"])
    assert set(path["actual"]) == set(cxm.FACTORS)
    assert path["actual"]["time_loss"] == bool(f.loc[cn, "Indemnity Paid"] > 0)
    stored = trained.predict(data, [cn], cfg).iloc[0]
    assert path["rows"][0]["score"] == pytest.approx(stored["complexity_score"])   # intake = stored estimate
    assert LookupComplexityEstimator().predict_path(data, cn, cfg) is None


def test_api_complexity_path(app_env):
    c, feats = app_env["client"], app_env["feats"]
    cn = feats.loc[feats["Status"].isin(db.OPEN_STATUSES), "ClaimNum"].iloc[0]
    assert c.get(f"/claims/{cn}/complexity-path").status_code == 202  # not stored yet: queued
    run_jobs(c.app)
    p = c.get(f"/claims/{cn}/complexity-path").json()
    d = c.get(f"/claims/{cn}").json()
    assert p["supported"] and p["model"] == "risk_factors" and p["actual"] is None
    assert p["rows"][-1]["day"] == d["complexity"]["snapshot_day"]
    assert p["rows"][-1]["score"] == pytest.approx(d["complexity"]["score"])
    assert set(p["rows"][0]["subscores"]) == set(cxe.SLOTS)
    assert "low" not in p["rows"][0] and "median" not in p["rows"][0]         # no cost in complexity
    assert c.get("/claims/ClaimNum 99999/complexity-path").status_code == 404
