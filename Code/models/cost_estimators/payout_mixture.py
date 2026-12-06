"""Cost model: the selected expected-payout model (experiment ``feat_text_lean``).

A three-part LightGBM mixture ($0 / medical only / time loss), one model per snapshot day
(0, 30, 90, 180, 365 days after injury), with description topics and compressed Industry-BERT
inputs. See Documentation/expected_payout_model.md and models/expected-payout-model/.

How each claim is scored:
  * Open (and other not-closed) claims: the production model (trained on every closed claim),
    at the latest snapshot day the claim has reached by the extract's date.
  * Closed claims that were training data: an out-of-sample prediction from a model trained
    without the claim's injury year, as known at intake (day 0). So comparisons of predicted
    and final cost on the dashboard are honest.

Inflation is applied when training (the rate in config/weights.yaml at that time), so a new
rate takes effect at the next retrain.
"""
from __future__ import annotations

import json
import logging
import pickle
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from models import baseline

from .base import ClaimData, CostEstimator, finish

HERE = Path(__file__).resolve().parents[1] / "expected-payout-model"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cost_model as cm  # noqa: E402
import experiments as ex  # noqa: E402
import train as tp  # noqa: E402

log = logging.getLogger(__name__)

MIN_YEAR_CLAIMS = 200     # injury years with fewer closed claims share one out-of-sample group
VALUE_KEYS = ("low", "median", "high", "mean")
PART_KEYS = ("p_zero", "p_medical_only", "p_time_loss")   # chance the claim ends at $0 / medical only / time loss


def details_json(parts: dict) -> str | None:
    """The model's extra outputs as JSON (stored per estimate): the chance of each outcome."""
    vals = {k: round(float(v), 4) for k, v in parts.items() if v is not None and not np.isnan(v)}
    return json.dumps(vals) if vals else None
EMPTY_DIARY = pd.DataFrame({"ClaimNum": pd.Series(dtype="string"), "Diary Name": pd.Series(dtype="string"),
                            "Diary Type": pd.Series(dtype="string"), "Due Date": pd.Series(dtype="datetime64[ns]")})


