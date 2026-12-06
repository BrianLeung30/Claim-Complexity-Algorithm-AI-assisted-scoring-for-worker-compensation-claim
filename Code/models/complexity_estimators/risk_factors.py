"""Complexity model: predicted chances of complexity factors (models/complexity-model/).

Factors: time loss, heavy medical costs, long duration (open over a year) and escalation (legal,
vocational rehab, permanent impairment, independent medical exam). Each chance is ranked against
claims as known at intake to give a 0-100 sub-score; the overall score is the weighted average.

How claims are scored (the same as the cost model):
  * Open claims: the production model at the latest snapshot day reached by the extract's date.
  * Closed training claims: an out-of-sample prediction from a model trained without the claim's
    injury year, as known at intake.
"""
from __future__ import annotations

import json
import logging
import pickle
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from models import baseline

from .base import ClaimData, ComplexityEstimator, finish, weighted

HERE = Path(__file__).resolve().parents[1] / "complexity-model"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import complexity_model as cxm  # noqa: E402
import complexity_eval as cxe  # noqa: E402
import experiments as ex  # noqa: E402
import train as tp  # noqa: E402

log = logging.getLogger(__name__)
MIN_YEAR_CLAIMS = 200
EMPTY_DIARY = pd.DataFrame({"ClaimNum": pd.Series(dtype="string"), "Diary Name": pd.Series(dtype="string"),
                            "Diary Type": pd.Series(dtype="string"), "Due Date": pd.Series(dtype="datetime64[ns]")})


