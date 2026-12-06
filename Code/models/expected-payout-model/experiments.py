"""Evaluation harness for expected-payout experiments (EXPERIMENTS.md, Phase 0).

Every experiment is scored the same way:
  * Folds by injury year (0.1). For each test year Y, models are trained on closed claims
    injured before Y and tested on closed claims injured in Y. Default Y = 2023, 2024, 2025.
    Older test years have had time for long claims to close.
  * Snapshot days follow train.py: a test claim is scored at day t only if it was still open
    then, and only with what was known by day t.
  * Measures are pooled over all folds (all test predictions together), with the headline
    measure also shown per fold so one lucky fold is visible.
  * Same-claims view (0.2): for the claims still open at day T, the miss at every day up to T,
    so you can see whether new information helps the same claims.

Each experiment writes data/experiments/<name>/predictions.parquet (per claim, gitignored) and
metrics.json. ``compare`` builds one table across experiments (0.3) and writes
data/experiments/summary.md.

    python models/expected-payout-model/experiments.py list
    python models/expected-payout-model/experiments.py run lookup linear_no_text linear_text
    python models/expected-payout-model/experiments.py compare

Only counts and summary measures are printed; no rows or text from the data.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import train as tp  # noqa: E402  (also puts the repo root on sys.path)
from models import baseline  # noqa: E402

log = logging.getLogger("experiments")

DEFAULT_TEST_YEARS = (2023, 2024, 2025)
DEFAULT_OUT_ROOT = tp.ROOT / "data" / "experiments"
SUMMARY_MEASURES = ("miss_median", "share_missed_over_100pct", "miss_vs_prediction_median",
                    "total_dollar_error_share", "bias_ratio", "share_inside_range",
                    "range_width_median", "rank_correlation")


# ----------------------------------------------------------------------------- context
@dataclass
class Context:
    """Data and settings shared by every experiment in a run."""
    df: pd.DataFrame
    y: np.ndarray                 # log1p target for every row of df
    cfg: dict
    stages: list[int]
    args: argparse.Namespace      # train.py defaults (training hyper-parameters)
    clean_dir: Path
    embed_fn: tp.EmbedFn | None = None
    _emb: np.ndarray | None = field(default=None, repr=False)

    @property
    def quantiles(self) -> list[float]:
        return [self.cfg["p_low"] / 100, 0.5, self.cfg["p_high"] / 100]

    @property
    def emb(self) -> np.ndarray:
        """Frozen-encoder embeddings, from train.py's cache (computed only if missing)."""
        if self._emb is None:
            a = self.args
            fn = self.embed_fn
            if fn is None:
                loaded = {}

                def fn(texts):  # loads the encoder only if some text is missing from the cache
                    if not loaded:
                        loaded["tok"], loaded["model"] = tp.load_encoder(a.model_id, a.revision)
                        loaded["device"] = tp.pick_device(a.device)
                    return tp.encode_texts(loaded["model"], loaded["tok"], texts, a.max_length,
                                           a.embed_batch_size, loaded["device"])
            slug = f"{a.model_id.replace('/', '__')}-{a.revision[:8]}-L{a.max_length}"
            self._emb = tp.cached_embeddings(self.df["text"].tolist(),
                                             self.clean_dir / "embeddings" / f"{slug}.npz", fn)
        return self._emb


def load_context(clean_dir: Path, config: Path, embed_fn: tp.EmbedFn | None = None, seed: int = 0) -> Context:
    args = tp.parse_args(["--seed", str(seed)])
    cfg = baseline.load_config(config)
    df = tp.prepare(pd.read_parquet(clean_dir / "features.parquet"),
                    pd.read_parquet(clean_dir / "diary_tasks.parquet"))
    stages = sorted({int(s) for s in args.stages.split(",")} | {0})
    return Context(df=df, y=tp.target(df, cfg), cfg=cfg, stages=stages, args=args,
                   clean_dir=clean_dir, embed_fn=embed_fn)


def folds(df: pd.DataFrame, test_years) -> list[tuple[int, np.ndarray, np.ndarray]]:
    """(test year, train rows, test rows). Train = closed claims injured before the test year."""
    ref = baseline.reference_claims(df)
    out = []
    for year in test_years:
        tr = ref.index[(ref["injury_year"] < year).to_numpy()].to_numpy()
        te = ref.index[(ref["injury_year"] == year).to_numpy()].to_numpy()
        if len(tr) == 0 or len(te) == 0:
            log.warning("fold %s skipped: %d train, %d test claims", year, len(tr), len(te))
            continue
        out.append((int(year), tr, te))
    if not out:
        raise SystemExit("no usable folds for the requested test years")
    return out


# ----------------------------------------------------------------------------- experiments
# Each experiment: fn(ctx, train_rows, test_rows, **options) -> DataFrame with columns
# row (index into ctx.df), day, low, median, high, mean; one row per test claim per eligible day.
# low/median/high are the 10th/50th/90th percentile range; mean is the expected (average) cost.

