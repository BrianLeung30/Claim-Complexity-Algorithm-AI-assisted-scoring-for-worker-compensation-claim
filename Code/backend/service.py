"""Scoring service: complexity from models/baseline.py, cost from a swappable cost model.

Complexity: reference tables are built from closed claims in the database with the current
config. The claim being estimated contributes only its intake fields (Loss Type, Loss Cause,
Loss Nature, injury year, status). Its own final cost, closure duration and other outcomes
are never passed to scoring as inputs.

Cost: whichever model config/models.yaml selects (models/cost_estimators), behind one
interface. The two estimates are computed separately and never feed each other.

Where estimates are made:
  - POST /estimate (one claim) runs in the API process, under ``lock``: the models are not
    assumed to be thread-safe, and one claim takes well under a second.
  - A weights Save is recorded at once (save_config); the recalculation of every open and
    reopened claim, batch estimates and over-time paths run in workers (backend/worker.py),
    each with its own ScoringService.
"""
from __future__ import annotations

import threading
from datetime import date
from pathlib import Path
from typing import NamedTuple

import pandas as pd
from sqlalchemy import select
from sqlalchemy.engine import Engine

from backend import config_store
from backend.db import OPEN_STATUSES, Claim, estimate_rows, insert_estimates, utcnow
from models import baseline
from models import complexity_estimators as cxe
from models import cost_estimators as ce

# claims-table column -> baseline feature column
TO_FEATURE = {
    "claim_num": "ClaimNum", "status": "Status", "is_closed": "is_closed",
    "has_financials": "has_financials", "loss_type": "Loss Type", "loss_cause": "Loss Cause",
    "loss_nature": "Loss Nature", "injury_year": "injury_year", "total_incurred": "Total Incurred",
    "medical_paid": "Medical Paid", "indemnity_paid": "Indemnity Paid",
    "days_to_close": "days_to_close", "legal_flag": "legal_flag",
}
INTAKE = ["ClaimNum", "Status", "is_closed", "injury_year", *baseline.KEY_COLS]


class ClaimNotFound(KeyError):
    pass


class Settings(NamedTuple):
    """The saved settings, parsed, and the reference tables built from them. Swapped as one
    value, so no reader pairs one version's settings with another version's tables."""
    raw: dict
    cfg: dict
    tables: pd.DataFrame


