"""The interface every cost model implements, and the data it receives.

A cost model turns claims into a cost estimate: low / median / high (the 10th-90th percentile
range), an average (expected) cost, and optionally a 0-100 confidence (left empty when a model
has no validated measure; the dashboard does not show it). It never produces or reads the
complexity score: the two estimates are kept separate.

To add a model: subclass CostEstimator, implement fit / predict (and save / load if it has
anything to store), and register it in models/cost_estimators/__init__.py. The backend only
talks to this interface, so nothing else changes.
"""
from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

# Columns every predict() returns, in this order. Optional ones may be NaN / None.
OUTPUT_COLUMNS = [
    "ClaimNum", "cost_low", "cost_median", "cost_high", "cost_mean", "cost_confidence",
    "cost_dollar_year", "snapshot_day", "group_level", "group_key", "cost_model", "cost_model_version",
    "cost_details",
]
# cost_details: optional JSON text with any extra numbers a model gives (e.g. the chance of each
# outcome). Stored and passed through as-is, so a new model can add outputs without schema changes.
# Known keys the dashboard labels: p_zero, p_medical_only, p_time_loss.
COST_COLUMNS = OUTPUT_COLUMNS[1:]
DATE_COLUMNS = ("Status Date", "Entry Date", "Closure Date", "Date Of Injury", "FROI Received Date")


@dataclass
class ClaimData:
    """Everything a cost model may read about the claims: the cleaned feature table (one row per
    claim, indexed by ClaimNum) and, when available, the diary task table. It holds the full
    cleaned data, including descriptions, so it stays in memory on this machine; only predictions
    leave it (see predict)."""
    features: pd.DataFrame
    diary: pd.DataFrame | None = None
    source: str = "memory"
    _cache: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        f = self.features
        if "ClaimNum" not in f:
            raise ValueError("features need a ClaimNum column")
        if not f["ClaimNum"].is_unique:
            raise ValueError("features must have one row per ClaimNum")
        self.features = f.set_index("ClaimNum", drop=False) if f.index.name != "ClaimNum" else f

    @classmethod
    def from_clean_dir(cls, clean_dir: str | Path) -> "ClaimData":
        d = Path(clean_dir)
        diary = d / "diary_tasks.parquet"
        return cls(pd.read_parquet(d / "features.parquet"),
                   pd.read_parquet(diary) if diary.exists() else None, source=str(d))

    @property
    def as_of(self) -> pd.Timestamp:
        """The extract's own 'today': the latest date recorded anywhere in it. Open claims are
        aged against this, not the calendar date, so a stale extract doesn't age every claim."""
        dates = [pd.to_datetime(self.features[c], errors="coerce").max()
                 for c in DATE_COLUMNS if c in self.features]
        dates = [d for d in dates if pd.notna(d)]
        return max(dates) if dates else pd.Timestamp.today().normalize()

    def fingerprint(self) -> str:
        """Short hash of which claims and which outcomes are present (for model provenance)."""
        import hashlib
        f = self.features
        cols = [c for c in ("ClaimNum", "Status", "Total Incurred", "days_to_close") if c in f]
        h = pd.util.hash_pandas_object(f[cols].reset_index(drop=True), index=False).to_numpy()
        return hashlib.sha256(h.tobytes()).hexdigest()[:16]


class CostEstimator(ABC):
    """A swappable cost model."""
    name: str = "base"
    version: str = "0"
    # True if a change of the inflation rate in config/weights.yaml applies immediately (no retrain)
    supports_live_inflation: bool = False
    # True if the model must be trained (fit) and saved before the backend can use it
    needs_training: bool = False
    # True if the model reads the full cleaned data (data/clean), not just the database's claims
    needs_clean_data: bool = False
    # how this model's results were validated; filled in by fit() or load()
    report: dict = {}

    @abstractmethod
    def fit(self, data: ClaimData, cfg: dict) -> dict:
        """Train on the closed claims in ``data``. Returns a report with validation measures
        (summary numbers only)."""

    @abstractmethod
    def predict(self, data: ClaimData, claim_nums: list[str], cfg: dict,
                as_of: pd.Timestamp | None = None) -> pd.DataFrame:
        """One row per requested claim, with OUTPUT_COLUMNS. Must use only what was known about
        each claim at the time it is scored, never the claim's own final cost or closure."""

    def predict_path(self, data: ClaimData, claim_num: str, cfg: dict,
                     as_of: pd.Timestamp | None = None) -> pd.DataFrame | None:
        """Optional: the claim's cost estimate at each snapshot day it has reached, as known on that
        day. Columns: day, low, median, high, mean, details (dict), out_of_sample.
        Models whose estimate does not change over a claim's life return None."""
        return None

    def save(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        (path / "metadata.json").write_text(json.dumps(self.metadata(), indent=2))

    @classmethod
    def load(cls, path: Path) -> "CostEstimator":
        est = cls()
        meta = path / "metadata.json"
        if meta.exists():
            est.report = json.loads(meta.read_text()).get("report", {})
        return est

    def metadata(self) -> dict:
        return {"name": self.name, "version": self.version,
                "supports_live_inflation": self.supports_live_inflation, "report": self.report}

    def info(self) -> dict:
        """What the dashboard shows about the model (no data)."""
        return self.metadata()


def finish(out: pd.DataFrame, est: CostEstimator) -> pd.DataFrame:
    """Fill optional columns, stamp the model, order columns, and check the range is ordered."""
    out = out.copy()
    for c in OUTPUT_COLUMNS:
        if c not in out:
            out[c] = None if c in ("group_level", "group_key", "cost_details") else np.nan
    out["cost_model"], out["cost_model_version"] = est.name, est.version
    bad = ~((out["cost_low"] <= out["cost_median"] + 1e-6) & (out["cost_median"] <= out["cost_high"] + 1e-6))
    if bad.any():
        raise ValueError(f"{est.name}: {int(bad.sum())} predictions have low > median or median > high")
    return out[OUTPUT_COLUMNS].reset_index(drop=True)