def _prediction_rows(te: np.ndarray, day: int, mask: np.ndarray, P: np.ndarray, mean: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame({"row": te[mask], "day": day, "low": P[:, 0], "median": P[:, 1], "high": P[:, 2],
                         "mean": mean})


def _val_split(tr: np.ndarray, frac: float, seed: int) -> tuple[np.ndarray, np.ndarray]:
    """(train, validation) rows; validation is a random share used for early stopping only."""
    val = np.random.default_rng(seed).choice(tr, size=max(1, int(round(len(tr) * frac))), replace=False)
    return np.setdiff1d(tr, val), val


# ---- lookup tables (R1, 1.5)
def _lookup_group_means(train_df: pd.DataFrame, tables: pd.DataFrame, cfg: dict) -> pd.Series:
    """Average (inflation-adjusted) cost of each lookup group, aligned with ``tables``."""
    ref = baseline.reference_claims(train_df)
    cost = ref["Total Incurred"] * baseline.inflation_factor(ref["injury_year"], cfg["inflation"], cfg["as_of_year"])
    keys = baseline._keys(ref)
    out = pd.Series(np.nan, index=tables.index)
    for lvl, cols in enumerate(baseline.LEVELS):
        means = cost.groupby(baseline._key_string(keys, cols)).mean()
        rows = tables["level"] == lvl
        out[rows] = tables.loc[rows, "group_key"].map(means).to_numpy()
    return out


def _lookup_predict(ctx: Context, train_df: pd.DataFrame, test_df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    tables = baseline.build_tables(train_df, ctx.cfg)
    s = baseline.score(test_df, tables, ctx.cfg)
    means = _lookup_group_means(train_df, tables, ctx.cfg)
    gi = baseline.assign_groups(test_df.reset_index(drop=True), tables)
    return (s[["cost_low", "cost_median", "cost_high"]].to_numpy(dtype=float),
            means.loc[gi.to_numpy()].to_numpy(dtype=float))


def exp_lookup(ctx: Context, tr: np.ndarray, te: np.ndarray, loss_type_from: int = 0) -> pd.DataFrame:
    """Lookup tables from models/baseline.py; the same estimate at every snapshot day.

    ``loss_type_from``: snapshot day from which Loss Type may be used. Before it, both the
    tables and the test claims treat Loss Type as unknown (so groups fall back to cause/nature).
    """
    train_df = ctx.df.loc[tr]
    test = ctx.df.loc[te].reset_index(drop=True)
    P, mean = _lookup_predict(ctx, train_df, test)
    if loss_type_from > 0:
        P0, mean0 = _lookup_predict(ctx, train_df.assign(**{"Loss Type": pd.NA}),
                                    test.assign(**{"Loss Type": pd.NA}))
    parts = []
    for day in ctx.stages:
        m = tp.eligible(test, day)
        Pd, md = (P0, mean0) if day < loss_type_from else (P, mean)
        parts.append(_prediction_rows(te, day, m, Pd[m], md[m]))
    return pd.concat(parts, ignore_index=True)


# ---- neural heads from train.py (R2, 1.4)
def exp_nn(ctx: Context, tr: np.ndarray, te: np.ndarray, text: bool = True, **overrides) -> pd.DataFrame:
    """train.py's trainable head: the quantile range, plus a second head of the same shape
    trained for the average cost. ``hidden`` > 0 gives a 2-layer network instead of one layer.
    ``overrides`` replace any other train.py hyper-parameter, e.g. drop_prob=0.
    """
    a = argparse.Namespace(**{**vars(ctx.args), **overrides})
    device = tp.pick_device(a.device)
    df = ctx.df if text else ctx.df.assign(text="")
    emb = ctx.emb if text else np.zeros((len(df), 768), dtype=np.float32)
    trn, val = _val_split(tr, a.val_frac, a.seed)
    spec = tp.fit_spec(df.loc[trn], emb[trn], ctx.stages, a.min_category_count)

    def split(idx):
        X, E = tp.stack_stages(df.loc[idx].reset_index(drop=True), emb[idx], spec, ctx.stages)
        return X, E, ctx.y[idx]

    data = (*split(trn), *split(val))
    head, _ = tp.train_head(*data, spec, ctx.quantiles, a, device)
    mean_head, info = tp.train_head(*data, spec, ctx.quantiles, a, device, objective="mean")
    Xte, Ete, _ = split(te)
    parts = []
    for k, day in enumerate(ctx.stages):
        X = Xte[k][Ete[k]]
        parts.append(_prediction_rows(te, day, Ete[k], tp.predict(head, X, device),
                                      tp.predict_mean(mean_head, X, info["scale"], device)))
    return pd.concat(parts, ignore_index=True)


# ---- gradient-boosted trees (1.1, 1.2, 1.3)
# Trees take raw values: categories as text, numbers unscaled, and NaN for anything unknown
# at the snapshot day (or randomly hidden in training). The description is not used: the
# Phase 0 results showed it adds noise.
TREE_CATEGORICAL = [b.name for b in tp.BLOCKS if b.kind == "categorical"]


def cat_cols(X: pd.DataFrame) -> list[str]:
    """Categorical inputs: text or category columns (base blocks and any Phase 4 extras)."""
    return [c for c in X.columns if isinstance(X[c].dtype, (pd.StringDtype, pd.CategoricalDtype))]
LGBM_PARAMS = {"learning_rate": 0.03, "num_leaves": 31, "min_data_in_leaf": 40, "feature_fraction": 0.8,
               "bagging_fraction": 0.8, "bagging_freq": 1, "lambda_l2": 1.0, "cat_smooth": 10,
               "verbose": -1}
TREE_ROUNDS, TREE_EARLY_STOP = 3000, 100
TWEEDIE_POWER = 1.5


TREE_BLOCKS: tuple = tuple(b for b in tp.BLOCKS if b.kind != "embedding")  # description not used


def tree_frame(df: pd.DataFrame, day: int, blocks=None) -> pd.DataFrame:
    """One row per claim, as known ``day`` days after injury. ``blocks`` defaults to TREE_BLOCKS."""
    out = {}
    for b in TREE_BLOCKS if blocks is None else blocks:
        known = day >= b.available_from
        if b.kind == "categorical":
            out[b.name] = df[b.source].astype("string") if known else pd.Series(pd.NA, index=df.index, dtype="string")
        elif b.kind == "numeric":
            out[b.name] = pd.to_numeric(df[b.source], errors="coerce").astype(float) if known else np.nan
        elif b.kind == "season":
            out["injury_month"] = df[b.source].dt.month.astype(float) if known else np.nan
        elif b.kind == "legal":
            out["legal"] = (df[b.source] <= day).astype(float) if known else np.nan
    out["snapshot_day"] = float(day)
    return pd.DataFrame(out, index=df.index)


def tree_rows(ctx: Context, rows: np.ndarray, days, drop_prob: float, rng, weighting: str = "claim",
              blocks=None) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, np.ndarray]:
    """Every (claim, snapshot day) pair where the claim was still open, as tree inputs.

    Returns (inputs, log1p target, weight, claim row in ctx.df). With ``weighting="claim"`` the
    weight is 1 / (number of days the claim appears at), so every claim counts once in total, the
    same as train.py showing each claim at one random eligible day; ``"pair"`` weights every
    (claim, day) pair equally. ``drop_prob`` hides each input (except the snapshot day) at
    random, as train.py does.
    """
    sub = ctx.df.loc[rows].reset_index(drop=True)
    elig = np.stack([tp.eligible(sub, d) for d in days])
    k = np.maximum(elig.sum(axis=0), 1)
    frames, ys, ws, rs = [], [], [], []
    for s, day in enumerate(days):
        m = elig[s]
        f = tree_frame(sub.loc[m], day, blocks)
        if drop_prob > 0:
            cats = cat_cols(f)
            for col in f.columns.drop("snapshot_day"):
                hide = rng.random(len(f)) < drop_prob
                f.loc[hide, col] = pd.NA if col in cats else np.nan
        frames.append(f)
        ys.append(ctx.y[rows][m])
        ws.append(1.0 / k[m] if weighting == "claim" else np.ones(int(m.sum())))
        rs.append(rows[m])
    return pd.concat(frames, ignore_index=True), np.concatenate(ys), np.concatenate(ws), np.concatenate(rs)


def _lgbm_cats(f: pd.DataFrame, cats: dict[str, list[str]]) -> pd.DataFrame:
    f = f.copy()
    for c in cats:
        f[c] = pd.Categorical(f[c].astype(object).where(f[c].notna(), None), categories=cats[c])
    return f


class _LGBM:
    """Three quantile models on log1p(cost) and one Tweedie model on dollars for the average."""

    def __init__(self, ctx: Context, seed: int):
        self.ctx, self.seed = ctx, seed

    def fit(self, Xtr, ytr, wtr, Xva, yva, wva, **_):
        import lightgbm as lgb

        self.cats = {c: sorted(Xtr[c].dropna().unique().tolist()) for c in cat_cols(Xtr)}
        Xtr, Xva = _lgbm_cats(Xtr, self.cats), _lgbm_cats(Xva, self.cats)
        self.models, self.rounds = [], []
        targets = [("quantile", q, ytr, yva) for q in self.ctx.quantiles]
        targets.append(("tweedie", None, np.expm1(ytr), np.expm1(yva)))
        for objective, alpha, yt, yv in targets:
            params = {**LGBM_PARAMS, "objective": objective, "seed": self.seed}
            if alpha is not None:
                params["alpha"] = alpha
            else:
                params["tweedie_variance_power"] = TWEEDIE_POWER
            m = lgb.train(params, lgb.Dataset(Xtr, yt, weight=wtr, categorical_feature=list(self.cats)),
                          num_boost_round=TREE_ROUNDS,
                          valid_sets=[lgb.Dataset(Xva, yv, weight=wva, categorical_feature=list(self.cats))],
                          callbacks=[lgb.early_stopping(TREE_EARLY_STOP, verbose=False)])
            self.models.append(m)
            self.rounds.append(m.best_iteration)
        return self

    def predict(self, X) -> tuple[np.ndarray, np.ndarray]:
        X = _lgbm_cats(X, self.cats)
        Q = np.column_stack([m.predict(X, num_iteration=m.best_iteration) for m in self.models[:3]])
        mean = self.models[3].predict(X, num_iteration=self.models[3].best_iteration)
        return np.expm1(np.sort(Q, axis=1)).clip(min=0), mean


class _CatBoost:
    """One MultiQuantile model on log1p(cost) and one Tweedie model on dollars for the average.
    Categories are handled natively by CatBoost (ordered target statistics)."""
    UNKNOWN = "__unknown__"

    def __init__(self, ctx: Context, seed: int):
        self.ctx, self.seed = ctx, seed

    def _prep(self, X):
        X = X.copy()
        for c in self.catcols:
            X[c] = X[c].astype(object).where(X[c].notna(), self.UNKNOWN).astype(str)
        return X

    def fit(self, Xtr, ytr, wtr, Xva, yva, wva, **_):
        from catboost import CatBoostRegressor, Pool

        self.catcols = cat_cols(Xtr)
        Xtr, Xva = self._prep(Xtr), self._prep(Xva)
        alphas = ",".join(f"{q:g}" for q in self.ctx.quantiles)
        common = {"iterations": TREE_ROUNDS, "learning_rate": 0.05, "depth": 6, "random_seed": self.seed,
                  "early_stopping_rounds": TREE_EARLY_STOP, "verbose": False, "allow_writing_files": False}
        self.q = CatBoostRegressor(loss_function=f"MultiQuantile:alpha={alphas}", **common)
        self.q.fit(Pool(Xtr, ytr, weight=wtr, cat_features=self.catcols),
                   eval_set=Pool(Xva, yva, weight=wva, cat_features=self.catcols), use_best_model=True)
        self.m = CatBoostRegressor(loss_function=f"Tweedie:variance_power={TWEEDIE_POWER}", **common)
        self.m.fit(Pool(Xtr, np.expm1(ytr), weight=wtr, cat_features=self.catcols),
                   eval_set=Pool(Xva, np.expm1(yva), weight=wva, cat_features=self.catcols), use_best_model=True)
        self.rounds = [self.q.get_best_iteration(), self.m.get_best_iteration()]
        return self

    def predict(self, X) -> tuple[np.ndarray, np.ndarray]:
        X = self._prep(X)
        Q = np.asarray(self.q.predict(X)).reshape(len(X), -1)
        mean = np.asarray(self.m.predict(X, prediction_type="Exponent"))
        return np.expm1(np.sort(Q, axis=1)).clip(min=0), mean


# ---- Phase 2: distribution models built from parts (2.1, 2.2, 2.3)
# A claim's cost distribution is a mixture of parts (e.g. time-loss vs medical-only). A classifier
# gives each part's probability; each part has its own log-scale (L2) cost model plus the spread of
# its errors on validation claims. The mixture gives the 10/50/90 range and the average.
LOG_GRID = np.linspace(-0.5, 15.0, 1241)  # log1p(dollars) from $0 to about $3.3M


def mixture_quantiles(p: np.ndarray, mu: np.ndarray, residuals: list[np.ndarray], qs) -> np.ndarray:
    """Quantiles in dollars of sum_c p_c * (mu_c + residual_c), on log1p scale.

    p, mu: (n, K). residuals[c]: sorted errors of part c. Returns (n, len(qs)).
    """
    n, K = p.shape
    F = np.zeros((n, len(LOG_GRID)))
    for c in range(K):
        R = residuals[c]
        t = LOG_GRID[None, :] - mu[:, [c]]
        F += p[:, [c]] * (np.searchsorted(R, t.ravel(), side="right").reshape(t.shape) / len(R))
    out = np.empty((n, len(qs)))
    for j, q in enumerate(qs):
        hit = F >= q - 1e-9
        out[:, j] = LOG_GRID[np.where(hit.any(axis=1), hit.argmax(axis=1), len(LOG_GRID) - 1)]
    return np.expm1(out).clip(min=0)


def mixture_mean(p: np.ndarray, mu: np.ndarray, residuals: list[np.ndarray]) -> np.ndarray:
    """Average cost in dollars: each part's mean of expm1(mu + residual), weighted by p."""
    total = np.zeros(len(p))
    for c in range(p.shape[1]):
        vals = np.expm1(np.clip(mu[:, [c]] + residuals[c][None, :], None, 20))
        total += p[:, c] * vals.mean(axis=1)
    return total


def component_labels(ctx: Context, rows: np.ndarray, kind: str, y: np.ndarray) -> tuple[np.ndarray, int, int | None]:
    """(part of each row, number of parts, index of the $0 point-mass part or None).

    * single: one part (a plain log-scale model).
    * time_loss: 0 = medical only, 1 = time loss (any indemnity paid).
    * zero_time_loss: 0 = closed at $0, 1 = medical only, 2 = time loss.
    """
    tl = (ctx.df["time_loss"].to_numpy()[rows] == 1).astype(int)
    if kind == "single":
        return np.zeros(len(rows), dtype=int), 1, None
    if kind == "time_loss":
        return tl, 2, None
    if kind == "zero_time_loss":
        return np.where(np.expm1(y) < 1, 0, 1 + tl), 3, 0
    raise ValueError(f"unknown components {kind}")


def _lgb_train(params, X, y, w, Xv, yv, wv, min_valid: int = 20):
    import lightgbm as lgb

    cats = cat_cols(X)
    ds = lgb.Dataset(X, y, weight=w, categorical_feature=cats)
    if Xv is not None and len(Xv) >= min_valid:
        return lgb.train(params, ds, TREE_ROUNDS,
                         valid_sets=[lgb.Dataset(Xv, yv, weight=wv, categorical_feature=cats)],
                         callbacks=[lgb.early_stopping(TREE_EARLY_STOP, verbose=False)])
    return lgb.train(params, ds, 200)  # too few validation rows to early-stop on


def _lgb_predict(m, X):
    return m.predict(X, num_iteration=m.best_iteration if m.best_iteration > 0 else None)


class _LGBMMixture:
    MIN_ROWS = 30  # parts with fewer training rows use a constant; error spreads need this many

    def __init__(self, ctx: Context, seed: int, components: str = "time_loss"):
        self.ctx, self.seed, self.kind = ctx, seed, components

    def _mu(self, c, X) -> np.ndarray:
        r = self.reg[c]
        if r is None:
            return np.zeros(len(X))
        if isinstance(r, float):
            return np.full(len(X), r)
        return _lgb_predict(r, X)

    def fit(self, Xtr, ytr, wtr, Xva, yva, wva, rtr=None, rva=None):
        self.cats = {c: sorted(Xtr[c].dropna().unique().tolist()) for c in cat_cols(Xtr)}
        Xtr, Xva = _lgbm_cats(Xtr, self.cats), _lgbm_cats(Xva, self.cats)
        ltr, self.K, point = component_labels(self.ctx, rtr, self.kind, ytr)
        lva, _, _ = component_labels(self.ctx, rva, self.kind, yva)
        self.clf = None
        if self.K > 1:
            self.clf = _lgb_train({**LGBM_PARAMS, "objective": "multiclass", "num_class": self.K, "seed": self.seed},
                                  Xtr, ltr, wtr, Xva, lva, wva)
        self.reg, self.res = [], []
        for c in range(self.K):
            mt, mv = ltr == c, lva == c
            if c == point:  # closed at $0: a point mass
                self.reg.append(None)
                self.res.append(np.array([0.0]))
                continue
            if mt.sum() < self.MIN_ROWS:
                self.reg.append(float(np.average(ytr[mt], weights=wtr[mt])) if mt.any() else float(np.mean(ytr)))
            else:
                self.reg.append(_lgb_train({**LGBM_PARAMS, "objective": "regression", "seed": self.seed},
                                           Xtr[mt], ytr[mt], wtr[mt], Xva[mv], yva[mv], wva[mv]))
            # error spread from validation claims (honest); training claims only if too few
            if mv.sum() >= self.MIN_ROWS:
                res = yva[mv] - self._mu(c, Xva[mv])
            elif mt.any():
                res = ytr[mt] - self._mu(c, Xtr[mt])
            else:
                res = np.array([0.0])
            self.res.append(np.sort(res))
        return self

    def part_probabilities(self, X) -> np.ndarray:
        """(n, K) probability of each part (e.g. $0 / medical only / time loss)."""
        X = _lgbm_cats(X, self.cats)
        return np.ones((len(X), 1)) if self.clf is None else _lgb_predict(self.clf, X).reshape(len(X), self.K)

    def predict(self, X) -> tuple[np.ndarray, np.ndarray]:
        p = self.part_probabilities(X)
        X = _lgbm_cats(X, self.cats)
        mu = np.column_stack([self._mu(c, X) for c in range(self.K)])
        return mixture_quantiles(p, mu, self.res, self.ctx.quantiles), mixture_mean(p, mu, self.res)


class _LGBMTweedieRatio:
    """2.3: one Tweedie model on dollars for the average; the range is the average times the
    10th/50th/90th percentile of actual / average on validation claims."""

    def __init__(self, ctx: Context, seed: int):
        self.ctx, self.seed = ctx, seed

    def fit(self, Xtr, ytr, wtr, Xva, yva, wva, **_):
        self.cats = {c: sorted(Xtr[c].dropna().unique().tolist()) for c in cat_cols(Xtr)}
        Xtr, Xva = _lgbm_cats(Xtr, self.cats), _lgbm_cats(Xva, self.cats)
        params = {**LGBM_PARAMS, "objective": "tweedie", "tweedie_variance_power": TWEEDIE_POWER, "seed": self.seed}
        self.m = _lgb_train(params, Xtr, np.expm1(ytr), wtr, Xva, np.expm1(yva), wva)
        pred = np.maximum(_lgb_predict(self.m, Xva), 1e-9)
        self.ratio_q = np.quantile(np.expm1(yva) / pred, self.ctx.quantiles)
        return self

    def predict(self, X) -> tuple[np.ndarray, np.ndarray]:
        mean = _lgb_predict(self.m, _lgbm_cats(X, self.cats))
        return np.sort(mean[:, None] * self.ratio_q[None, :], axis=1).clip(min=0), mean


TREE_MODELS = {"lgbm": _LGBM, "catboost": _CatBoost, "mixture": _LGBMMixture, "tweedie_ratio": _LGBMTweedieRatio}


def _trend_factor(ctx: Context, rows: np.ndarray, rate: float) -> np.ndarray:
    """(1 + rate) ^ (as-of year - injury year): converts a claim's cost to as-of-year dollars."""
    years = ctx.df["injury_year"].to_numpy(dtype=float)[rows]
    return (1.0 + rate) ** np.clip(ctx.cfg["as_of_year"] - years, 0, None)


# ---- Phase 3: conformal calibration of the range (3.1, 3.2)
# Calibration claims are held out of training entirely (not used for early stopping or for the
# mixture's error spreads). On them, the low end is moved down (or up) on the log scale until at
# most 10% of claims fall below it, and the high end likewise, with the usual (n + 1) correction.
# The median and the average are left alone.
TIME_LOSS_FROM = next(b.available_from for b in tp.BLOCKS if b.name == "time_loss")
MIN_CALIB_GROUP = 50  # smaller groups use the whole day's adjustment


def calib_split(ctx: Context, tr: np.ndarray, source: str, frac: float, seed: int) -> tuple[np.ndarray, np.ndarray]:
    """(remaining training rows, calibration rows). ``random``: a random share of all training
    claims. ``latest``: the same number, drawn from the newest training injury year only."""
    n = max(1, int(round(len(tr) * frac)))
    pool = tr
    if source == "latest":
        years = ctx.df["injury_year"].to_numpy()[tr]
        pool = tr[years == years.max()]
    elif source != "random":
        raise ValueError(f"unknown calibration source {source}")
    cal = np.random.default_rng(seed + 1).choice(pool, size=min(n, len(pool)), replace=False)
    return np.setdiff1d(tr, cal), cal


def conformal_shifts(P_cal: np.ndarray, y_cal: np.ndarray, alpha_lo: float, alpha_hi: float) -> tuple[float, float]:
    """(down-shift of low, up-shift of high) on log1p scale. Negative values narrow the range."""
    n = len(y_cal)
    if n == 0:
        return 0.0, 0.0

    def q(scores, alpha):
        k = min(int(np.ceil((n + 1) * (1 - alpha))), n)
        return float(np.sort(scores)[k - 1])

    return q(np.log1p(P_cal[:, 0]) - y_cal, alpha_lo), q(y_cal - np.log1p(P_cal[:, 2]), alpha_hi)


def apply_shifts(P: np.ndarray, down: float, up: float) -> np.ndarray:
    out = P.copy()
    out[:, 0] = np.minimum(np.expm1(np.log1p(P[:, 0]) - down).clip(min=0), P[:, 1])
    out[:, 2] = np.maximum(np.expm1(np.log1p(P[:, 2]) + up), P[:, 1])
    return out


def calib_groups(frame: pd.DataFrame, day: int, P: np.ndarray, mode: str, cuts: np.ndarray | None) -> np.ndarray:
    """Group of each claim for calibration, using only what is known at ``day``.

    ``day``: one group. ``group``: from the day time-loss is known, medical-only / time-loss /
    unknown; before that, thirds of the predicted median (cut points from calibration claims).
    """
    if mode == "day":
        return np.zeros(len(P), dtype=int)
    if mode != "group":
        raise ValueError(f"unknown calibration mode {mode}")
    if day >= TIME_LOSS_FROM:
        tl = frame["time_loss"].to_numpy(dtype=float)
        return np.where(np.isnan(tl), 2, tl).astype(int)
    return np.searchsorted(cuts, np.log1p(P[:, 1]), side="right")


def conformalize(P_cal, y_cal, g_cal, P, g, quantiles, min_group: int = MIN_CALIB_GROUP) -> np.ndarray:
    a_lo, a_hi = quantiles[0], 1 - quantiles[2]
    whole = conformal_shifts(P_cal, y_cal, a_lo, a_hi)
    out = P.copy()
    for k in np.unique(g):
        mk = g_cal == k
        s = conformal_shifts(P_cal[mk], y_cal[mk], a_lo, a_hi) if mk.sum() >= min_group else whole
        out[g == k] = apply_shifts(P[g == k], *s)
    return out


# ---- Phase 4: features (4.1-4.9)
# Each extra feature set is fn(ctx, fit_rows) -> (columns for every row of ctx.df, blocks). Anything
# fitted (topics, compressed embeddings) is fitted on the fold's training claims only. Cost
# histories use only claims closed before the claim's injury date, so they were known at intake.
KEYWORDS = {
    "kw_surgery": r"surg|operat",
    "kw_fracture": r"fractur|\bbroke",
    "kw_back_spine": r"\bback\b|spine|spinal|lumbar|\bdisc|vertebra",
    "kw_neck": r"\bneck\b|cervical",
    "kw_head": r"\bhead\b|concuss|skull|\bbrain",
    "kw_laceration": r"lacerat|\bcuts?\b|stitch|sutur",
    "kw_amputation": r"amputat",
    "kw_knee": r"\bknees?\b",
    "kw_shoulder": r"shoulder|rotator",
    "kw_hand_finger": r"\bhands?\b|finger|thumb|wrist",
    "kw_eye": r"\beyes?\b",
    "kw_strain_sprain": r"strain|sprain",
    "kw_fall": r"\bfell\b|\bfall|slip|trip",
    "kw_lifting": r"\blift|carry|carrie|push",
    "kw_vehicle": r"vehicle|\bcar\b|truck|\bmva\b|collision",
    "kw_burn": r"\bburn",
    "kw_exposure": r"expos|inhal|chemical",
}
BODY_KEYWORDS = ("kw_back_spine", "kw_neck", "kw_head", "kw_knee", "kw_shoulder", "kw_hand_finger", "kw_eye")
TOKEN = re.compile(r"[a-z]{3,}")
STOPWORDS = frozenset(
    "the and was his her their with from that this were when while into onto then they them she him "
    "employee employees claimant worker had has have for not but out off over under who what which".split())


def _numeric_blocks(cols, day: int = 0) -> list:
    return [tp.Block(c, "numeric", c, day) for c in cols]


def feat_keywords(ctx: Context, fit_rows: np.ndarray):
    """4.2: yes/no flags for injury words in the description (and loss agent)."""
    text = ctx.df["text"].fillna("").str.lower()
    out = pd.DataFrame({k: text.str.contains(rx, regex=True).astype(float) for k, rx in KEYWORDS.items()},
                       index=ctx.df.index)
    out["kw_body_parts"] = out[list(BODY_KEYWORDS)].sum(axis=1)  # 2+ means multiple body parts
    out["text_words"] = text.str.split().str.len().astype(float)
    out[(text == "").to_numpy()] = np.nan
    return out, _numeric_blocks(out.columns)


def _top_directions(X: np.ndarray, k: int) -> np.ndarray:
    """The k leading right-singular vectors of X (as columns), via the small Gram matrix."""
    vals, vecs = np.linalg.eigh(X.T @ X)
    return vecs[:, np.argsort(vals)[::-1][:k]]


@dataclass
class TopicTransform:
    """Fitted TF-IDF + latent semantic analysis: turns any description into ``k`` topic numbers."""
    vocab: list[str]
    idf: np.ndarray
    directions: np.ndarray

    def counts(self, texts) -> np.ndarray:
        col = {w: j for j, w in enumerate(self.vocab)}
        X = np.zeros((len(texts), len(self.vocab)), dtype=np.float64)
        for i, t in enumerate(texts):
            for w in TOKEN.findall((t or "").lower()):
                j = col.get(w)
                if j is not None and w not in STOPWORDS:
                    X[i, j] += 1
        return X

    def normalized(self, texts) -> tuple[np.ndarray, np.ndarray]:
        X = np.log1p(self.counts(texts)) * self.idf
        norm = np.linalg.norm(X, axis=1, keepdims=True)
        return np.divide(X, norm, out=np.zeros_like(X), where=norm > 0), norm[:, 0] == 0

    def transform(self, texts) -> np.ndarray:
        """(n, k) topic numbers; rows with no known words are NaN."""
        X, empty = self.normalized(texts)
        Z = X @ self.directions
        Z[empty] = np.nan
        return Z


def fit_topics(texts, fit_rows: np.ndarray, k: int = 20, min_df: int = 5, max_vocab: int = 3000) -> TopicTransform:
    texts = [t or "" for t in texts]
    dfreq: dict[str, int] = {}
    for i in fit_rows:
        for w in set(w for w in TOKEN.findall(texts[i].lower()) if w not in STOPWORDS):
            dfreq[w] = dfreq.get(w, 0) + 1
    vocab = sorted((w for w, c in dfreq.items() if c >= min_df), key=lambda w: (-dfreq[w], w))[:max_vocab]
    idf = np.log(len(fit_rows) / np.array([dfreq[w] for w in vocab], dtype=np.float64))
    t = TopicTransform(vocab, idf, np.zeros((len(vocab), 0)))
    X, _ = t.normalized([texts[i] for i in fit_rows])
    t.directions = _top_directions(X, min(k, len(vocab)))
    return t


def feat_topics(ctx: Context, fit_rows: np.ndarray, k: int = 20, min_df: int = 5, max_vocab: int = 3000):
    """4.3: TF-IDF word counts reduced to ``k`` numbers (latent semantic analysis)."""
    texts = ctx.df["text"].fillna("").tolist()
    Z = fit_topics(texts, fit_rows, k, min_df, max_vocab).transform(texts)
    names = [f"topic_{j:02d}" for j in range(Z.shape[1])]
    return pd.DataFrame(Z, columns=names, index=ctx.df.index), _numeric_blocks(names)


@dataclass
class PCATransform:
    """Fitted PCA: squeezes an embedding to ``k`` numbers."""
    mean: np.ndarray
    directions: np.ndarray

    def transform(self, E: np.ndarray) -> np.ndarray:
        return (np.asarray(E, dtype=np.float64) - self.mean) @ self.directions


def fit_pca(E: np.ndarray, fit_rows: np.ndarray, k: int = 16) -> PCATransform:
    E = np.asarray(E, dtype=np.float64)
    mu = E[fit_rows].mean(axis=0)
    return PCATransform(mu, _top_directions(E[fit_rows] - mu, min(k, E.shape[1])))


def feat_bert16(ctx: Context, fit_rows: np.ndarray, k: int = 16):
    """4.4: the frozen Industry-BERT description embedding squeezed to ``k`` numbers (PCA)."""
    Z = fit_pca(ctx.emb, fit_rows, k).transform(ctx.emb)
    names = [f"bert_{j:02d}" for j in range(Z.shape[1])]
    out = pd.DataFrame(Z, columns=names, index=ctx.df.index)
    out[(ctx.df["text"].fillna("") == "").to_numpy()] = np.nan
    return out, _numeric_blocks(names)


def _closed_events(ctx: Context):
    """(mask of closed claims with a known cost, close day number, injury day number of every
    claim). Day numbers count days since 1970."""
    df = ctx.df
    doi = (df["Date Of Injury"] - pd.Timestamp(0)).dt.days.to_numpy(dtype=float)
    close = doi + df["days_to_close"].to_numpy(dtype=float)
    ok = df["is_closed"].to_numpy(dtype=bool) & df["has_financials"].to_numpy(dtype=bool) & ~np.isnan(close)
    return ok, close, doi


def history_stats(keys: np.ndarray, when: np.ndarray, ev_keys: np.ndarray, ev_time: np.ndarray,
                  values: dict[str, np.ndarray]) -> dict:
    """For each claim, over events with the same key and ev_time strictly before ``when``: the count,
    and the sum and max of each value. Returns {"n": ..., "<name>_sum": ..., "<name>_max": ...}."""
    n = len(keys)
    out = {"n": np.zeros(n)}
    for v in values:
        out[f"{v}_sum"], out[f"{v}_max"] = np.zeros(n), np.full(n, np.nan)
    ev = pd.DataFrame({"k": ev_keys, "t": ev_time, **values}).sort_values("t", kind="stable")
    claims = pd.Series(np.arange(n)).groupby(np.asarray(keys)).indices
    for key, g in ev.groupby("k", sort=False):
        idx = claims.get(key)
        if idx is None:
            continue
        pos = np.searchsorted(g["t"].to_numpy(), when[idx], side="left")
        out["n"][idx] = pos
        for v in values:
            arr = g[v].to_numpy(dtype=float)
            cs, cm = np.r_[0.0, np.cumsum(arr)], np.r_[np.nan, np.maximum.accumulate(arr)]
            out[f"{v}_sum"][idx], out[f"{v}_max"][idx] = cs[pos], cm[pos]
    return out


GROUP_HISTORY = {"insured": "Insured Name", "loss_cause": "Loss Cause", "loss_nature": "Loss Nature",
                 "tier2": "Tier 2"}
HISTORY_SMOOTHING = 20  # earlier claims a group needs before its own average outweighs the overall one


def feat_group_history(ctx: Context, fit_rows: np.ndarray):
    """4.6: smoothed average log cost (and count) of earlier claims in the same group, closed
    before this claim's injury date."""
    ok, close, doi = _closed_events(ctx)
    y = ctx.y[ok]
    glob = history_stats(np.zeros(len(doi), dtype=int), doi, np.zeros(int(ok.sum()), dtype=int), close[ok], {"y": y})
    gmean = np.divide(glob["y_sum"], glob["n"], out=np.full(len(doi), np.nan), where=glob["n"] > 0)
    cols = {}
    for name, src in GROUP_HISTORY.items():
        keys = ctx.df[src].astype("string").fillna("__na__").to_numpy(dtype=object)
        h = history_stats(keys, doi, keys[ok], close[ok], {"y": y})
        cols[f"hist_{name}_cost"] = (h["y_sum"] + HISTORY_SMOOTHING * gmean) / (h["n"] + HISTORY_SMOOTHING)
        cols[f"hist_{name}_n"] = h["n"]
    out = pd.DataFrame(cols, index=ctx.df.index)
    return out, _numeric_blocks(out.columns)


def feat_claimant_history(ctx: Context, fit_rows: np.ndarray):
    """4.8: the worker's earlier claims closed before this injury: count, average and largest
    log cost, and share with time loss."""
    ok, close, doi = _closed_events(ctx)
    keys = ctx.df["Claimant"].astype("string").fillna("__na__").to_numpy(dtype=object)
    tl = np.nan_to_num(ctx.df["time_loss"].to_numpy(dtype=float)[ok])
    h = history_stats(keys, doi, keys[ok], close[ok], {"y": ctx.y[ok], "tl": tl})
    n = h["n"]
    safe = np.where(n > 0, n, 1)
    out = pd.DataFrame({"prior_closed_n": n,
                        "prior_cost_mean": np.where(n > 0, h["y_sum"] / safe, np.nan),
                        "prior_cost_max": np.where(n > 0, h["y_max"], np.nan),
                        "prior_time_loss_share": np.where(n > 0, h["tl_sum"] / safe, np.nan)},
                       index=ctx.df.index)
    return out, _numeric_blocks(out.columns)


def feat_more_columns(ctx: Context, fit_rows: np.ndarray):
    """4.7: unused intake columns: Tier 3, Tier 4, department, loss agent, injury weekday and
    weekend, and the lag from the first report to claim entry."""
    df = ctx.df
    wd = df["Date Of Injury"].dt.dayofweek.astype(float)
    out = pd.DataFrame({"tier3": df["Tier 3"].astype("string"), "tier4": df["Tier 4"].astype("string"),
                        "department": df["Department Name"].astype("string"),
                        "loss_agent": df["Loss Agent"].astype("string"),
                        "injury_weekday": wd, "injury_weekend": (wd >= 5).astype(float),
                        "froi_to_entry": tp._days(df["Entry Date"], df["FROI Received Date"])},
                       index=df.index)
    blocks = [tp.Block(c, "categorical", c, 0) for c in ("tier3", "tier4", "department", "loss_agent")]
    return out, blocks + _numeric_blocks(["injury_weekday", "injury_weekend", "froi_to_entry"])


FEATURE_SETS = {"keywords": feat_keywords, "topics": feat_topics, "bert16": feat_bert16,
                "group_history": feat_group_history, "claimant_history": feat_claimant_history,
                "more_columns": feat_more_columns}


def feature_blocks(ctx: Context, fit_rows: np.ndarray, features: dict | None):
    """(context with any extra columns added, input blocks for the trees).

    features: {"drop": [block names], "extra": [FEATURE_SETS names],
               "available_from": {block name: day}}.
    """
    features = features or {}
    unknown = set(features) - {"drop", "extra", "available_from"}
    if unknown:
        raise ValueError(f"unknown feature options {unknown}")
    names = {b.name for b in TREE_BLOCKS}
    drop, avail = set(features.get("drop", ())), features.get("available_from", {})
    if (drop | set(avail)) - names:
        raise ValueError(f"unknown blocks {(drop | set(avail)) - names}")
    blocks = [dataclasses.replace(b, available_from=avail.get(b.name, b.available_from))
              for b in TREE_BLOCKS if b.name not in drop]
    extras = [FEATURE_SETS[n](ctx, fit_rows) for n in features.get("extra", ())]
    if extras:
        ctx = dataclasses.replace(ctx, df=pd.concat([ctx.df] + [e[0] for e in extras], axis=1))
        blocks += [b for e in extras for b in e[1]]
    return ctx, blocks


def exp_trees(ctx: Context, tr: np.ndarray, te: np.ndarray, model: str = "lgbm", per_day: bool = False,
              drop_prob: float | None = None, weighting: str = "claim", recent_half_life: float | None = None,
              inflation: float = 0.0, model_options: dict | None = None, calibrate: str | None = None,
              calib_source: str | None = None, calib_frac: float = 0.2, features: dict | None = None
              ) -> pd.DataFrame:
    """Gradient-boosted trees on the same inputs and day-by-day reveal as train.py.

    * per_day: one model per snapshot day (trained only on claims open at that day) instead of a
      single model with the snapshot day as an input.
    * weighting: "claim" (each claim counts once in total) or "pair" (each claim-day counts once).
    * recent_half_life: extra weight on recent injury years; a claim this many years older than
      the newest training year counts half (2.4).
    * inflation: trial annual trend. Training costs are moved to as-of-year dollars; predictions
      are moved back to each test claim's own injury year, so scoring stays in actual dollars (2.6).
    * calibrate: None, "day" (3.1) or "group" (3.2) conformal calibration of the range, on
      ``calib_frac`` of the training claims held out by ``calib_source`` ("random" or "latest").
      With calib_source set and calibrate None, the claims are held out but not used (a control).
    * features: Phase 4 input changes, see ``feature_blocks`` (drop blocks, add feature sets,
      change when a block becomes known).
    """
    a = ctx.args
    drop = a.drop_prob if drop_prob is None else drop_prob
    rng = np.random.default_rng(a.seed)
    newest = float(ctx.df.loc[tr, "injury_year"].max())
    if calibrate and not calib_source:
        calib_source = "random"
    cal = np.array([], dtype=int)
    if calib_source:
        tr, cal = calib_split(ctx, tr, calib_source, calib_frac, a.seed)
    trn, val = _val_split(tr, a.val_frac, a.seed)
    ctx, blocks = feature_blocks(ctx, tr, features)
    test = ctx.df.loc[te].reset_index(drop=True)
    calib = ctx.df.loc[cal].reset_index(drop=True)

    def predict_day(mdl, frame_df, rows, day):
        m = tp.eligible(frame_df, day)
        X = tree_frame(frame_df.loc[m], day, blocks)
        if per_day:
            X = X.drop(columns="snapshot_day")
        P, mean = mdl.predict(X)
        if inflation:
            f = _trend_factor(ctx, rows[m], inflation)
            P, mean = P / f[:, None], mean / f
        return m, P, mean

    groups = [[d] for d in ctx.stages] if per_day else [ctx.stages]
    parts = []
    for days in groups:
        Xtr, ytr, wtr, rtr = tree_rows(ctx, trn, days, drop, rng, weighting, blocks)
        Xva, yva, wva, rva = tree_rows(ctx, val, days, 0.0, rng, weighting, blocks)
        if recent_half_life:
            for w, r in ((wtr, rtr), (wva, rva)):
                age = newest - ctx.df["injury_year"].to_numpy(dtype=float)[r]
                w *= 0.5 ** (age / recent_half_life)
        if inflation:
            ytr = np.log1p(np.expm1(ytr) * _trend_factor(ctx, rtr, inflation))
            yva = np.log1p(np.expm1(yva) * _trend_factor(ctx, rva, inflation))
        if per_day:  # constant within a per-day model
            Xtr, Xva = Xtr.drop(columns="snapshot_day"), Xva.drop(columns="snapshot_day")
        mdl = TREE_MODELS[model](ctx, a.seed, **(model_options or {})).fit(Xtr, ytr, wtr, Xva, yva, wva,
                                                                           rtr=rtr, rva=rva)
        for day in days:
            m, P, mean = predict_day(mdl, test, te, day)
            if calibrate:
                mc, Pc, _ = predict_day(mdl, calib, cal, day)
                yc = ctx.y[cal][mc]
                cuts = np.quantile(np.log1p(Pc[:, 1]), [1 / 3, 2 / 3]) if len(Pc) else np.array([0.0, 0.0])
                P = conformalize(Pc, yc, calib_groups(calib.loc[mc], day, Pc, calibrate, cuts),
                                 P, calib_groups(test.loc[m], day, P, calibrate, cuts), ctx.quantiles)
            parts.append(_prediction_rows(te, day, m, P, mean))
    return pd.concat(parts, ignore_index=True)


@dataclass(frozen=True)
class Experiment:
    fn: Callable[..., pd.DataFrame]
    description: str
    options: dict = field(default_factory=dict)
    stages: tuple[int, ...] | None = None  # snapshot days, if not the usual ones


TIMING_STAGES = (0, 7, 14, 30, 90, 180, 365)
R3_OPTIONS = {"model": "mixture", "per_day": True, "drop_prob": 0.0,
              "model_options": {"components": "zero_time_loss"}}

EXPERIMENTS: dict[str, Experiment] = {
    # references (Phase 0)
    "lookup": Experiment(exp_lookup, "R1: lookup tables (models/baseline.py), Loss Type used from day 0"),
    "linear_no_text": Experiment(exp_nn, "R2: linear quantile layer, no description", {"text": False}),
    "linear_text": Experiment(exp_nn, "Linear quantile layer + frozen Industry-BERT description embedding",
                              {"text": True}),
    # Phase 1: architecture
    "lgbm": Experiment(exp_trees, "1.1: LightGBM quantile + Tweedie, one model with snapshot day as input",
                       {"model": "lgbm"}),
    "catboost": Experiment(exp_trees, "1.2: CatBoost MultiQuantile + Tweedie, native categories",
                           {"model": "catboost"}),
    "lgbm_per_day": Experiment(exp_trees, "1.3: LightGBM, one model per snapshot day",
                               {"model": "lgbm", "per_day": True}),
    "nn_no_text": Experiment(exp_nn, "1.4: 2-layer network (64 hidden), no description",
                             {"text": False, "hidden": 64}),
    "lookup_fair": Experiment(exp_lookup, "1.5: lookup tables, Loss Type only from day 30",
                              {"loss_type_from": 30}),
    # Phase 2: training method and target (all on R3 = lgbm_per_day unless noted)
    "two_part": Experiment(exp_trees, "2.1: time-loss chance x cost per part (LightGBM per day)",
                           {"model": "mixture", "per_day": True, "model_options": {"components": "time_loss"}}),
    "three_part": Experiment(exp_trees, "2.2: $0 / medical-only / time-loss parts (LightGBM per day)",
                             {"model": "mixture", "per_day": True,
                              "model_options": {"components": "zero_time_loss"}}),
    "log_l2": Experiment(exp_trees, "2.3: log-scale L2 cost + validation error spread (LightGBM per day)",
                         {"model": "mixture", "per_day": True, "model_options": {"components": "single"}}),
    "tweedie_ratio": Experiment(exp_trees, "2.3: Tweedie average + validation ratio range (LightGBM per day)",
                                {"model": "tweedie_ratio", "per_day": True}),
    "lgbm_pair_weights": Experiment(exp_trees, "2.4: single LightGBM, each claim-day weighted equally",
                                    {"model": "lgbm", "weighting": "pair"}),
    "recent_weight": Experiment(exp_trees, "2.4: LightGBM per day, half weight per 2 years of age",
                                {"model": "lgbm", "per_day": True, "recent_half_life": 2.0}),
    "drop_0": Experiment(exp_trees, "2.5: LightGBM per day, no random hiding",
                         {"model": "lgbm", "per_day": True, "drop_prob": 0.0}),
    "drop_30": Experiment(exp_trees, "2.5: LightGBM per day, 30% random hiding",
                          {"model": "lgbm", "per_day": True, "drop_prob": 0.3}),
    "inflation_3": Experiment(exp_trees, "2.6: LightGBM per day, 3% trial annual trend",
                              {"model": "lgbm", "per_day": True, "inflation": 0.03}),
    "inflation_6": Experiment(exp_trees, "2.6: LightGBM per day, 6% trial annual trend",
                              {"model": "lgbm", "per_day": True, "inflation": 0.06}),
    "three_part_drop0": Experiment(exp_trees, "2.2 + 2.5: three-part model, no random hiding",
                                   {"model": "mixture", "per_day": True, "drop_prob": 0.0,
                                    "model_options": {"components": "zero_time_loss"}}),
    # Phase 3: ranges (on R3 = three_part_drop0 unless noted); 20% of training claims held out
    "calib_control": Experiment(exp_trees, "3.x control: R3 with 20% of training claims held out, unused",
                                {**R3_OPTIONS, "calib_source": "random"}),
    "conf_day": Experiment(exp_trees, "3.1: R3 + conformal range per snapshot day",
                           {**R3_OPTIONS, "calibrate": "day", "calib_source": "random"}),
    "conf_group": Experiment(exp_trees, "3.2: R3 + conformal range per day and claim group",
                             {**R3_OPTIONS, "calibrate": "group", "calib_source": "random"}),
    "conf_day_latest": Experiment(exp_trees, "3.1: as conf_day, calibration claims from the newest training year",
                                  {**R3_OPTIONS, "calibrate": "day", "calib_source": "latest"}),
    "conf_group_latest": Experiment(exp_trees, "3.2: as conf_group, calibration claims from the newest training year",
                                    {**R3_OPTIONS, "calibrate": "group", "calib_source": "latest"}),
    "conf_lgbm_group": Experiment(exp_trees, "3.2 on plain quantile LightGBM per day (no random hiding)",
                                  {"model": "lgbm", "per_day": True, "drop_prob": 0.0, "calibrate": "group",
                                   "calib_source": "random"}),
    # Phase 4: features (all on R3)
    **{f"feat_{n}": Experiment(exp_trees, f"4.2-4.8: R3 + {n.replace('_', ' ')}",
                               {**R3_OPTIONS, "features": {"extra": [n]}})
       for n in ("keywords", "topics", "bert16", "group_history", "more_columns", "claimant_history")},
    **{f"timing_{d}": Experiment(exp_trees, f"4.9: R3, Loss Type and time-loss known from day {d}",
                                 {**R3_OPTIONS, "features": {"available_from": {"loss_type": d, "time_loss": d}}},
                                 stages=TIMING_STAGES)
       for d in (0, 7, 14, 30)},
    # Phase 4 combinations of the single changes that helped
    "feat_text": Experiment(exp_trees, "4.x: R3 + keywords + topics + bert16",
                            {**R3_OPTIONS, "features": {"extra": ["keywords", "topics", "bert16"]}}),
    "feat_bert_topics": Experiment(exp_trees, "4.x: R3 + topics + bert16",
                                   {**R3_OPTIONS, "features": {"extra": ["topics", "bert16"]}}),
    "feat_text_lean": Experiment(exp_trees, "4.x: R3 + topics + bert16, without insured, claim type, legal",
                                 {**R3_OPTIONS, "features": {"extra": ["topics", "bert16"],
                                                             "drop": ["insured", "claim_type", "legal"]}}),
    "feat_text_history": Experiment(exp_trees, "4.x: R3 + keywords + topics + bert16 + claimant history",
                                    {**R3_OPTIONS, "features": {"extra": ["keywords", "topics", "bert16",
                                                                          "claimant_history"]}}),
}
# 4.1: R3 without one input group at a time
EXPERIMENTS.update({f"without_{b.name}": Experiment(exp_trees, f"4.1: R3 without {b.name}",
                                                    {**R3_OPTIONS, "features": {"drop": [b.name]}})
                    for b in TREE_BLOCKS})


# ---- Phase 5: combining models (5.1, 5.2)
def exp_blend(ctx: Context, tr: np.ndarray, te: np.ndarray, members: tuple = ()) -> pd.DataFrame:
    """Weighted blend of registered experiments. ``members``: (experiment name, weight, seed or None).

    low / median / high are averaged on the log1p scale (a weighted average of quantiles, which is
    still a valid range); the average cost is averaged in dollars. Weights are fixed in advance, so
    nothing is tuned on test claims. A seed replaces the member's random seed (5.2).
    """
    total = sum(w for _, w, _ in members)
    acc = None
    for name, w, seed in members:
        e = EXPERIMENTS[name]
        c = ctx if seed is None else dataclasses.replace(ctx, args=argparse.Namespace(**{**vars(ctx.args), "seed": seed}))
        p = e.fn(c, tr, te, **e.options).set_index(["row", "day"]).sort_index()
        part = pd.concat([np.log1p(p[["low", "median", "high"]]) * (w / total), p[["mean"]] * (w / total)], axis=1)
        if acc is None:
            acc = part
        else:
            if not acc.index.equals(part.index):
                raise ValueError(f"blend member {name} scores different claims or days")
            acc += part
    acc[["low", "median", "high"]] = np.expm1(acc[["low", "median", "high"]]).clip(lower=0)
    return acc.reset_index()


BEST = "feat_text_lean"  # R3 after Phase 4
EXPERIMENTS.update({
    "blend_lookup_25": Experiment(exp_blend, "5.1: 75% R3 + 25% fair lookup tables",
                                  {"members": ((BEST, 0.75, None), ("lookup_fair", 0.25, None))}),
    "blend_lookup_50": Experiment(exp_blend, "5.1: 50% R3 + 50% fair lookup tables",
                                  {"members": ((BEST, 0.5, None), ("lookup_fair", 0.5, None))}),
    "blend_nn_25": Experiment(exp_blend, "5.1: 75% R3 + 25% 2-layer network",
                              {"members": ((BEST, 0.75, None), ("nn_no_text", 0.25, None))}),
    "seeds_5": Experiment(exp_blend, "5.2: R3 averaged over 5 random seeds",
                          {"members": tuple((BEST, 1.0, s) for s in range(5))}),
    "seeds_5_lookup_25": Experiment(exp_blend, "5.1 + 5.2: 75% R3 over 5 seeds + 25% fair lookup tables",
                                    {"members": tuple((BEST, 0.15, s) for s in range(5)) + (("lookup_fair", 0.25, None),)}),
})



# ----------------------------------------------------------------------------- scoring
FOLD_MEASURES = ("miss_median", "bias_ratio", "share_inside_range")  # also reported per fold
# Coverage by kind of claim (scoring only: uses the claim's final time-loss status)
CLAIM_GROUPS = {"medical_only": 0.0, "time_loss": 1.0, "unknown": None}


def _coverage_by_group(p: pd.DataFrame) -> dict:
    if "time_loss" not in p:
        return {}
    tl = p["time_loss"]
    out = {}
    for name, v in CLAIM_GROUPS.items():
        g = p[tl.isna()] if v is None else p[tl == v]
        inside = (g["actual"] >= g["low"]) & (g["actual"] <= g["high"])
        out[name] = {"n": int(len(g)), "share_inside_range": float(inside.mean()) if len(g) else None}
    return out


def _metrics(p: pd.DataFrame) -> dict:
    mean = p["mean"].to_numpy() if "mean" in p else None
    return tp.cost_metrics(p["low"].to_numpy(), p["median"].to_numpy(), p["high"].to_numpy(),
                           p["actual"].to_numpy(), mean=mean)


def _miss_median(p: pd.DataFrame) -> float | None:
    return None if p.empty else _metrics(p)["miss_median"]


def summarize(pred: pd.DataFrame, stages: list[int]) -> dict:
    """Pooled measures by day, headline per fold, and the same-claims view."""
    by_day = {}
    for day in stages:
        p = pred[pred["day"] == day]
        m = _metrics(p)
        per_fold = {str(f): _metrics(g) for f, g in p.groupby("fold")}
        for k in FOLD_MEASURES:
            m[f"{k}_by_fold"] = {f: v.get(k) for f, v in per_fold.items()}
        m["coverage_by_group"] = _coverage_by_group(p)
        by_day[str(day)] = m
    same = {}
    for T in stages[1:]:
        cohort = pred.loc[pred["day"] == T, ["fold", "ClaimNum"]]
        if cohort.empty:
            continue
        sub = pred.merge(cohort, on=["fold", "ClaimNum"])
        same[str(T)] = {"n": int(len(cohort)),
                        "miss_median_at_day": {str(d): _miss_median(sub[sub["day"] == d]) for d in stages if d <= T}}
    return {"by_day": by_day, "same_claims": same}


def run_experiment(name: str, ctx: Context, test_years, out_root: Path) -> dict:
    exp = EXPERIMENTS[name]
    if exp.stages:
        ctx = dataclasses.replace(ctx, stages=sorted(set(exp.stages) | {0}))
    out_dir = out_root / name
    tp.check_out_dir(out_dir)
    t0 = time.time()
    parts, fold_info = [], []
    for year, tr, te in folds(ctx.df, test_years):
        tf = time.time()
        p = exp.fn(ctx, tr, te, **exp.options)
        p["fold"] = year
        parts.append(p)
        fold_info.append({"test_year": year, "train_claims": int(len(tr)), "test_claims": int(len(te)),
                          "seconds": round(time.time() - tf, 1)})
        log.info("%s fold %d: %d train, %d test claims, %d predictions (%.1fs)",
                 name, year, len(tr), len(te), len(p), time.time() - tf)
    pred = pd.concat(parts, ignore_index=True)
    pred["ClaimNum"] = ctx.df["ClaimNum"].to_numpy()[pred["row"].to_numpy()]
    pred["actual"] = np.expm1(ctx.y[pred["row"].to_numpy()])
    pred["time_loss"] = ctx.df["time_loss"].to_numpy(dtype=float)[pred["row"].to_numpy()]
    pred = pred[["fold", "ClaimNum", "day", "actual", "low", "median", "high", "mean", "time_loss"]]

    metrics = {"experiment": name, "description": exp.description, "options": exp.options,
               "test_years": [f["test_year"] for f in fold_info], "folds": fold_info,
               "seconds": round(time.time() - t0, 1), **summarize(pred, ctx.stages)}
    out_dir.mkdir(parents=True, exist_ok=True)
    pred.to_parquet(out_dir / "predictions.parquet", index=False)
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2))
    log.info("%s: miss_median by day %s (%.0fs)", name,
             {d: round(v["miss_median"], 2) for d, v in metrics["by_day"].items() if v.get("miss_median") is not None},
             metrics["seconds"])
    return metrics


