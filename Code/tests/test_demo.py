"""Cost model object and local demo, on synthetic fixtures (no real data, no model download)."""
from __future__ import annotations

import importlib.util
import sys

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from tests.conftest import ROOT  # noqa: E402

HERE = ROOT / "models" / "expected-payout-model"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import experiments as ex  # noqa: E402
import cost_model as cm  # noqa: E402

demo_mod = _load("expected_payout_demo", HERE / "demo.py")
YEAR = 2025


def fake_embed(texts):
    return np.array([[len(t) % (k + 2) for k in range(8)] for t in texts], dtype=np.float32)


@pytest.fixture
def ctx(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    feats.to_parquet(tmp_path / "features.parquet", index=False)
    diary.to_parquet(tmp_path / "diary_tasks.parquet", index=False)
    c = ex.load_context(tmp_path, ROOT / "config" / "weights.yaml", embed_fn=fake_embed)
    c.args.min_category_count, c.args.device = 1, "cpu"
    c.cfg["min_n"] = 5
    return c


def test_cost_model_matches_the_selected_experiment(ctx):
    [(_, tr, te)] = ex.folds(ctx.df, [YEAR])
    e = ex.EXPERIMENTS["feat_text_lean"]
    want = e.fn(ctx, tr, te, **e.options)
    model = cm.CostModel(ctx).fit(tr)
    test = model.fctx.df.loc[te]
    for day in ctx.stages:
        m = ex.tp.eligible(test, day)
        got = model.predict(test.loc[m], day)
        w = want[want["day"] == day]
        for k in ("low", "median", "high", "mean"):
            np.testing.assert_allclose(got[k], w[k].to_numpy(), rtol=1e-9)
        parts = np.column_stack([got[f"p_{n}"] for n in cm.PART_NAMES])
        np.testing.assert_allclose(parts.sum(axis=1), 1.0, rtol=1e-9)


def test_new_claim_uses_only_what_is_known(ctx):
    [(_, tr, _)] = ex.folds(ctx.df, [YEAR])
    model = cm.CostModel(ctx).fit(tr)
    base = {"injury_date": "2025-03-01", "description": "lifted box, back pain", "prior_claims": 0}
    f1 = model.new_claim_frame({**base, "loss_type": "Indemnity", "time_loss": 1})
    f2 = model.new_claim_frame({**base, "loss_type": "Medical Only", "time_loss": 0})
    p1, p2 = model.predict(f1, 0), model.predict(f2, 0)
    assert all(p1[k][0] == pytest.approx(p2[k][0]) for k in ("low", "median", "high", "mean"))  # day 0
    for day in ctx.stages:
        p = model.predict(f1, day)
        assert p["low"][0] <= p["median"][0] <= p["high"][0] and p["mean"][0] > 0
    with pytest.raises(ValueError):
        model.new_claim_frame({"injury_date": "not a date"})


@pytest.fixture
def client(ctx):
    from fastapi.testclient import TestClient

    demo = demo_mod.Demo(ctx, YEAR)
    return TestClient(demo_mod.create_app(demo)), demo


def test_demo_api(client):
    c, demo = client
    assert c.get("/").status_code == 200 and "Expected-payout model demo" in c.get("/").text
    s = c.get("/api/summary").json()
    assert s["holdout_year"] == YEAR and set(s["metrics"]) == {str(d) for d in demo.ctx.stages}
    assert s["metrics"]["0"]["n"] == s["holdout_claims"]
    nums = c.get("/api/claims").json()["claims"]
    assert nums and c.get("/api/claims?q=zzz-no-match").json()["claims"] == []
    d = c.get(f"/api/claims/{nums[0]}").json()
    assert d["final_cost"] >= 0 and len(d["predictions"]) == len(demo.ctx.stages)
    assert d["description"] is None and d["description_words"] >= 0  # hidden unless asked
    for r in d["predictions"]:
        if r["open"]:
            assert r["low"] <= r["median"] <= r["high"] and isinstance(r["inside"], bool)
    assert d["predictions"][0]["open"]  # every claim is scored at day 0
    assert c.get("/api/claims/NOPE").status_code == 404
    rnd = c.get("/api/random").json()["claim_number"]
    assert rnd in demo.by_num


def test_demo_predict_endpoint(client):
    c, demo = client
    r = c.post("/api/predict", json={"injury_date": "2025-05-01", "loss_cause": "", "description": "cut finger"})
    assert r.status_code == 200 and len(r.json()["predictions"]) == len(demo.ctx.stages)
    assert c.post("/api/predict", json={"injury_date": ""}).status_code == 422


def test_descriptions_shown_only_when_asked(ctx):
    demo = demo_mod.Demo(ctx, YEAR, show_descriptions=True)
    num = next(iter(demo.by_num))
    assert demo.claim(num)["description"] is not None