class RiskFactorEstimator(ComplexityEstimator):
    name = "risk_factors"
    version = "2"   # 2: sub-scores ranked against claims of the same age
    needs_training = True
    needs_clean_data = True
    slot_labels = {"duration": "Long duration", "medical_intensity": "Heavy medical", "time_loss": "Time loss",
                   "legal": "Escalation"}

    def __init__(self, embed_fn=None, validation_year: int | None = None, min_year_claims: int = MIN_YEAR_CLAIMS):
        self.embed_fn = embed_fn
        self.validation_year = validation_year
        self.min_year_claims = min_year_claims
        self.model: cxm.ComplexityModel | None = None
        self.oof: pd.DataFrame | None = None
        self.report = {}
        self._ctx_cache: dict = {}

    # ------------------------------------------------------------------ data
    def _context(self, data: ClaimData, cfg: dict) -> ex.Context:
        key = (id(data), cfg["inflation"], cfg["as_of_year"])
        if key not in self._ctx_cache:
            args = tp.parse_args([])
            diary = data.diary if data.diary is not None else EMPTY_DIARY
            df = cxm.add_labels(tp.prepare(data.features.reset_index(drop=True), diary), diary)
            clean_dir = Path(data.source) if data.source != "memory" else tp.ROOT / "data" / "clean"
            stages = sorted({int(s) for s in args.stages.split(",")} | {0})
            ctx = ex.Context(df=df, y=tp.target(df, cfg), cfg=cfg, stages=stages, args=args,
                             clean_dir=clean_dir, embed_fn=self.embed_fn)
            self._ctx_cache = {key: ctx}
        return self._ctx_cache[key]

    def _frame(self, ctx: ex.Context, rows: np.ndarray) -> pd.DataFrame:
        texts = ctx.df["text"].fillna("").tolist()
        cols = self.model.text_columns([texts[i] for i in rows], ctx.emb[rows])
        cols.index = ctx.df.index[rows]
        return pd.concat([ctx.df.loc[rows], cols], axis=1)

    # ------------------------------------------------------------------ training
    def _validate(self, ctx: ex.Context, ref: np.ndarray) -> dict:
        years = ctx.df.loc[ref, "injury_year"].astype(int)
        counts = years.value_counts().sort_index()
        big = counts[counts >= self.min_year_claims].index.tolist()
        cands = big if len(big) >= 2 else counts.index.tolist()
        year = self.validation_year or (cands[-2] if len(cands) >= 2 else cands[-1])
        tr, te = ref[(years < year).to_numpy()], ref[(years == year).to_numpy()]
        m = cxm.ComplexityModel(ctx).fit(tr)
        test = m.fctx.df.loc[te]
        by_factor: dict = {}
        for day in ctx.stages:
            e = tp.eligible(test, day)
            if not e.any():
                continue
            p = m.predict(test.loc[e], day)
            for f in cxm.FACTORS:
                y = test.loc[e, f"lab_{f}"].to_numpy()
                ok = ~np.isnan(y)
                if ok.sum():
                    r = cxe.calib(p[f][ok], y[ok])
                    by_factor.setdefault(f, {})[str(day)] = {k: r[k] for k in (
                        "n", "positives", "observed_rate", "mean_predicted", "predicted_over_observed", "auc", "ece")}
        return {"validation_year": int(year), "train_claims": int(len(tr)), "test_claims": int(len(te)),
                "by_factor": by_factor}

    def _out_of_sample(self, ctx: ex.Context, ref: np.ndarray) -> pd.DataFrame:
        """Chances for every closed training claim at every snapshot day it was open, each from a
        model trained without the claim's injury year. Indexed by (ClaimNum, day)."""
        years = ctx.df.loc[ref, "injury_year"].astype(int)
        counts = years.value_counts()
        group = years.where(years.map(counts) >= self.min_year_claims, -1).to_numpy()
        parts = []
        for g in np.unique(group):
            te, tr = ref[group == g], ref[group != g]
            m = cxm.ComplexityModel(ctx).fit(tr)
            test = m.fctx.df.loc[te]
            for day in ctx.stages:
                e = tp.eligible(test, day)
                if not e.any():
                    continue
                p = m.predict(test.loc[e], day)
                parts.append(pd.DataFrame({"ClaimNum": test.loc[e, "ClaimNum"].to_numpy(), "day": int(day),
                                           **{k: v for k, v in p.items()}}))
            log.info("out-of-sample group %s: %d claims", "small years" if g == -1 else g, len(te))
        return pd.concat(parts, ignore_index=True).set_index(["ClaimNum", "day"]).sort_index()

    def _oof_day0(self) -> pd.DataFrame:
        if "day" not in (self.oof.index.names or []):   # model saved before every-day predictions
            return self.oof
        return self.oof.xs(0, level="day")

    def fit(self, data: ClaimData, cfg: dict) -> dict:
        t0 = time.time()
        ctx = self._context(data, cfg)
        ref = baseline.reference_claims(ctx.df).index.to_numpy()
        log.info("validating on a held-out injury year...")
        report = self._validate(ctx, ref)
        log.info("out-of-sample chances for closed claims (one model per injury year)...")
        self.oof = self._out_of_sample(ctx, ref)
        log.info("training the production model on %d closed claims...", len(ref))
        self.model = cxm.ComplexityModel(ctx).fit(ref)
        self.report = {**report, "production_train_claims": int(len(ref)), "data_fingerprint": data.fingerprint(),
                       "heavy_medical_usd": cxm.HEAVY_MEDICAL_USD, "long_days": cxm.LONG_DAYS,
                       "trained_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "training_seconds": round(time.time() - t0, 1)}
        return self.report

    # ------------------------------------------------------------------ prediction
    def snapshot_day(self, injury_dates: pd.Series, as_of: pd.Timestamp) -> np.ndarray:
        age = (as_of - pd.to_datetime(injury_dates, errors="coerce")).dt.days.to_numpy(dtype=float)
        stages = np.array(sorted({d for _, d in self.model.models}))
        idx = np.searchsorted(stages, np.nan_to_num(age, nan=0.0), side="right") - 1
        return stages[np.clip(idx, 0, None)]

    def probabilities(self, data: ClaimData, claim_nums, cfg, as_of=None) -> tuple[pd.DataFrame, np.ndarray]:
        """(chance of each factor and known_<factor> flags per claim, snapshot day per claim)."""
        nums = list(claim_nums)
        as_of = data.as_of if as_of is None else as_of
        f = data.features.loc[nums]
        cols = [*cxm.FACTORS, *[f"known_{x}" for x in cxm.FACTORS]]
        out = pd.DataFrame(index=range(len(nums)), columns=cols, dtype=float)
        days = np.zeros(len(nums))
        closed = f["is_closed"].to_numpy(dtype=bool)
        oof0 = self._oof_day0()
        in_oof = closed & f["ClaimNum"].isin(oof0.index).to_numpy()
        if in_oof.any():
            out.loc[in_oof, cols] = oof0.loc[f["ClaimNum"].to_numpy()[in_oof], cols].to_numpy(dtype=float)
        live = ~in_oof
        if live.any():
            ctx = self._context(data, cfg)
            pos = pd.Series(np.arange(len(ctx.df)), index=ctx.df["ClaimNum"].to_numpy())
            rows = pos.loc[f["ClaimNum"].to_numpy()[live]].to_numpy()
            live_days = np.where(closed[live], 0, self.snapshot_day(ctx.df.loc[rows, "Date Of Injury"], as_of))
            frame = self._frame(ctx, rows)
            idx = np.flatnonzero(live)
            for day in np.unique(live_days):
                sel = live_days == day
                p = self.model.predict(frame.iloc[np.flatnonzero(sel)], int(day))
                out.loc[idx[sel], cols] = np.column_stack([np.asarray(p[c], float) for c in cols])
                days[idx[sel]] = day
        return out, days

    def predict(self, data: ClaimData, claim_nums, cfg, as_of=None) -> pd.DataFrame:
        if self.model is None:
            raise RuntimeError("risk_factors has not been trained; run `python cli.py train-complexity-model`")
        probs, days = self.probabilities(data, claim_nums, cfg, as_of)
        pdict = {c: probs[c].to_numpy(float) for c in probs}
        for x in cxm.FACTORS:
            pdict[f"known_{x}"] = pdict[f"known_{x}"].astype(bool)
        sub = cxm.subscores(pdict, self.model.reference, days)
        out = pd.DataFrame({"ClaimNum": list(claim_nums)})
        for x in cxm.FACTORS:
            out[f"subscore_{cxm.SLOT[x]}"] = sub[x]
        out["complexity_score"] = weighted(out, cfg["weights"])
        reasons = cxm.reasons(pdict, sub, cfg["weights"], days=days)
        for r in range(3):
            out[f"reason_{r + 1}"] = [rs[r] if len(rs) > r else None for rs in reasons]
        out["complexity_snapshot_day"] = days
        out["complexity_details"] = [
            json.dumps({**{f"p_{x}": round(float(pdict[x][i]), 4) for x in cxm.FACTORS},
                        **{f"known_{x}": bool(pdict[f"known_{x}"][i]) for x in cxm.FACTORS}})
            for i in range(len(out))]
        return finish(out, self)

    def predict_path(self, data: ClaimData, claim_num: str, cfg: dict, as_of=None) -> dict:
        """Complexity at each snapshot day the claim has reached, as known on that day.
        Closed training claims: out-of-sample for each day they were open. Others: the production
        model at each day up to the claim's current snapshot day."""
        cols = [*cxm.FACTORS, *[f"known_{x}" for x in cxm.FACTORS]]
        ctx = self._context(data, cfg)
        pos = int(np.flatnonzero(ctx.df["ClaimNum"].to_numpy() == claim_num)[0])
        row = ctx.df.loc[pos]
        closed = bool(row["is_closed"])
        has_days = "day" in (self.oof.index.names or [])
        if closed and has_days and claim_num in self.oof.index.get_level_values(0):
            probs = self.oof.xs(claim_num, level="ClaimNum").reset_index()
            out_of_sample = True
        else:
            as_of = data.as_of if as_of is None else as_of
            if closed:
                dtc = row["days_to_close"]
                reached = [d for d in ctx.stages if d == 0 or (pd.notna(dtc) and dtc > d)]
            else:
                current = int(self.snapshot_day(ctx.df.loc[[pos], "Date Of Injury"], as_of)[0])
                reached = [d for d in ctx.stages if d <= current]
            frame = self._frame(ctx, np.array([pos]))
            recs = []
            for d in reached:
                p = self.model.predict(frame, int(d))
                recs.append({"day": int(d), **{c: float(np.asarray(p[c])[0]) for c in cols}})
            probs = pd.DataFrame(recs)
            out_of_sample = False
        probs = probs.sort_values("day").reset_index(drop=True)
        pdict = {c: probs[c].to_numpy(float) for c in cols}
        sub = cxm.subscores(pdict, self.model.reference, probs["day"].to_numpy())
        subdf = pd.DataFrame({f"subscore_{cxm.SLOT[x]}": sub[x] for x in cxm.FACTORS})
        score = weighted(subdf, cfg["weights"])
        rows = []
        for i, d in enumerate(probs["day"]):
            rows.append({
                "day": int(d), "score": float(score[i]),
                "subscores": {cxm.SLOT[x]: float(sub[x][i]) for x in cxm.FACTORS},
                "details": {**{f"p_{x}": round(float(pdict[x][i]), 4) for x in cxm.FACTORS},
                            **{f"known_{x}": bool(pdict[f"known_{x}"][i]) for x in cxm.FACTORS}},
                "out_of_sample": out_of_sample,
            })
        labels = [row.get(f"lab_{x}") for x in cxm.FACTORS]
        actual = (None if any(pd.isna(v) for v in labels)
                  else {x: bool(v) for x, v in zip(cxm.FACTORS, labels)})
        return {"rows": rows, "actual": actual}

    # ------------------------------------------------------------------ persistence
    def save(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        m = self.model
        slim = cxm.ComplexityModel.__new__(cxm.ComplexityModel)
        slim.ctx = slim.fctx = None
        for k in ("topics", "pca", "blocks", "models", "base_rate", "reference"):
            setattr(slim, k, getattr(m, k))
        with open(path / "model.pkl", "wb") as fh:
            pickle.dump({"model": slim, "oof": self.oof}, fh)
        super().save(path)

    @classmethod
    def load(cls, path: Path) -> "RiskFactorEstimator":
        est = cls()
        meta = path / "metadata.json"
        if meta.exists():
            est.report = json.loads(meta.read_text()).get("report", {})
        with open(path / "model.pkl", "rb") as fh:  # our own file, written by save(), local only
            d = pickle.load(fh)
        est.model, est.oof = d["model"], d["oof"]
        return est

    def info(self) -> dict:
        r = self.report
        return {**super().info(),
                "description": "Chance of time loss, heavy medical costs, long duration and escalation (legal, "
                               "rehab, impairment), each from its own model per snapshot day, ranked against "
                               "claims at the same stage and combined with the complexity weights",
                "trained_at": r.get("trained_at")}
