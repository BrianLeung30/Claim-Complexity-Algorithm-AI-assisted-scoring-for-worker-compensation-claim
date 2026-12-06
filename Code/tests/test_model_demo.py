"""The two-model demo (cost and complexity side by side), on synthetic fixtures only."""
from __future__ import annotations

import importlib.util
import sys

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from tests.conftest import ROOT  # noqa: E402

spec = importlib.util.spec_from_file_location("model_demo", ROOT / "models" / "model-demo" / "demo.py")
md = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = md
spec.loader.exec_module(md)
ex = md.ex
YEAR = 2025


def fake_embed(texts):
    return np.array([[len(t) % (k + 2) for k in range(8)] for t in texts], dtype=np.float32)


@pytest.fixture
def demo(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    feats.to_parquet(tmp_path / "features.parquet", index=False)
    diary.to_parquet(tmp_path / "diary_tasks.parquet", index=False)
    c = ex.load_context(tmp_path, ROOT / "config" / "weights.yaml", embed_fn=fake_embed)
    c.args.min_category_count, c.args.device = 1, "cpu"
    return md.ModelsDemo(c, pd.read_parquet(tmp_path / "diary_tasks.parquet"), YEAR)


@pytest.fixture
def client(demo):
    from fastapi.testclient import TestClient
    return TestClient(md.create_app(demo))


def test_page_and_summary(client, demo):
    assert "Cost and complexity models" in client.get("/").text
    s = client.get("/api/summary").json()
    assert s["holdout_year"] == YEAR and s["cost_metrics"]["0"]["n"] == s["holdout_claims"]
    assert set(s["complexity_metrics"]) == set(md.cxm.FACTORS)
    assert "0" in s["realized"]


def test_held_out_claim_has_both_estimates_kept_separate(client, demo):
    num = client.get("/api/claims").json()["claims"][0]
    d = client.get(f"/api/claims/{num}").json()
    assert len(d["cost"]) == len(d["complexity"]) == len(demo.ctx.stages)
    assert d["cost"][0]["open"] and d["complexity"][0]["open"]        # every claim scored at intake
    for c, x in zip(d["cost"], d["complexity"]):
        assert c["open"] == x["open"]
        if c["open"]:
            assert c["low"] <= c["median"] <= c["high"]
            assert 0 <= x["score"] <= 100 and set(x["factors"]) == set(md.cxm.FACTORS)
            assert "low" not in x and "score" not in c                 # never combined
    assert set(d["happened"]) == set(md.cxm.FACTORS) and d["description"] is None
    assert client.get("/api/claims/NOPE").status_code == 404
    assert client.get("/api/random").json()["claim_number"] in demo.by_num


def test_try_a_claim_gives_both_for_every_day(client, demo):
    r = client.post("/api/predict", json={"injury_date": "2025-04-01", "description": "lifted box, back pain"})
    assert r.status_code == 200
    body = r.json()
    assert len(body["cost"]) == len(body["complexity"]) == len(demo.ctx.stages)
    assert all(row["open"] for row in body["complexity"])
    assert client.post("/api/predict", json={"injury_date": "nope"}).status_code == 422


def test_complexity_score_uses_the_saved_weights(demo):
    num = next(iter(demo.by_num))
    row = demo.claim(num)["complexity"][0]
    w = demo.weights
    slot = md.cxm.SLOT
    expect = sum(w[slot[f]] * row["factors"][f]["subscore"] for f in md.cxm.FACTORS) / sum(w.values())
    assert row["score"] == pytest.approx(min(max(expect, 0), 100))
