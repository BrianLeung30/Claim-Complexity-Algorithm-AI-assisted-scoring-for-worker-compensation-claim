"""The selected expected-payout (cost) model, as one reusable object.

Same configuration as experiment ``feat_text_lean`` in experiments.py (see
Documentation/expected_payout_model.md):
  * one model per snapshot day (0, 30, 90, 180, 365), each trained on claims still open that day;
  * each is a three-part LightGBM mixture: $0 / medical only / time loss;
  * inputs follow the day-by-day reveal, plus 20 topic numbers and 16 compressed Industry-BERT
    numbers from the description; insured, claim type and legal are left out.

Unlike the experiment harness, a fitted CostModel keeps its fitted text transforms, so it can
also score a claim that is not in the data (for example one typed into the demo).
"""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import experiments as ex  # noqa: E402
import train as tp  # noqa: E402

DROP = ("insured", "claim_type", "legal")
TOPICS_K, BERT_K = 20, 16
COMPONENTS = "zero_time_loss"
PART_NAMES = ("zero", "medical_only", "time_loss")


class CostModel:
    def __init__(self, ctx: ex.Context):
        self.ctx = ctx
        self.encoder = None  # loaded only when a new description must be embedded

    # ------------------------------------------------------------------ fitting
    def fit(self, train_rows: np.ndarray) -> "CostModel":
        ctx, a = self.ctx, self.ctx.args
        texts = ctx.df["text"].fillna("").tolist()
        self.topics = ex.fit_topics(texts, train_rows, TOPICS_K)
        self.pca = ex.fit_pca(ctx.emb, train_rows, BERT_K)
        extra = self.text_columns(texts, ctx.emb)
        extra.index = ctx.df.index
        self.fctx = dataclasses.replace(ctx, df=pd.concat([ctx.df, extra], axis=1))
        self.blocks = [b for b in ex.TREE_BLOCKS if b.name not in DROP] + ex._numeric_blocks(extra.columns)
        self.train_categories = {b.source: sorted(ctx.df.loc[train_rows, b.source].dropna().astype(str).unique())
                                 for b in self.blocks if b.kind == "categorical"}
        trn, val = ex._val_split(train_rows, a.val_frac, a.seed)
        rng = np.random.default_rng(a.seed)
        self.models = {}
        for day in ctx.stages:
            Xtr, ytr, wtr, rtr = ex.tree_rows(self.fctx, trn, [day], 0.0, rng, "claim", self.blocks)
            Xva, yva, wva, rva = ex.tree_rows(self.fctx, val, [day], 0.0, rng, "claim", self.blocks)
            self.models[day] = ex._LGBMMixture(self.fctx, a.seed, COMPONENTS).fit(
                Xtr.drop(columns="snapshot_day"), ytr, wtr, Xva.drop(columns="snapshot_day"), yva, wva,
                rtr=rtr, rva=rva)
        return self

    def text_columns(self, texts: list[str], embeddings: np.ndarray) -> pd.DataFrame:
        """Topic and compressed-BERT numbers for each text (NaN for an empty text)."""
        T = self.topics.transform(texts)
        B = self.pca.transform(embeddings)
        B[np.array([not t for t in texts])] = np.nan
        cols = {f"topic_{j:02d}": T[:, j] for j in range(T.shape[1])}
        cols.update({f"bert_{j:02d}": B[:, j] for j in range(B.shape[1])})
        return pd.DataFrame(cols)

    # ------------------------------------------------------------------ prediction
    def predict(self, frame: pd.DataFrame, day: int) -> dict[str, np.ndarray]:
        """Predictions for every row of ``frame`` as known ``day`` days after injury.

        ``frame`` needs the source columns of the model's inputs plus the text columns (rows of
        ``self.fctx.df`` have them; use ``new_claim_frame`` for a new claim).
        Returns low / median / high / mean (dollars) and the probability of each part.
        """
        X = ex.tree_frame(frame, day, self.blocks).drop(columns="snapshot_day")
        m = self.models[day]
        P, mean = m.predict(X)
        parts = m.part_probabilities(X)
        out = {"low": P[:, 0], "median": P[:, 1], "high": P[:, 2], "mean": mean}
        out.update({f"p_{n}": parts[:, k] for k, n in enumerate(PART_NAMES)})
        return out

    def embed(self, texts: list[str]) -> np.ndarray:
        fn = self.ctx.embed_fn
        if fn is None:
            if self.encoder is None:
                a = self.ctx.args
                tok, model = tp.load_encoder(a.model_id, a.revision)
                self.encoder = (tok, model, tp.pick_device(a.device))
            tok, model, device = self.encoder
            a = self.ctx.args
            return tp.encode_texts(model, tok, texts, a.max_length, a.embed_batch_size, device)
        return np.asarray(fn(texts), dtype=np.float32)

    def new_claim_frame(self, claim: dict) -> pd.DataFrame:
        """One-row frame for a claim typed in by hand. Keys (all optional except the injury date):
        injury_date (YYYY-MM-DD), loss_cause, loss_nature, division, tier2, loss_type,
        time_loss (0/1), reporting_lag_days, entry_lag_days, tenure_days, prior_claims,
        loss_agent, description."""
        doi = pd.to_datetime(claim.get("injury_date"), errors="coerce")
        if pd.isna(doi):
            raise ValueError("injury_date must be a date (YYYY-MM-DD)")

        def num(key):
            v = claim.get(key)
            return float(v) if v not in (None, "") else np.nan

        def cat(key):
            v = claim.get(key)
            return v if v not in (None, "") else pd.NA

        agent = (claim.get("loss_agent") or "").strip()
        desc = (claim.get("description") or "").strip()
        text = (f"Loss agent: {agent}. " if agent else "") + desc
        text = text.strip()
        row = {
            "Loss Cause": cat("loss_cause"), "Loss Nature": cat("loss_nature"),
            "Insured Division": cat("division"), "Tier 2": cat("tier2"), "Loss Type": cat("loss_type"),
            "time_loss": num("time_loss"), "reporting_lag_days": num("reporting_lag_days"),
            "entry_lag_days": num("entry_lag_days"), "tenure_at_injury_days": num("tenure_days"),
            "prior_claims": num("prior_claims") if claim.get("prior_claims") not in (None, "") else 0.0,
            "injury_year": float(doi.year), "Date Of Injury": doi, "text": text,
        }
        frame = pd.DataFrame([row])
        for c in ("Loss Cause", "Loss Nature", "Insured Division", "Tier 2", "Loss Type"):
            frame[c] = frame[c].astype("string")
        E = self.embed([text]) if text else np.zeros((1, self.pca.mean.shape[0]), dtype=np.float32)
        return pd.concat([frame, self.text_columns([text], E)], axis=1)
