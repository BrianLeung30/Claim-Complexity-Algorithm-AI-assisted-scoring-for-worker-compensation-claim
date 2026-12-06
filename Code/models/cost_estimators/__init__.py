"""Swappable cost models.

Which model the backend uses is set in config/models.yaml (``cost_model``). Models that need
training are trained with ``python cli.py train-cost-model``, which validates the new model on a
held-out injury year and only then points ``current-<name>.txt`` at it. A failed check leaves
the previous model in use.

Adding a model: write a CostEstimator subclass (see base.py) and add it to REGISTRY.
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pandas as pd
import yaml

from .base import COST_COLUMNS, OUTPUT_COLUMNS, ClaimData, CostEstimator  # noqa: F401

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODELS_CONFIG = ROOT / "config" / "models.yaml"

# name -> "module:Class" (imported only when used, so the heavy ML imports stay optional)
REGISTRY = {
    "lookup": "models.cost_estimators.lookup:LookupCostEstimator",
    "payout_mixture": "models.cost_estimators.payout_mixture:PayoutMixtureEstimator",
}


class ModelNotTrained(RuntimeError):
    pass


def estimator_class(name: str) -> type[CostEstimator]:
    if name not in REGISTRY:
        raise ValueError(f"unknown cost model {name!r}; known: {sorted(REGISTRY)}")
    mod, cls = REGISTRY[name].split(":")
    return getattr(importlib.import_module(mod), cls)


def read_models_config(path: str | Path = DEFAULT_MODELS_CONFIG) -> dict:
    return yaml.safe_load(Path(path).read_text())


def selected_name(models_cfg: dict) -> str:
    return models_cfg["cost_model"]["value"]


def artifacts_root(models_cfg: dict) -> Path:
    p = Path(models_cfg["artifacts_dir"]["value"])
    return p if p.is_absolute() else ROOT / p


def current_path(root: Path, name: str) -> Path | None:
    pointer = root / f"current-{name}.txt"
    if not pointer.exists():
        return None
    path = root / pointer.read_text().strip()
    return path if path.exists() else None


def load(name: str, root: Path) -> CostEstimator:
    cls = estimator_class(name)
    if not cls.needs_training:
        return cls()
    path = current_path(root, name)
    if path is None:
        raise ModelNotTrained(f"cost model {name!r} has no trained model under {root}; "
                              "run `python cli.py train-cost-model` first")
    log.info("loading cost model %s from %s", name, path.name)
    return cls.load(path)


def load_selected(models_config: str | Path = DEFAULT_MODELS_CONFIG) -> CostEstimator:
    cfg = read_models_config(models_config)
    return load(selected_name(cfg), artifacts_root(cfg))


def promotion_failures(report: dict, rules: dict) -> list[str]:
    """Checks a newly trained model must pass before it replaces the current one."""
    fails = []
    min_n = rules.get("min_claims_per_day", 100)
    for day, m in (report.get("by_day") or {}).items():
        if (m.get("n") or 0) < min_n:
            continue
        cov, bias, miss = m.get("share_inside_range"), m.get("bias_ratio"), m.get("miss_median")
        if cov is None or not rules["min_share_inside_range"] <= cov <= rules["max_share_inside_range"]:
            fails.append(f"day {day}: share inside range {cov} outside "
                         f"{rules['min_share_inside_range']}-{rules['max_share_inside_range']}")
        if bias is None or not rules["min_bias_ratio"] <= bias <= rules["max_bias_ratio"]:
            fails.append(f"day {day}: bias {bias} outside {rules['min_bias_ratio']}-{rules['max_bias_ratio']}")
        if miss is None or miss > rules["max_miss_median"]:
            fails.append(f"day {day}: typical miss {miss} above {rules['max_miss_median']}")
    if not report.get("by_day") and rules.get("require_validation", True):
        fails.append("no validation results")
    return fails


def train_and_save(data: ClaimData, cfg: dict, models_cfg: dict, name: str | None = None,
                   force: bool = False, estimator: CostEstimator | None = None) -> dict:
    """Train, validate, save, and promote if the checks pass (or ``force``). Returns a summary."""
    name = name or selected_name(models_cfg)
    est = estimator or estimator_class(name)()
    root = artifacts_root(models_cfg)
    if not est.needs_training:
        return {"model": name, "saved": None, "promoted": False, "note": "this model needs no training"}
    report = est.fit(data, cfg)
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%d-%H%M%S")
    path = root / f"{name}-{stamp}"
    est.save(path)
    fails = promotion_failures(report, models_cfg["promotion"])
    promoted = force or not fails
    if promoted:
        (root / f"current-{name}.txt").write_text(path.name)
    return {"model": name, "saved": str(path), "promoted": promoted, "failed_checks": fails, "report": report}


def apply_cost(scored: pd.DataFrame, cost: pd.DataFrame) -> pd.DataFrame:
    """Replace the cost columns of baseline.score() output with a cost model's predictions.
    Complexity columns are untouched (the two estimates stay separate)."""
    out = scored.drop(columns=[c for c in COST_COLUMNS if c in scored], errors="ignore").copy()
    c = cost.set_index("ClaimNum")[COST_COLUMNS]
    return out.join(c, on="ClaimNum")
