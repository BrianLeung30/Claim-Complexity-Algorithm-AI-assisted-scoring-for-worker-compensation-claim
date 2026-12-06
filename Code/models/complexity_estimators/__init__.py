"""Swappable complexity models.

config/models.yaml picks one (``complexity_model``). Models that need training are trained with
``python cli.py train-complexity-model``, which validates on a held-out injury year and only then
points ``current-<name>.txt`` at the new model (the previous one stays in use otherwise).
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pandas as pd

from models.cost_estimators import DEFAULT_MODELS_CONFIG, ROOT, ModelNotTrained, read_models_config  # noqa: F401

from .base import COMPLEXITY_COLUMNS, OUTPUT_COLUMNS, SLOTS, ClaimData, ComplexityEstimator  # noqa: F401

log = logging.getLogger(__name__)

REGISTRY = {
    "lookup": "models.complexity_estimators.lookup:LookupComplexityEstimator",
    "risk_factors": "models.complexity_estimators.risk_factors:RiskFactorEstimator",
}


def estimator_class(name: str) -> type[ComplexityEstimator]:
    if name not in REGISTRY:
        raise ValueError(f"unknown complexity model {name!r}; known: {sorted(REGISTRY)}")
    mod, cls = REGISTRY[name].split(":")
    return getattr(importlib.import_module(mod), cls)


def selected_name(models_cfg: dict) -> str:
    return (models_cfg.get("complexity_model") or {}).get("value", "lookup")


def artifacts_root(models_cfg: dict) -> Path:
    p = Path((models_cfg.get("complexity_artifacts_dir") or {}).get("value", "data/models/complexity"))
    return p if p.is_absolute() else ROOT / p


def load(name: str, root: Path) -> ComplexityEstimator:
    cls = estimator_class(name)
    if not cls.needs_training:
        return cls()
    pointer = root / f"current-{name}.txt"
    path = root / pointer.read_text().strip() if pointer.exists() else None
    if path is None or not path.exists():
        raise ModelNotTrained(f"complexity model {name!r} has no trained model under {root}; "
                              "run `python cli.py train-complexity-model` first")
    log.info("loading complexity model %s from %s", name, path.name)
    return cls.load(path)


def load_selected(models_config: str | Path = DEFAULT_MODELS_CONFIG) -> ComplexityEstimator:
    cfg = read_models_config(models_config)
    return load(selected_name(cfg), artifacts_root(cfg))


def promotion_failures(report: dict, rules: dict) -> list[str]:
    """Checks a new complexity model must pass on the held-out year before it is used."""
    fails = []
    for f, days in (report.get("by_factor") or {}).items():
        for day, m in days.items():
            if m["n"] < rules["min_claims"] or m["positives"] < rules["min_positives"]:
                continue
            if m["auc"] is not None and m["observed_rate"] < 1 and m["auc"] < rules["min_auc"]:
                fails.append(f"{f} day {day}: AUC {m['auc']:.3f} below {rules['min_auc']}")
            ratio = m["predicted_over_observed"]
            if ratio is not None and not rules["min_calibration"] <= ratio <= rules["max_calibration"]:
                fails.append(f"{f} day {day}: predicted/observed {ratio:.2f} outside "
                             f"{rules['min_calibration']}-{rules['max_calibration']}")
    if not report.get("by_factor"):
        fails.append("no validation results")
    return fails


def train_and_save(data: ClaimData, cfg: dict, models_cfg: dict, name: str | None = None,
                   force: bool = False, estimator: ComplexityEstimator | None = None) -> dict:
    name = name or selected_name(models_cfg)
    est = estimator or estimator_class(name)()
    if not est.needs_training:
        return {"model": name, "saved": None, "promoted": False, "note": "this model needs no training"}
    root = artifacts_root(models_cfg)
    report = est.fit(data, cfg)
    path = root / f"{name}-{pd.Timestamp.now(tz='UTC').strftime('%Y%m%d-%H%M%S')}"
    est.save(path)
    fails = promotion_failures(report, models_cfg["complexity_promotion"])
    promoted = force or not fails
    if promoted:
        (root / f"current-{name}.txt").write_text(path.name)
    return {"model": name, "saved": str(path), "promoted": promoted, "failed_checks": fails, "report": report}


def apply_complexity(scored: pd.DataFrame, cx: pd.DataFrame) -> pd.DataFrame:
    """Replace the complexity columns of baseline.score() output with a complexity model's.
    Cost columns are untouched (the two estimates stay separate)."""
    out = scored.drop(columns=[c for c in COMPLEXITY_COLUMNS if c in scored], errors="ignore").copy()
    return out.join(cx.set_index("ClaimNum")[COMPLEXITY_COLUMNS], on="ClaimNum")
