"""Complexity model: the chance of each complexity factor, combined into a 0-100 score.

Factors (each one a separate classifier per snapshot day, 0/30/90/180/365 days after injury):
  * time_loss       the worker misses work and indemnity (wage replacement) is paid
  * heavy_medical   medical paid ends above HEAVY_MEDICAL_USD
  * long_duration   the claim stays open more than LONG_DAYS days
  * escalation      litigation, vocational rehab, permanent impairment (PPD) or an independent
                    medical exam: each is too rare in this extract to model alone (<1.5% of claims)

Rules this module follows (CLAUDE.md):
  * Inputs are the same intake / day-by-day inputs as the cost model, never touch points: no
    counts of diary tasks or examiner activity. Diary task WORDING is used only to define the
    escalation outcome label (did it happen), never as an input.
  * Cost and complexity stay separate: nothing here reads the cost model or its outputs.
  * A factor that is already known by the scoring day (time loss recorded from day 30; legal
    involvement once its first task is due; open past a year at day 365) is certain, not predicted.

Each factor's chance is turned into a 0-100 sub-score by ranking it against claims at the same
snapshot day (so 80 = riskier than 80% of claims at this stage; ties take the middle rank, so a
factor every claim at that stage shares scores 50). The score therefore means "complex for a claim
this old", and claims open a long time are not all pushed to the top. The overall score is the
weighted average of the sub-scores, with the weights in config/weights.yaml.
"""
from __future__ import annotations