# ----------------------------------------------------------------------------- compare
def _fmt(v, pct: bool = False) -> str:
    if v is None:
        return "-"
    return f"{v * 100:.0f}%" if pct else f"{v:.2f}"


PCT = {"miss_median", "share_missed_over_100pct", "miss_vs_prediction_median", "total_dollar_error_share",
       "share_inside_range"}
LABELS = {
    "miss_median": "Typical miss (headline, lower is better)",
    "share_missed_over_100pct": "Share missed by more than 2x (lower is better)",
    "miss_vs_prediction_median": "Typical miss as % of prediction (lower is better)",
    "total_dollar_error_share": "Total dollars missed / total actual (lower is better)",
    "bias_ratio": "Bias of the average prediction: total predicted / total actual (1.00 is best)",
    "share_inside_range": "Share inside low-high range (target 80%)",
    "range_width_median": "Typical range width, high / low (lower is better)",
    "rank_correlation": "Ranking, Spearman (higher is better)",
}


def compare(out_root: Path) -> str:
    """Markdown tables across every experiment that has metrics.json under ``out_root``."""
    runs = {}
    for f in sorted(out_root.glob("*/metrics.json")):
        runs[f.parent.name] = json.loads(f.read_text())
    if not runs:
        raise SystemExit(f"no experiment results under {out_root}")
    years = {tuple(r["test_years"]) for r in runs.values()}
    days = sorted({d for r in runs.values() for d in r["by_day"]}, key=int)
    lines = ["# Expected-payout experiments", ""]
    if len(years) > 1:
        lines += ["**Warning: experiments were run on different test years; they are not comparable.**", ""]
    lines += [f"Test years: {', '.join(map(str, sorted(next(iter(years)))))}. "
              "Measures pool every fold's test predictions.", ""]
    lines += ["| Experiment | Description |", "|---|---|"]
    lines += [f"| {n} | {r['description']} |" for n, r in runs.items()]
    n_at = {d: r["by_day"][d]["n"] for r in runs.values() for d in r["by_day"]}
    lines += ["", "Test claims scored at each day: " + ", ".join(
        f"day {d}: {n_at[d]:,}" for d in days), ""]

    for measure in SUMMARY_MEASURES:
        lines += [f"## {LABELS[measure]}", "", "| Experiment | " + " | ".join(f"Day {d}" for d in days) + " |",
                  "|---|" + "---|" * len(days)]
        for n, r in runs.items():
            cells = []
            for d in days:
                m = r["by_day"].get(d)
                if m is None:
                    cells.append("")
                    continue
                cell = _fmt(m.get(measure), measure in PCT)
                if measure in FOLD_MEASURES:
                    folds_ = [v for v in m.get(f"{measure}_by_fold", {}).values() if v is not None]
                    if len(folds_) > 1:
                        pct = measure in PCT
                        cell += f" ({_fmt(min(folds_), pct)} to {_fmt(max(folds_), pct)})"
                cells.append(cell)
            lines.append(f"| {n} | " + " | ".join(cells) + " |")
        if measure in FOLD_MEASURES:
            lines += ["", "In brackets: lowest and highest single-fold value."]
        lines.append("")

    lines += ["## Share inside range by kind of claim (target 80% each)", "",
              "Medical-only / time-loss / unknown, by the claim's final status.", "",
              "| Experiment | " + " | ".join(f"Day {d}" for d in days) + " |", "|---|" + "---|" * len(days)]
    for n, r in runs.items():
        cells = []
        for d in days:
            g = (r["by_day"].get(d) or {}).get("coverage_by_group") or {}
            cells.append(" / ".join(_fmt((g.get(k) or {}).get("share_inside_range"), True) for k in CLAIM_GROUPS)
                         if g else "-")
        lines.append(f"| {n} | " + " | ".join(cells) + " |")
    lines.append("")

    lines += ["## Same claims over time (typical miss)", "",
              "Each row follows the claims still open at day T and scores them at every earlier day.", ""]
    for n, r in runs.items():
        sc = r["same_claims"]
        if not sc:
            continue
        lines += [f"**{n}**", "", "| Claims open at | n | " + " | ".join(f"Day {d}" for d in days) + " |",
                  "|---|---|" + "---|" * len(days)]
        for T, v in sc.items():
            cells = [_fmt(v["miss_median_at_day"].get(d), True) if d in v["miss_median_at_day"] else ""
                     for d in days]
            lines.append(f"| day {T} | {v['n']:,} | " + " | ".join(cells) + " |")
        lines.append("")
    text = "\n".join(lines)
    (out_root / "summary.md").write_text(text, encoding="utf-8")
    return text


