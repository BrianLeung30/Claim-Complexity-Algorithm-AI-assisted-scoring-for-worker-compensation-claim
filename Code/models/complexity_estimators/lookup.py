"""Complexity model: the lookup tables in models/baseline.py (the original baseline).

Each sub-score is the claim's intake group (Loss Type / Cause / Nature) ranked against other
groups on duration, medical intensity, time loss and legal involvement.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from models import baseline

from .base import ClaimData, ComplexityEstimator, finish

INTAKE = ["ClaimNum", "Status", "is_closed", "injury_year", *baseline.KEY_COLS]


class LookupComplexityEstimator(ComplexityEstimator):
    name = "lookup"
    version = "1"
    slot_labels = {"duration": "Duration", "medical_intensity": "Medical intensity", "time_loss": "Time loss",
                   "legal": "Legal"}

    def __init__(self):
        self._tables = {}

    def _tables_for(self, data: ClaimData, cfg: dict) -> pd.DataFrame:
        key = (id(data), cfg["inflation"], cfg["as_of_year"], cfg["p_low"], cfg["p_high"], cfg["min_n"])
        if key not in self._tables:
            self._tables = {key: baseline.build_tables(data.features, cfg)}
        return self._tables[key]

    def fit(self, data: ClaimData, cfg: dict) -> dict:
        self.report = {"groups": int(len(self._tables_for(data, cfg)))}
        return self.report

    def predict(self, data: ClaimData, claim_nums, cfg, as_of=None) -> pd.DataFrame:
        target = data.features.loc[list(claim_nums), INTAKE].reset_index(drop=True).copy()
        target["Total Incurred"] = np.nan  # the claim's own outcome is never an input
        s = baseline.score(target, self._tables_for(data, cfg), cfg)
        cols = ["ClaimNum", "complexity_score", "subscore_duration", "subscore_medical_intensity",
                "subscore_time_loss", "subscore_legal", "reason_1", "reason_2", "reason_3"]
        return finish(s[cols], self)