class PayoutMixtureEstimator(CostEstimator):
    name = "payout_mixture"
    version = "feat_text_lean-1"
    supports_live_inflation = False
    needs_training = True
    needs_clean_data = True

    def __init__(self, embed_fn=None, validation_year: int | None = None, min_year_claims: int = MIN_YEAR_CLAIMS):
        self.embed_fn = embed_fn              # tests pass a fake; otherwise Industry-BERT (cached)
        self.validation_year = validation_year
        self.min_year_claims = min_year_claims
        self.model: cm.CostModel | None = None
        self.oof: pd.DataFrame | None = None  # out-of-sample predictions for closed training claims
        self.ref_widths = np.array([])
        self.report = {}
        self._ctx_cache: dict = {}

    # ------------------------------------------------------------------ data
    def _context(self, data: ClaimData, cfg: dict) -> ex.Context:
        key = (id(data), cfg["inflation"], cfg["as_of_year"])
        if key not in self._ctx_cache:
            args = tp.parse_args([])
            df = tp.prepare(data.features.reset_index(drop=True),
                            data.diary if data.diary is not None else EMPTY_DIARY)
            clean_dir = Path(data.source) if data.source != "memory" else tp.ROOT / "data" / "clean"
            stages = sorted({int(s) for s in args.stages.split(",")} | {0})
            ctx = ex.Context(df=df, y=tp.target(df, cfg), cfg=cfg, stages=stages, args=args,
                             clean_dir=clean_dir, embed_fn=self.embed_fn)
            self._ctx_cache = {key: ctx}
        return self._ctx_cache[key]

    @staticmethod
    def _reference_rows(ctx: ex.Context) -> np.ndarray:
        return baseline.reference_claims(ctx.df).index.to_numpy()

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
        # the second-newest year: the newest has too few long claims closed yet
        year = self.validation_year or (cands[-2] if len(cands) >= 2 else cands[-1])
        tr, te = ref[(years < year).to_numpy()], ref[(years == year).to_numpy()]
        m = cm.CostModel(ctx).fit(tr)
        test = m.fctx.df.loc[te]
        by_day, widths = {}, []
        for day in ctx.stages:
            e = tp.eligible(test, day)
            if not e.any():
                continue
            p = m.predict(test.loc[e], day)
            actual = np.expm1(ctx.y[te[e]])
            mt = tp.cost_metrics(p["low"], p["median"], p["high"], actual, mean=p["mean"])
            by_day[str(day)] = {k: mt.get(k) for k in ("n", "miss_median", "share_inside_range", "bias_ratio",
                                                       "range_width_median", "rank_correlation")}
            by_day[str(day)]["n"] = int(e.sum())
            widths.append(np.log1p(p["high"]) - np.log1p(p["low"]))
        self.ref_widths = np.sort(np.concatenate(widths)) if widths else np.array([])
        return {"validation_year": int(year), "train_claims": int(len(tr)), "test_claims": int(len(te)),
                "by_day": by_day}

    def _out_of_sample(self, ctx: ex.Context, ref: np.ndarray) -> pd.DataFrame:
        """Predictions for every closed training claim at every snapshot day it was open, each from a
        model trained without the claim's injury year. Indexed by (ClaimNum, day)."""
        years = ctx.df.loc[ref, "injury_year"].astype(int)
        counts = years.value_counts()
        group = years.where(years.map(counts) >= self.min_year_claims, -1).to_numpy()  # -1 = small years together
        parts = []
        for g in np.unique(group):
            te, tr = ref[group == g], ref[group != g]
            m = cm.CostModel(ctx).fit(tr)
            test = m.fctx.df.loc[te]
            for day in ctx.stages:
                e = tp.eligible(test, day)
                if not e.any():
                    continue
                p = m.predict(test.loc[e], day)
                parts.append(pd.DataFrame({"ClaimNum": test.loc[e, "ClaimNum"].to_numpy(), "day": int(day),
                                           **{k: p[k] for k in (*VALUE_KEYS, *PART_KEYS)}}))
            log.info("out-of-sample group %s: %d claims", "small years" if g == -1 else g, len(te))
        return pd.concat(parts, ignore_index=True).set_index(["ClaimNum", "day"]).sort_index()

    def fit(self, data: ClaimData, cfg: dict) -> dict:
        t0 = time.time()
        ctx = self._context(data, cfg)
        ref = self._reference_rows(ctx)
        log.info("validating on a held-out injury year...")
        report = self._validate(ctx, ref)
        log.info("out-of-sample predictions for closed claims (one model per injury year)...")
        self.oof = self._out_of_sample(ctx, ref)
        log.info("training the production model on %d closed claims...", len(ref))
        self.model = cm.CostModel(ctx).fit(ref)
        self.report = {**report, "production_train_claims": int(len(ref)), "data_fingerprint": data.fingerprint(),
                       "inflation_rate": cfg["inflation"], "dollar_year": int(cfg["as_of_year"]),
                       "trained_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "training_seconds": round(time.time() - t0, 1)}
        return self.report

    # ------------------------------------------------------------------ prediction
    def snapshot_day(self, injury_dates: pd.Series, as_of: pd.Timestamp) -> np.ndarray:
        """Latest snapshot day each claim has reached by ``as_of`` (0 if unknown or in the future)."""
        age = (as_of - pd.to_datetime(injury_dates, errors="coerce")).dt.days.to_numpy(dtype=float)
        stages = np.array(sorted(self.model.models))
        idx = np.searchsorted(stages, np.nan_to_num(age, nan=0.0), side="right") - 1
        return stages[np.clip(idx, 0, None)]

    def _oof_day0(self) -> pd.DataFrame:
        if "day" not in (self.oof.index.names or []):   # model saved before every-day predictions
            return self.oof
        return self.oof.xs(0, level="day")

    def predict(self, data: ClaimData, claim_nums, cfg, as_of=None) -> pd.DataFrame:
        if self.model is None:
            raise RuntimeError("payout_mixture has not been trained; run `python cli.py train-cost-model`")
        nums = list(claim_nums)
        as_of = data.as_of if as_of is None else as_of
        f = data.features.loc[nums]
        cols = [*VALUE_KEYS, *PART_KEYS]
        vals = pd.DataFrame(np.nan, index=range(len(nums)), columns=cols)
        days = np.zeros(len(nums))
        closed = f["is_closed"].to_numpy(dtype=bool)
        oof0 = self._oof_day0()
        in_oof = closed & f["ClaimNum"].isin(oof0.index).to_numpy()
        if in_oof.any():
            o = oof0.loc[f["ClaimNum"].to_numpy()[in_oof]]
            vals.loc[in_oof, [c for c in cols if c in o]] = o[[c for c in cols if c in o]].to_numpy()
        live = ~in_oof
        if live.any():
            ctx = self._context(data, cfg)
            pos = pd.Series(np.arange(len(ctx.df)), index=ctx.df["ClaimNum"].to_numpy())
            rows = pos.loc[f["ClaimNum"].to_numpy()[live]].to_numpy()
            # closed claims that were not training data are scored as known at intake
            live_days = np.where(closed[live], 0, self.snapshot_day(ctx.df.loc[rows, "Date Of Injury"], as_of))
            frame = self._frame(ctx, rows)
            idx = np.flatnonzero(live)
            for day in np.unique(live_days):
                sel = live_days == day
                p = self.model.predict(frame.iloc[np.flatnonzero(sel)], int(day))
                vals.loc[idx[sel], cols] = np.column_stack([p[k] for k in cols])
                days[idx[sel]] = day
        out = pd.DataFrame({"ClaimNum": nums, "cost_low": vals["low"], "cost_median": vals["median"],
                            "cost_high": vals["high"], "cost_mean": vals["mean"], "snapshot_day": days})
        out["cost_details"] = [details_json(r) for r in vals[list(PART_KEYS)].to_dict("records")]
        out["cost_confidence"] = np.nan  # no validated confidence measure yet (FR-6 open)
        out["cost_dollar_year"] = self.report.get("dollar_year", cfg["as_of_year"])
        return finish(out, self)

    def predict_path(self, data: ClaimData, claim_num: str, cfg: dict, as_of=None) -> pd.DataFrame:
        """The estimate at each snapshot day the claim has reached, as known on that day.
        Closed training claims: out-of-sample predictions for each day they were still open.
        Other claims: the production model at each day up to the claim's current snapshot day."""
        cols = [*VALUE_KEYS, *PART_KEYS]
        f = data.features.loc[claim_num]
        closed = bool(f["is_closed"])
        has_days = "day" in (self.oof.index.names or [])
        if closed and has_days and claim_num in self.oof.index.get_level_values(0):
            o = self.oof.xs(claim_num, level="ClaimNum").reset_index()
            rows = o[["day", *cols]]
            out_of_sample = True
        else:
            as_of = data.as_of if as_of is None else as_of
            ctx = self._context(data, cfg)
            pos = int(np.flatnonzero(ctx.df["ClaimNum"].to_numpy() == claim_num)[0])
            if closed:  # closed but not training data: every day it was still open, as known then
                dtc = ctx.df.loc[pos, "days_to_close"]
                reached = [d for d in ctx.stages if d == 0 or (pd.notna(dtc) and dtc > d)]
            else:
                current = int(self.snapshot_day(ctx.df.loc[[pos], "Date Of Injury"], as_of)[0])
                reached = [d for d in ctx.stages if d <= current]
            frame = self._frame(ctx, np.array([pos]))
            recs = []
            for d in reached:
                p = self.model.predict(frame, int(d))
                recs.append({"day": int(d), **{k: float(p[k][0]) for k in cols}})
            rows = pd.DataFrame(recs)
            out_of_sample = False
        rows = rows.sort_values("day").reset_index(drop=True)
        rows["details"] = [json.loads(details_json(r)) for r in rows[list(PART_KEYS)].to_dict("records")]
        rows["out_of_sample"] = out_of_sample
        return rows[["day", *VALUE_KEYS, "details", "out_of_sample"]]

    # ------------------------------------------------------------------ persistence
    def save(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        m = self.model
        slim = cm.CostModel.__new__(cm.CostModel)
        slim.ctx, slim.fctx, slim.encoder = None, None, None
        slim.topics, slim.pca, slim.blocks, slim.train_categories = m.topics, m.pca, m.blocks, m.train_categories
        q = SimpleNamespace(quantiles=list(m.ctx.quantiles))
        slim.models = {}
        for day, mix in m.models.items():
            mix_copy = pickle.loads(pickle.dumps({k: v for k, v in mix.__dict__.items() if k != "ctx"}))
            new = ex._LGBMMixture.__new__(ex._LGBMMixture)
            new.__dict__.update(mix_copy)
            new.ctx = q
            slim.models[day] = new
        with open(path / "model.pkl", "wb") as fh:
            pickle.dump({"model": slim, "oof": self.oof, "ref_widths": self.ref_widths}, fh)
        super().save(path)

    @classmethod
    def load(cls, path: Path) -> "PayoutMixtureEstimator":
        est = cls()
        meta = path / "metadata.json"
        if meta.exists():
            est.report = __import__("json").loads(meta.read_text()).get("report", {})
        with open(path / "model.pkl", "rb") as fh:  # our own file, written by save(), local only
            d = pickle.load(fh)
        est.model, est.oof, est.ref_widths = d["model"], d["oof"], d["ref_widths"]
        return est

    def info(self) -> dict:
        r = self.report
        return {**super().info(), "description": "Three-part LightGBM mixture ($0 / medical only / time loss) "
                "with description topics and compressed Industry-BERT, one model per snapshot day",
                "dollar_year": r.get("dollar_year"), "trained_at": r.get("trained_at")}