# ----------------------------------------------------------------------------- cli
def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Run and compare expected-payout experiments.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list registered experiments")
    r = sub.add_parser("run", help="run experiments")
    r.add_argument("names", nargs="+", help="experiment names, or 'all'")
    r.add_argument("--test-years", default=",".join(map(str, DEFAULT_TEST_YEARS)))
    r.add_argument("--clean-dir", default=str(tp.ROOT / "data" / "clean"))
    r.add_argument("--config", default=str(tp.ROOT / "config" / "weights.yaml"))
    r.add_argument("--out-root", default=str(DEFAULT_OUT_ROOT))
    r.add_argument("--seed", type=int, default=0)
    c = sub.add_parser("compare", help="table across experiments")
    c.add_argument("--out-root", default=str(DEFAULT_OUT_ROOT))
    a = p.parse_args(argv)

    if a.cmd == "list":
        for n, e in EXPERIMENTS.items():
            print(f"{n:20s} {e.description}")
        return
    if a.cmd == "compare":
        print(compare(Path(a.out_root)))
        return
    names = list(EXPERIMENTS) if a.names == ["all"] else a.names
    unknown = [n for n in names if n not in EXPERIMENTS]
    if unknown:
        raise SystemExit(f"unknown experiments: {unknown}. Known: {list(EXPERIMENTS)}")
    out_root = Path(a.out_root)
    tp.check_out_dir(out_root)
    ctx = load_context(Path(a.clean_dir), Path(a.config), seed=a.seed)
    years = [int(y) for y in a.test_years.split(",")]
    for n in names:
        run_experiment(n, ctx, years, out_root)
    print(compare(out_root))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
