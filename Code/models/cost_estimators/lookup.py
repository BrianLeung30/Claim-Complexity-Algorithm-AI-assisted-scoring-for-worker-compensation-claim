"""Cost model: the lookup tables in models/baseline.py (the original baseline).

Groups claims by Loss Type / Cause / Nature, using the finest group with enough closed claims,
and gives the group's P10 / median / P90 cost with a heuristic confidence. Built in seconds
from the data, so nothing is saved, and inflation changes apply immediately.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from models import baseline

from .base import ClaimData, CostEstimator, finish

INTAKE = ["ClaimNum", "Status", "is_closed", "injury_year", *baseline.KEY_COLS]


class LookupCostEstimator(CostEstimator):
    name = "lookup"
    version = "1"
    supports_live_inflation = True
    needs_training = False

    def __init__(self):
        self._tables = {}

    def _tables_for(self, data: ClaimData, cfg: dict) -> pd.DataFrame:
        key = (id(data), cfg.get("version"), cfg["inflation"], cfg["as_of_year"], cfg["p_low"], cfg["p_high"],
               cfg["min_n"])
        if key not in self._tables:
            self._tables = {key: baseline.build_tables(data.features, cfg)}
        return self._tables[key]

    def fit(self, data: ClaimData, cfg: dict) -> dict:
        tables = self._tables_for(data, cfg)
        self.report = {"groups": int(len(tables)), "holdout": baseline.holdout_check(data.features, cfg)}
        return self.report

    def predict(self, data: ClaimData, claim_nums, cfg, as_of=None) -> pd.DataFrame:
        f = data.features.loc[list(claim_nums)]
        target = f[INTAKE].reset_index(drop=True).copy()
        target["Total Incurred"] = np.nan  # the claim's own outcome is never an input
        s = baseline.score(target, self._tables_for(data, cfg), cfg)
        out = s[["ClaimNum", "cost_low", "cost_median", "cost_high", "cost_confidence", "cost_dollar_year",
                 "group_level", "group_key"]].copy()
        out["cost_mean"] = np.nan  # the tables give no average
        out["snapshot_day"] = np.nan
        return finish(out, self)
