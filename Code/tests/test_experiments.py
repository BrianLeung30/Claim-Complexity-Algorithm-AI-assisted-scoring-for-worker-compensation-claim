"""Phase 0 evaluation harness, on synthetic fixtures (no real data, no model download)."""
from __future__ import annotations

import importlib.util
import json
import sys

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("torch")

from tests.conftest import ROOT  # noqa: E402

HERE = ROOT / "models" / "expected-payout-model"


def _load(name: str, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ex = _load("expected_payout_experiments", HERE / "experiments.py")
YEARS = [2024, 2025]


def fake_embed(texts):
    return np.array([[len(t) % (k + 2) for k in range(8)] for t in texts], dtype=np.float32)


@pytest.fixture
def ctx(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    feats.to_parquet(tmp_path / "features.parquet", index=False)
    diary.to_parquet(tmp_path / "diary_tasks.parquet", index=False)
    c = ex.load_context(tmp_path, ROOT / "config" / "weights.yaml", embed_fn=fake_embed)
    c.args.min_category_count, c.args.epochs, c.args.patience, c.args.device = 1, 10, 3, "cpu"
    c.cfg["min_n"] = 5
    return c


def test_folds_train_strictly_before_test_year(ctx):
    fs = ex.folds(ctx.df, YEARS)
    assert [y for y, *_ in fs] == YEARS
    for year, tr, te in fs:
        assert (ctx.df.loc[tr, "injury_year"] < year).all()
        assert (ctx.df.loc[te, "injury_year"] == year).all()
        assert ctx.df.loc[np.r_[tr, te], "is_closed"].all()  # closed claims with known cost only
        assert not set(tr) & set(te)


def test_folds_skip_empty_years(ctx):
    assert [y for y, *_ in ex.folds(ctx.df, [1990, 2025])] == [2025]
    with pytest.raises(SystemExit):
        ex.folds(ctx.df, [1990])


@pytest.mark.parametrize("name", list(ex.EXPERIMENTS))
def test_each_experiment_runs_and_respects_eligibility(ctx, tmp_path, name):
    m = ex.run_experiment(name, ctx, YEARS, tmp_path / "exp")
    pred = pd.read_parquet(tmp_path / "exp" / name / "predictions.parquet")
    assert set(pred["fold"]) == set(YEARS)
    assert (pred["low"] <= pred["median"]).all() and (pred["median"] <= pred["high"]).all()
    # after day 0 only claims still open at that day are scored
    dtc = ctx.df.set_index("ClaimNum")["days_to_close"]
    later = pred[pred["day"] > 0]
    assert (dtc.loc[later["ClaimNum"]].to_numpy() > later["day"].to_numpy()).all()
    # day 0 covers every test claim exactly once per fold
    n_test = sum(len(te) for _, _, te in ex.folds(ctx.df, YEARS))
    assert m["by_day"]["0"]["n"] == n_test == (pred["day"] == 0).sum()
    assert set(m["by_day"]["0"]["miss_median_by_fold"]) == {str(y) for y in YEARS}
    # every model also gives an average (expected-cost) prediction, so bias is measurable
    assert pred["mean"].notna().all() and (pred["mean"] > 0).all()
    assert m["by_day"]["0"]["bias_ratio"] is not None


LATER = ["Loss Type", "time_loss", "legal_first_day"]  # only known from day 30


def _shuffle_later(ctx, rows=None, seed=1):
    """Same claims, but every later-arriving value moved to a different claim (within ``rows``)."""
    rng = np.random.default_rng(seed)
    df = ctx.df.copy()
    rows = df.index.to_numpy() if rows is None else rows
    for c in LATER:
        df.loc[rows, c] = df.loc[rows, c].to_numpy()[rng.permutation(len(rows))]
    return ex.Context(df=df, y=ctx.y, cfg=ctx.cfg, stages=ctx.stages, args=ctx.args, clean_dir=ctx.clean_dir,
                      embed_fn=ctx.embed_fn)


def _day0_equal_later_differs(a, b):
    a0, b0 = a[a["day"] == 0].reset_index(drop=True), b[b["day"] == 0].reset_index(drop=True)
    pd.testing.assert_frame_equal(a0, b0)
    assert not np.allclose(a.loc[a["day"] > 0, "median"], b.loc[b["day"] > 0, "median"])  # used later


# lookup and timing_0 use Loss Type at day 0 on purpose (tested separately below)
@pytest.mark.parametrize("name", [n for n in ex.EXPERIMENTS if n not in ("lookup", "timing_0")])
def test_test_claims_day0_prediction_ignores_their_later_information(ctx, name):
    """No leak: changing a test claim's later information can't change its day-0 prediction."""
    e = ex.EXPERIMENTS[name]
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    _day0_equal_later_differs(e.fn(ctx, tr, te, **e.options),
                              e.fn(_shuffle_later(ctx, rows=te), tr, te, **e.options))


@pytest.mark.parametrize("fn, options", [(ex.exp_lookup, {"loss_type_from": 30}),
                                         (ex.exp_trees, {"model": "lgbm", "per_day": True})])
def test_day0_models_never_see_later_information(ctx, fn, options):
    """Stronger, for models whose day-0 part is trained on day-0 inputs only: shuffling later
    information anywhere, training claims included, leaves day-0 predictions unchanged."""
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    _day0_equal_later_differs(fn(ctx, tr, te, **options), fn(_shuffle_later(ctx), tr, te, **options))


def test_timing_0_uses_loss_type_at_day0(ctx):
    e = ex.EXPERIMENTS["timing_0"]
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    a = e.fn(ctx, tr, te, **e.options)
    b = e.fn(_shuffle_later(ctx, rows=te), tr, te, **e.options)
    cols = ["low", "median", "high", "mean"]
    assert not np.allclose(a.loc[a["day"] == 0, cols], b.loc[b["day"] == 0, cols])


def test_unfair_lookup_uses_loss_type_at_day0(ctx):
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    a = ex.exp_lookup(ctx, tr, te)
    b = ex.exp_lookup(_shuffle_later(ctx), tr, te)
    assert not np.allclose(a.loc[a["day"] == 0, "median"], b.loc[b["day"] == 0, "median"])


def test_mixture_single_part_by_hand():
    # one part, centre log1p(1000), errors spread evenly over -1..+1 on log scale
    res = np.sort(np.linspace(-1, 1, 201))
    mu = np.array([[np.log1p(1000.0)]])
    Q = ex.mixture_quantiles(np.ones((1, 1)), mu, [res], [0.1, 0.5, 0.9])[0]
    expect = np.expm1(np.log1p(1000.0) + np.array([-0.8, 0.0, 0.8]))
    assert Q == pytest.approx(expect, rel=0.03)  # grid step is 0.0125 on log scale
    mean = ex.mixture_mean(np.ones((1, 1)), mu, [res])[0]
    assert mean == pytest.approx(np.mean(np.expm1(np.log1p(1000.0) + res)))


def test_mixture_with_zero_point_mass():
    # 30% of claims close at $0, the rest at about $5,000
    p = np.array([[0.3, 0.7]])
    mu = np.array([[0.0, np.log1p(5000.0)]])
    res = [np.array([0.0]), np.array([0.0])]
    Q = ex.mixture_quantiles(p, mu, res, [0.1, 0.5, 0.9])[0]
    assert Q[0] == pytest.approx(0.0, abs=1e-6)
    assert Q[1] == pytest.approx(5000.0, rel=0.02) and Q[2] == pytest.approx(5000.0, rel=0.02)
    assert ex.mixture_mean(p, mu, res)[0] == pytest.approx(0.7 * 5000.0, rel=1e-6)


def test_component_labels(ctx):
    rows = ctx.df.index.to_numpy()
    y = ctx.y[rows]
    lab, k, point = ex.component_labels(ctx, rows, "zero_time_loss", y)
    assert k == 3 and point == 0
    assert (lab[np.expm1(y) < 1] == 0).all()
    tl = ctx.df["time_loss"].to_numpy() == 1
    assert (lab[(np.expm1(y) >= 1) & tl] == 2).all()
    lab2, k2, _ = ex.component_labels(ctx, rows, "time_loss", y)
    assert k2 == 2 and (lab2 == tl.astype(int)).all()


def test_trend_round_trip(ctx):
    """With a trend, predictions are converted back to each claim's own year before scoring."""
    _, tr, te = ex.folds(ctx.df, YEARS)[-1]
    f = ex._trend_factor(ctx, te, 0.05)
    years = ctx.df.loc[te, "injury_year"].to_numpy(dtype=float)
    assert f == pytest.approx(1.05 ** (ctx.cfg["as_of_year"] - years))
    p = ex.exp_trees(ctx, tr, te, model="lgbm", per_day=True, inflation=0.05)
    assert (p["mean"] > 0).all()


def test_tree_frame_hides_later_blocks(ctx):
    f0, f30 = ex.tree_frame(ctx.df, 0), ex.tree_frame(ctx.df, 30)
    for col in ("loss_type", "time_loss", "legal"):
        assert f0[col].isna().all() and f30[col].notna().any()
    assert (f0["snapshot_day"] == 0).all() and "description" not in f0


def test_same_claims_view_uses_one_cohort(ctx, tmp_path):
    m = ex.run_experiment("linear_no_text", ctx, YEARS, tmp_path / "exp")
    pred = pd.read_parquet(tmp_path / "exp" / "linear_no_text" / "predictions.parquet")
    for T, v in m["same_claims"].items():
        assert v["n"] == (pred["day"] == int(T)).sum()
        assert all(int(d) <= int(T) for d in v["miss_median_at_day"])


def test_summarize_by_hand():
    pred = pd.DataFrame({"fold": [1, 1, 2, 1], "ClaimNum": ["a", "b", "c", "a"], "day": [0, 0, 0, 30],
                         "actual": [100.0, 300.0, 200.0, 100.0], "low": [50.0] * 4,
                         "median": [100.0, 100.0, 100.0, 200.0], "high": [400.0] * 4})
    s = ex.summarize(pred, [0, 30])
    assert s["by_day"]["0"]["n"] == 3
    assert s["by_day"]["0"]["miss_median"] == pytest.approx(1.0)       # misses 0, 2, 1
    assert s["by_day"]["0"]["miss_median_by_fold"] == {"1": pytest.approx(1.0), "2": pytest.approx(1.0)}
    assert s["same_claims"]["30"]["n"] == 1                             # only claim a is open at 30
    assert s["same_claims"]["30"]["miss_median_at_day"] == {"0": pytest.approx(0.0), "30": pytest.approx(1.0)}


def test_compare_writes_summary(ctx, tmp_path):
    root = tmp_path / "exp"
    for n in ("lookup", "linear_no_text"):
        ex.run_experiment(n, ctx, YEARS, root)
    text = ex.compare(root)
    assert (root / "summary.md").read_text(encoding="utf-8") == text
    assert "lookup" in text and "linear_no_text" in text and "Same claims" in text
    assert "not comparable" not in text
    # results on different test years are flagged
    m = json.loads((root / "lookup" / "metrics.json").read_text())
    m["test_years"] = [2025]
    (root / "lookup" / "metrics.json").write_text(json.dumps(m))
    assert "not comparable" in ex.compare(root)


def test_outputs_inside_repo_must_be_under_data():
    with pytest.raises(SystemExit):
        ex.main(["run", "lookup", "--out-root", str(HERE / "results")])


def test_conformal_shifts_reach_target_on_calibration_claims():
    rng = np.random.default_rng(0)
    y = rng.normal(8.0, 1.5, 999)                          # log1p cost
    P = np.tile(np.expm1([7.5, 8.0, 8.5]), (len(y), 1))   # far too narrow
    down, up = ex.conformal_shifts(P, y, 0.1, 0.1)
    assert down > 0 and up > 0
    Q = ex.apply_shifts(P, down, up)
    assert np.mean(y < np.log1p(Q[:, 0])) <= 0.1 + 1e-9
    assert np.mean(y > np.log1p(Q[:, 2])) <= 0.1 + 1e-9
    assert np.mean((y >= np.log1p(Q[:, 0])) & (y <= np.log1p(Q[:, 2]))) == pytest.approx(0.8, abs=0.01)
    # a range that is too wide gets narrowed (negative shifts), never past the median
    wide = np.tile(np.expm1([2.0, 8.0, 14.0]), (len(y), 1))
    d2, u2 = ex.conformal_shifts(wide, y, 0.1, 0.1)
    assert d2 < 0 and u2 < 0
    W = ex.apply_shifts(wide, d2, u2)
    assert (W[:, 0] <= W[:, 1]).all() and (W[:, 1] <= W[:, 2]).all()


def test_conformalize_uses_groups_and_falls_back_when_small():
    rng = np.random.default_rng(1)
    y = np.r_[rng.normal(8, 0.3, 200), rng.normal(8, 2.0, 200), rng.normal(8, 1, 10)]  # narrow vs wide spread
    g = np.r_[np.zeros(200), np.ones(200), np.full(10, 2)].astype(int)
    P = np.tile(np.expm1([7.0, 8.0, 9.0]), (len(y), 1))
    out = ex.conformalize(P, y, g, P, g, [0.1, 0.5, 0.9])
    for k in (0, 1):
        inside = (y[g == k] >= np.log1p(out[g == k, 0])) & (y[g == k] <= np.log1p(out[g == k, 2]))
        assert inside.mean() == pytest.approx(0.8, abs=0.02)
    whole = ex.apply_shifts(P[:1], *ex.conformal_shifts(P, y, 0.1, 0.1))
    np.testing.assert_allclose(out[g == 2][0], whole[0])     # group of 10: whole-day shift


def test_calib_groups_use_only_known_information(ctx):
    test = ctx.df.reset_index(drop=True)
    P = np.tile([10.0, 100.0, 1000.0], (len(test), 1))
    P[:, 1] = np.linspace(1, 1e4, len(test))
    cuts = np.quantile(np.log1p(P[:, 1]), [1 / 3, 2 / 3])
    g0 = ex.calib_groups(test, 0, P, "group", cuts)          # day 0: thirds of predicted median
    assert set(g0) == {0, 1, 2} and (np.diff(g0) >= 0).all()
    g30 = ex.calib_groups(test, 30, P, "group", cuts)        # day 30: time-loss status
    tl = test["time_loss"].to_numpy(dtype=float)
    assert (g30[tl == 1] == 1).all() and (g30[tl == 0] == 0).all() and (g30[np.isnan(tl)] == 2).all()
    assert (ex.calib_groups(test, 30, P, "day", cuts) == 0).all()


@pytest.mark.parametrize("source", ["random", "latest"])
def test_calib_split(ctx, source):
    _, tr, _ = ex.folds(ctx.df, YEARS)[-1]
    rest, cal = ex.calib_split(ctx, tr, source, 0.2, 0)
    assert not set(rest) & set(cal) and set(rest) | set(cal) == set(tr)
    if source == "latest":
        years = ctx.df["injury_year"]
        assert (years.loc[cal] == years.loc[tr].max()).all()


def test_coverage_by_group_in_metrics(ctx, tmp_path):
    m = ex.run_experiment("conf_group", ctx, YEARS, tmp_path / "exp")
    g = m["by_day"]["30"]["coverage_by_group"]
    assert set(g) == set(ex.CLAIM_GROUPS)
    assert sum(v["n"] for v in g.values()) == m["by_day"]["30"]["n"]
    assert "by kind of claim" in ex.compare(tmp_path / "exp")


def test_history_stats_only_counts_events_before_each_claim():
    keys = np.array(["a", "a", "a", "b"])
    when = np.array([10.0, 20.0, 30.0, 30.0])
    ev_keys, ev_time = np.array(["a", "a", "b"]), np.array([15.0, 20.0, 5.0])
    h = ex.history_stats(keys, when, ev_keys, ev_time, {"y": np.array([1.0, 3.0, 7.0])})
    assert h["n"].tolist() == [0, 1, 2, 1]                 # an event at the same moment is not before
    assert h["y_sum"].tolist() == [0.0, 1.0, 4.0, 7.0]
    assert np.isnan(h["y_max"][0]) and h["y_max"][1:].tolist() == [1.0, 3.0, 7.0]


@pytest.mark.parametrize("name", list(ex.FEATURE_SETS))
def test_feature_sets_align_and_use_no_later_costs(ctx, name):
    _, tr, _ = ex.folds(ctx.df, YEARS)[-1]
    out, blocks = ex.FEATURE_SETS[name](ctx, tr)
    assert out.index.equals(ctx.df.index) and len(blocks) == out.shape[1]
    assert all(b.available_from == 0 for b in blocks)
    # changing the cost of claims that closed after everyone's injury changes nothing
    late = (ctx.df["Date Of Injury"] + pd.to_timedelta(ctx.df["days_to_close"], unit="D")
            > ctx.df["Date Of Injury"].max()).to_numpy()
    if late.any():
        y2 = ctx.y.copy()
        y2[late] += 3.0
        out2, _ = ex.FEATURE_SETS[name](dataclasses_replace(ctx, y=y2), tr)
        pd.testing.assert_frame_equal(out, out2)


def dataclasses_replace(c, **kw):
    import dataclasses
    return dataclasses.replace(c, **kw)


def test_group_history_is_smoothed_toward_overall_average(ctx):
    out, _ = ex.feat_group_history(ctx, ctx.df.index.to_numpy())
    has = out["hist_insured_n"] > 0
    assert out.loc[~has, "hist_insured_cost"].dropna().nunique() <= ctx.df.loc[~has, "Date Of Injury"].nunique()
    assert out["hist_insured_cost"].dropna().between(np.nanmin(ctx.y), np.nanmax(ctx.y)).all()


def test_feature_options(ctx):
    _, tr, _ = ex.folds(ctx.df, YEARS)[-1]
    c2, blocks = ex.feature_blocks(ctx, tr, {"drop": ["insured"], "extra": ["keywords"],
                                             "available_from": {"loss_type": 7}})
    names = [b.name for b in blocks]
    assert "insured" not in names and "kw_surgery" in names and "kw_surgery" in c2.df
    assert next(b for b in blocks if b.name == "loss_type").available_from == 7
    f7 = ex.tree_frame(c2.df, 7, blocks)
    assert f7["loss_type"].notna().any() and f7["legal"].isna().all() and "insured" not in f7
    with pytest.raises(ValueError):
        ex.feature_blocks(ctx, tr, {"drop": ["no_such_block"]})
    with pytest.raises(ValueError):
        ex.feature_blocks(ctx, tr, {"typo": []})


def test_extra_snapshot_days_reach_metrics_and_compare(ctx, tmp_path):
    m = ex.run_experiment("timing_7", ctx, YEARS, tmp_path / "exp")
    assert set(m["by_day"]) == {str(d) for d in ex.TIMING_STAGES}
    ex.run_experiment("three_part_drop0", ctx, YEARS, tmp_path / "exp")
    assert "Day 7" in ex.compare(tmp_path / "exp")


def test_blend_by_hand(ctx, monkeypatch):
    rows = pd.DataFrame({"row": [0, 1], "day": [0, 0]})
    a = rows.assign(low=10.0, median=100.0, high=1000.0, mean=200.0)
    b = rows.assign(low=0.0, median=0.0, high=0.0, mean=0.0)
    monkeypatch.setitem(ex.EXPERIMENTS, "_a", ex.Experiment(lambda *_, **__: a.copy(), "a"))
    monkeypatch.setitem(ex.EXPERIMENTS, "_b", ex.Experiment(lambda *_, **__: b.copy(), "b"))
    out = ex.exp_blend(ctx, None, None, members=(("_a", 3.0, None), ("_b", 1.0, None)))
    assert out["median"].tolist() == pytest.approx([np.expm1(0.75 * np.log1p(100.0))] * 2)
    assert out["mean"].tolist() == pytest.approx([150.0, 150.0])
    c = rows.iloc[:1].assign(low=1.0, median=1.0, high=1.0, mean=1.0)
    monkeypatch.setitem(ex.EXPERIMENTS, "_c", ex.Experiment(lambda *_, **__: c.copy(), "c"))
    with pytest.raises(ValueError):
        ex.exp_blend(ctx, None, None, members=(("_a", 1.0, None), ("_c", 1.0, None)))


def test_blend_seed_changes_member_seed(ctx, monkeypatch):
    seen = []

    def fn(c, tr, te):
        seen.append(c.args.seed)
        return pd.DataFrame({"row": [0], "day": [0], "low": [1.0], "median": [2.0], "high": [3.0], "mean": [2.0]})

    monkeypatch.setitem(ex.EXPERIMENTS, "_s", ex.Experiment(fn, "s"))
    ex.exp_blend(ctx, None, None, members=(("_s", 1.0, 3), ("_s", 1.0, None)))
    assert seen == [3, ctx.args.seed]
