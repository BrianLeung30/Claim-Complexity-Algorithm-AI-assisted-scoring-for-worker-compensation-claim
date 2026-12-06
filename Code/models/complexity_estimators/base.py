"""The interface every complexity model implements.

A complexity model gives each claim a 0-100 complexity score made of four sub-scores, which fill
the slots the dashboard, the weights editor and the database use (duration, medical_intensity,
time_loss, legal), plus up to three reasons. The overall score is always the weighted average of
the sub-scores with the weights in config/weights.yaml, so weight previews on the dashboard stay
exact. It never reads the cost estimate (the two are kept separate).

To add a model: subclass ComplexityEstimator, implement fit / predict (and save / load if it
stores anything), and register it in models/complexity_estimators/__init__.py.
"""
from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path

import numpy as np
import pandas as pd

from models.cost_estimators.base import ClaimData  # noqa: F401  (shared data container)

SLOTS = ("duration", "medical_intensity", "time_loss", "legal")
OUTPUT_COLUMNS = [
    "ClaimNum", "complexity_score", *[f"subscore_{s}" for s in SLOTS], "reason_1", "reason_2", "reason_3",
    "complexity_model", "complexity_model_version", "complexity_snapshot_day", "complexity_details",
]
COMPLEXITY_COLUMNS = OUTPUT_COLUMNS[1:]


class ComplexityEstimator(ABC):
    name: str = "base"
    version: str = "0"
    needs_training: bool = False
    needs_clean_data: bool = False
    # what each sub-score slot means for this model (shown on the dashboard and weights editor)
    slot_labels: dict[str, str] = {}
    report: dict = {}

    @abstractmethod
    def fit(self, data: ClaimData, cfg: dict) -> dict:
        """Train on closed claims; return validation measures (summary numbers only)."""

    @abstractmethod
    def predict(self, data: ClaimData, claim_nums: list[str], cfg: dict,
                as_of: pd.Timestamp | None = None) -> pd.DataFrame:
        """One row per claim with OUTPUT_COLUMNS, using only what was known when it is scored
        and never the claim's own outcome. complexity_score = weighted average of the sub-scores
        with cfg["weights"]."""

    def predict_path(self, data: ClaimData, claim_num: str, cfg: dict,
                     as_of: pd.Timestamp | None = None) -> dict | None:
        """Optional: the claim's complexity at each snapshot day it has reached, as known on that
        day. Returns {"rows": [{day, score, subscores {slot: 0-100}, details, out_of_sample}],
        "actual": {factor: bool} for closed claims or None}. Models whose estimate does not change
        over a claim's life return None."""
        return None

    def save(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        (path / "metadata.json").write_text(json.dumps(self.metadata(), indent=2))

    @classmethod
    def load(cls, path: Path) -> "ComplexityEstimator":
        est = cls()
        meta = path / "metadata.json"
        if meta.exists():
            est.report = json.loads(meta.read_text()).get("report", {})
        return est

    def metadata(self) -> dict:
        return {"name": self.name, "version": self.version, "slot_labels": self.slot_labels, "report": self.report}

    def info(self) -> dict:
        return self.metadata()


def weighted(sub: pd.DataFrame, weights: dict) -> np.ndarray:
    """The overall score: the same formula the dashboard uses, sum(w * s) / sum(w), 0-100."""
    total = sum(float(weights[s]) for s in SLOTS)
    if total <= 0:
        raise ValueError("complexity weights must sum to a positive number")
    return np.clip(sum(float(weights[s]) * sub[f"subscore_{s}"].to_numpy(float) for s in SLOTS) / total, 0, 100)


def finish(out: pd.DataFrame, est: ComplexityEstimator) -> pd.DataFrame:
    out = out.copy()
    for c in OUTPUT_COLUMNS:
        if c not in out:
            out[c] = None if c.startswith(("reason_", "complexity_details")) else np.nan
    out["complexity_model"], out["complexity_model_version"] = est.name, est.version
    scores = out[["complexity_score", *[f"subscore_{s}" for s in SLOTS]]]
    if not scores.stack().between(-1e-6, 100 + 1e-6).all():
        raise ValueError(f"{est.name}: complexity scores outside 0-100")
    return out[OUTPUT_COLUMNS].reset_index(drop=True)