import dataclasses
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
PAYOUT = HERE.parent / "expected-payout-model"
for p in (HERE, PAYOUT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import experiments as ex  # noqa: E402
import train as tp  # noqa: E402
from pipeline.features import LEGAL_PATTERN  # noqa: E402

FACTORS = ("time_loss", "heavy_medical", "long_duration", "escalation")
# Each factor fills one of the four sub-score slots the dashboard, weights and database use.
SLOT = {"long_duration": "duration", "heavy_medical": "medical_intensity", "time_loss": "time_loss",
        "escalation": "legal"}
LABELS = {"time_loss": "time loss", "heavy_medical": "heavy medical costs",
          "long_duration": "open over a year", "escalation": "escalation (legal, rehab, impairment)"}
HEAVY_MEDICAL_USD = 5000.0   # placeholder threshold, pending Penser
LONG_DAYS = 365
ESCALATION_TASKS = r"\bppd\b|impairment|permanent partial|\bime\b|independent medical|vocation"
DROP = ("insured", "claim_type", "legal")          # same inputs as the selected cost model
TOPICS_K, BERT_K = 20, 16
MIN_POSITIVES = 10   # fewer positive training claims than this: use the base rate instead of a model


def add_labels(df: pd.DataFrame, diary: pd.DataFrame | None) -> pd.DataFrame:
    """Outcome label per factor (1/0) for closed claims with a known final cost; NaN otherwise."""
    out = df.copy()
    ref = (out["is_closed"].astype(bool) & out["has_financials"].astype(bool) & out["Total Incurred"].notna())
    esc_ids: set = set()
    if diary is not None and len(diary):
        text = (diary["Diary Name"].fillna("") + " " + diary["Diary Type"].fillna("")).str.lower()
        rx = f"{LEGAL_PATTERN}|{ESCALATION_TASKS}"
        esc_ids = set(diary.loc[text.str.contains(rx, regex=True, flags=re.IGNORECASE), "ClaimNum"])
    labels = {
        "time_loss": out["Indemnity Paid"].fillna(0) > 0,
        "heavy_medical": out["Medical Paid"].fillna(0) > HEAVY_MEDICAL_USD,
        "long_duration": out["days_to_close"] > LONG_DAYS,
        "escalation": (out["ClaimNum"].isin(esc_ids) | (out["Rehab Paid"].fillna(0) > 0)
                       | out.get("legal_flag", pd.Series(False, index=out.index)).fillna(False).astype(bool)),
    }
    for f, lab in labels.items():
        out[f"lab_{f}"] = lab.astype(float).where(ref)
    return out


def known_at(frame: pd.DataFrame, day: int) -> dict[str, np.ndarray]:
    """Factors already settled by ``day`` (1 or 0), NaN where they still need a prediction."""
    n = len(frame)
    nan = np.full(n, np.nan)
    tl = pd.to_numeric(frame.get("time_loss", pd.Series(np.nan, index=frame.index)), errors="coerce").to_numpy()
    legal_day = pd.to_numeric(frame.get("legal_first_day", pd.Series(np.nan, index=frame.index)),
                              errors="coerce").to_numpy()
    return {
        "time_loss": tl.copy() if day >= 30 else nan.copy(),               # recorded from day 30
        "heavy_medical": nan.copy(),
        "long_duration": np.ones(n) if day >= LONG_DAYS else nan.copy(),   # still open at a year
        "escalation": np.where(legal_day <= day, 1.0, np.nan),             # legal task already due
    }


class ComplexityModel:
    """One binary classifier per (factor, snapshot day), plus the reference used for sub-scores."""

    def __init__(self, ctx: ex.Context):
        self.ctx = ctx

    def text_columns(self, texts: list[str], embeddings: np.ndarray) -> pd.DataFrame:
        T = self.topics.transform(texts)
        B = self.pca.transform(embeddings)
        B[np.array([not t for t in texts])] = np.nan
        cols = {f"topic_{j:02d}": T[:, j] for j in range(T.shape[1])}
        cols.update({f"bert_{j:02d}": B[:, j] for j in range(B.shape[1])})
        return pd.DataFrame(cols)

    def fit(self, train_rows: np.ndarray) -> "ComplexityModel":
        ctx, a = self.ctx, self.ctx.args
        if "lab_time_loss" not in ctx.df:
            raise ValueError("ctx.df needs labels: use add_labels() first")
        texts = ctx.df["text"].fillna("").tolist()
        self.topics = ex.fit_topics(texts, train_rows, TOPICS_K)
        self.pca = ex.fit_pca(ctx.emb, train_rows, BERT_K)
        extra = self.text_columns(texts, ctx.emb)
        extra.index = ctx.df.index
        self.fctx = dataclasses.replace(ctx, df=pd.concat([ctx.df, extra], axis=1))
        self.blocks = [b for b in ex.TREE_BLOCKS if b.name not in DROP] + ex._numeric_blocks(extra.columns)
        trn, val = ex._val_split(train_rows, a.val_frac, a.seed)
        rng = np.random.default_rng(a.seed)
        self.models: dict = {}
        self.base_rate: dict = {}
        self.reference: dict = {}
        for day in ctx.stages:
            Xtr, _, wtr, rtr = ex.tree_rows(self.fctx, trn, [day], 0.0, rng, "claim", self.blocks)
            Xva, _, wva, rva = ex.tree_rows(self.fctx, val, [day], 0.0, rng, "claim", self.blocks)
            Xtr, Xva = Xtr.drop(columns="snapshot_day"), Xva.drop(columns="snapshot_day")
            cats = {c: sorted(Xtr[c].dropna().unique().tolist()) for c in ex.cat_cols(Xtr)}
            for f in FACTORS:
                ytr = self.fctx.df[f"lab_{f}"].to_numpy()[rtr]
                yva = self.fctx.df[f"lab_{f}"].to_numpy()[rva]
                mt, mv = ~np.isnan(ytr), ~np.isnan(yva)
                rate = float(np.average(ytr[mt], weights=wtr[mt])) if mt.any() else 0.0
                self.base_rate[(f, day)] = rate
                if ytr[mt].sum() < MIN_POSITIVES or (1 - ytr[mt]).sum() < MIN_POSITIVES:
                    self.models[(f, day)] = None
                    continue
                params = {**ex.LGBM_PARAMS, "objective": "binary", "seed": a.seed}
                m = ex._lgb_train(params, ex._lgbm_cats(Xtr[mt], cats), ytr[mt], wtr[mt],
                                  ex._lgbm_cats(Xva[mv], cats), yva[mv], wva[mv])
                self.models[(f, day)] = (m, cats)
            # reference for sub-scores: validation claims open at this day, as known that day
            if len(rva):
                p = self.predict(self.fctx.df.loc[rva], day)
                self.reference[day] = {f: np.sort(np.asarray(p[f], float)) for f in FACTORS}
        return self

    def _predict_models(self, X: pd.DataFrame, day: int) -> dict[str, np.ndarray]:
        out = {}
        for f in FACTORS:
            mc = self.models[(f, day)]
            if mc is None:
                out[f] = np.full(len(X), self.base_rate[(f, day)])
            else:
                m, cats = mc
                out[f] = ex._lgb_predict(m, ex._lgbm_cats(X, cats))
        return out

    def predict(self, frame: pd.DataFrame, day: int) -> dict[str, np.ndarray]:
        """Chance of each factor (0-1) for every row of ``frame`` as known ``day`` days after injury,
        plus ``known_<factor>`` flags (True where the factor was already settled, not predicted)."""
        X = ex.tree_frame(frame, day, self.blocks).drop(columns="snapshot_day")
        p = self._predict_models(X, day)
        k = known_at(frame, day)
        out = {}
        for f in FACTORS:
            known = ~np.isnan(k[f])
            out[f] = np.where(known, k[f], p[f])
            out[f"known_{f}"] = known
        return out


def subscores(probs: dict[str, np.ndarray], reference: dict, days=0) -> dict[str, np.ndarray]:
    """0-100 per factor: the claim's mid-rank among reference claims at the same snapshot day
    (share with a lower chance, plus half the share with an equal one). ``reference`` maps day ->
    factor -> sorted chances; ``days`` is one day for all claims or one per claim."""
    n = len(np.asarray(probs[FACTORS[0]]))
    days = np.broadcast_to(np.asarray(days), (n,))
    out = {f: np.zeros(n) for f in FACTORS}
    for day in np.unique(days):
        sel = days == day
        ref_day = reference[int(day)] if int(day) in reference else reference[min(reference, key=lambda d: abs(d - day))]
        for f in FACTORS:
            ref = ref_day[f]
            p = np.asarray(probs[f], float)[sel]
            lo = np.searchsorted(ref, p, side="left")
            hi = np.searchsorted(ref, p, side="right")
            out[f][sel] = 100.0 * (lo + hi) / 2 / max(len(ref), 1)
    return out


def overall(sub: dict[str, np.ndarray], weights: dict[str, float]) -> np.ndarray:
    """Weighted average of the sub-scores; weights are keyed by slot (duration, medical_intensity,
    time_loss, legal), the same formula the dashboard uses for previews."""
    w = {f: float(weights[SLOT[f]]) for f in FACTORS}
    total = sum(w.values())
    if total <= 0:
        raise ValueError("complexity weights must sum to a positive number")
    return np.clip(sum(w[f] * sub[f] for f in FACTORS) / total, 0, 100)


def reasons(probs: dict[str, np.ndarray], sub: dict[str, np.ndarray], weights: dict[str, float],
            top: int = 3, days=0) -> list[list[str]]:
    """Top contributing factors per claim, in words."""
    rows = []
    n = len(next(iter(sub.values())))
    days = np.broadcast_to(np.asarray(days), (n,))
    for i in range(n):
        peers = "new claims" if days[i] == 0 else f"claims at day {int(days[i])}"
        contrib = sorted(FACTORS, key=lambda f: -float(weights[SLOT[f]]) * sub[f][i])
        texts = []
        for f in contrib[:top]:
            p = float(probs[f][i])
            if probs.get(f"known_{f}") is not None and bool(probs[f"known_{f}"][i]):
                texts.append(f"{LABELS[f].capitalize()}: {'already happened' if p >= 0.5 else 'ruled out so far'}")
            else:
                texts.append(f"{LABELS[f].capitalize()}: {p:.0%} chance (above {sub[f][i]:.0f}% of {peers})")
        rows.append(texts)
    return rows