class ScoringService:
    def __init__(self, engine: Engine, config_path: str | Path, cost_estimator: ce.CostEstimator | None = None,
                 models_config: str | Path | None = None, clean_dir: str | Path = "data/clean",
                 complexity_estimator: cxe.ComplexityEstimator | None = None):
        self.engine = engine
        self.config_path = Path(config_path)
        self.clean_dir = Path(clean_dir)
        self.cost = cost_estimator or ce.load_selected(models_config or ce.DEFAULT_MODELS_CONFIG)
        self.complexity = complexity_estimator or cxe.load_selected(models_config or ce.DEFAULT_MODELS_CONFIG)
        self._clean_data: ce.ClaimData | None = None
        self._as_of: dict[int, tuple[ce.ClaimData, date]] = {}
        self.lock = threading.Lock()          # model inference and settings changes in this process
        self.reload()

    # ------------------------------------------------------------------ state
    def load_features(self) -> pd.DataFrame:
        cols = [getattr(Claim, c) for c in TO_FEATURE]
        with self.engine.connect() as conn:
            df = pd.DataFrame(conn.execute(select(*cols)).mappings().all(), columns=list(TO_FEATURE))
        df = df.rename(columns=TO_FEATURE)
        for c in ["Total Incurred", "Medical Paid", "Indemnity Paid", "days_to_close"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
        df["injury_year"] = pd.to_numeric(df["injury_year"], errors="coerce").astype("Int64")
        df["legal_flag"] = df["legal_flag"].fillna(False).astype(bool)
        df["is_closed"] = df["is_closed"].astype(bool)
        df["has_financials"] = df["has_financials"].astype(bool)
        for c in baseline.KEY_COLS + ["Status"]:
            df[c] = df[c].astype("string")
        return df.set_index("ClaimNum", drop=False)

    def reload(self) -> None:
        raw = config_store.read_raw(self.config_path)
        cfg = baseline.config_from_dict(raw)
        self.features = self.load_features()
        self.settings = Settings(raw, cfg, baseline.build_tables(self.features, cfg))
        self._db_data = ce.ClaimData(self.features)

    @property
    def raw_config(self) -> dict:
        return self.settings.raw

    @property
    def cfg(self) -> dict:
        return self.settings.cfg

    @property
    def tables(self) -> pd.DataFrame:
        return self.settings.tables

    def sync_config(self) -> Settings:
        """The settings as saved in the file now (workers call this before each job; the API
        process changes them only through save_config). Tables are rebuilt only on a change."""
        raw = config_store.read_raw(self.config_path)
        if raw != self.settings.raw:
            cfg = baseline.config_from_dict(raw)
            self.settings = Settings(raw, cfg, baseline.build_tables(self.features, cfg))
        return self.settings

    def data_for(self, model) -> ce.ClaimData:
        """What a model reads. Models that need the full cleaned data (descriptions and all) get
        it from data/clean, in memory only; the others use the database's claims."""
        if getattr(model, "needs_clean_data", False):
            if self._clean_data is None:
                self._clean_data = ce.ClaimData.from_clean_dir(self.clean_dir)
            return self._clean_data
        return self._db_data

    @property
    def claim_data(self) -> ce.ClaimData:
        """What the cost model reads."""
        return self.data_for(self.cost)

    def as_of(self, model) -> date:
        """The as-of date of the data ``model`` reads (the extract's latest date)."""
        data = self.data_for(model)
        hit = self._as_of.get(id(data))
        if hit is None or hit[0] is not data:
            hit = (data, data.as_of.date())
            self._as_of = {**self._as_of, id(data): hit}
        return hit[1]

    def estimable(self, claim_nums: list[str]) -> list[str]:
        """The claims (in order) that both models can estimate."""
        data, cx_data = self.claim_data, self.data_for(self.complexity)
        return [c for c in claim_nums
                if c in self.features.index and c in data.features.index and c in cx_data.features.index]

    # ------------------------------------------------------------------ scoring
    @staticmethod
    def intake_frame(feats: pd.DataFrame) -> pd.DataFrame:
        """Only intake fields for the claims being estimated; outcomes are blanked."""
        f = feats[INTAKE].reset_index(drop=True).copy()
        f["Total Incurred"] = float("nan")
        return f

    def compute(self, claim_nums: list[str], cfg: dict | None = None,
                tables: pd.DataFrame | None = None) -> pd.DataFrame:
        missing = [c for c in claim_nums if c not in self.features.index]
        if missing:
            raise ClaimNotFound(missing)
        data, cx_data = self.claim_data, self.data_for(self.complexity)
        missing = [c for c in claim_nums if c not in data.features.index or c not in cx_data.features.index]
        if missing:
            raise ClaimNotFound(missing)
        current = self.settings
        cfg = cfg or current.cfg
        target = self.intake_frame(self.features.loc[claim_nums])
        scored = baseline.score(target, current.tables if tables is None else tables, cfg)
        # complexity and cost come from separate models; neither reads the other
        scored = cxe.apply_complexity(scored, self.complexity.predict(cx_data, claim_nums, cfg))
        return ce.apply_cost(scored, self.cost.predict(data, claim_nums, cfg))

    def append(self, scored: pd.DataFrame, weights_version: int, conn=None) -> list[int]:
        rows = estimate_rows(scored, weights_version, utcnow())
        if conn is not None:
            return self._insert(conn, rows)
        with self.engine.begin() as c:
            return self._insert(c, rows)

    @staticmethod
    def _insert(conn, rows: list[dict]) -> list[int]:
        return insert_estimates(conn, rows)         # the ids the database gave the new rows

    def estimate(self, claim_nums: list[str], conn=None) -> list[int]:
        """Estimate now, in this process, with the saved settings (POST /estimate: one claim).
        With ``conn`` the new rows commit with the caller's transaction."""
        with self.lock:
            current = self.settings
            scored = self.compute(claim_nums, current.cfg, current.tables)
            return self.append(scored, current.cfg["version"], conn)

    def open_claims(self) -> list[str]:
        f = self.features
        return f.index[f["Status"].isin(OPEN_STATUSES)].tolist()

    # ------------------------------------------------------------------ config
    def save_config(self, changes: dict, queue) -> tuple[dict, object]:
        """A confirmed weights Save: validate, record the new settings in config/weights.yaml now,
        and queue the recalculation of every open and reopened claim with them (a job that carries
        the settings; ``queue`` is a backend.jobs.JobQueue). A newer Save replaces a recalculation
        that is still queued. Returns (new settings, job). If anything fails, nothing changes."""
        from backend.jobs import RECALCULATE
        with self.lock:
            current = self.settings
            new_rate = changes.get("annual_inflation_rate")
            if (new_rate is not None and not self.cost.supports_live_inflation
                    and float(new_rate) != float(current.cfg["inflation"])):
                raise config_store.ConfigError(
                    f"the {self.cost.name} cost model applies the inflation rate when it is trained; "
                    "change it in config/weights.yaml and run `python cli.py train-cost-model`")
            new_raw = config_store.prepare_update(current.raw, changes)          # 1. validate
            new_cfg = baseline.config_from_dict(new_raw)
            new_tables = baseline.build_tables(self.features, new_cfg)            # 2. for POST /estimate here
            tmp = config_store.write_temp(new_raw, self.config_path)              # 3. stage the file
            replaced = False
            try:
                with self.engine.begin() as conn:                                 # 4. queue the job, then
                    job = queue.enqueue(RECALCULATE, {"settings": new_raw},       #    replace the file, then
                                        weights_version=new_cfg["version"], conn=conn)   # commit
                    config_store.commit_temp(tmp, self.config_path)
                    replaced = True
            except Exception:
                tmp.unlink(missing_ok=True)
                if replaced:      # the file changed but the job was not queued: put the old settings back
                    config_store.commit_temp(config_store.write_temp(current.raw, self.config_path),
                                             self.config_path)
                raise
            self.settings = Settings(new_raw, new_cfg, new_tables)
            return new_raw, job
