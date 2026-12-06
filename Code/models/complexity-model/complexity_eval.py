"""Evaluate the complexity model the same way as the cost model: train on claims injured before
year Y, test on closed claims injured in Y (Y = 2023, 2024, 2025), at each snapshot day.

Writes data/experiments/complexity/metrics.json and prints summary numbers only (no rows, no text).

    .venv/Scripts/python models/complexity-model/complexity_eval.py

Measures, per factor and day (test claims still open that day, all folds pooled):
  * auc           ranking: chance a claim that had the outcome scores above one that did not
  * brier         mean squared error of the chance (lower is better)
  * predicted / observed  calibration: mean chance vs share that happened (1.00 is ideal)
  * ece           expected calibration error over 10 equal-size groups
Then, for the overall score at intake: how well it ranks claims by how many complex outcomes they
actually had (realized complexity), against the current lookup-table score; calibration spread
across loss-cause and employer groups (no group names printed); and the correlation with diary
task counts (reported only: touch points are never inputs).
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import complexity_model as cxm  # noqa: E402
import experiments as ex  # noqa: E402
import train as tp  # noqa: E402
from models import baseline  # noqa: E402

log = logging.getLogger("complexity_eval")
TEST_YEARS = (2023, 2024, 2025)
EQUAL = {"duration": 1, "medical_intensity": 1, "time_loss": 1, "legal": 1}
BASELINE_SLOT = {"time_loss": "subscore_time_loss", "heavy_medical": "subscore_medical_intensity",
                 "long_duration": "subscore_duration", "escalation": "subscore_legal"}


def auc(score: np.ndarray, y: np.ndarray) -> float | None:
    y = np.asarray(y, bool)
    n1, n0 = int(y.sum()), int((~y).sum())
    if n1 == 0 or n0 == 0:
        return None
    r = pd.Series(score).rank().to_numpy()
    return float((r[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def calib(p: np.ndarray, y: np.ndarray, bins: int = 10) -> dict:
    p, y = np.asarray(p, float), np.asarray(y, float)
    order = np.argsort(p, kind="stable")
    ece = 0.0
    for chunk in np.array_split(order, bins):
        if len(chunk):
            ece += len(chunk) / len(p) * abs(p[chunk].mean() - y[chunk].mean())
    return {"n": int(len(p)), "positives": int(y.sum()), "observed_rate": float(y.mean()),
            "mean_predicted": float(p.mean()),
            "predicted_over_observed": float(p.mean() / y.mean()) if y.mean() > 0 else None,
            "brier": float(np.mean((p - y) ** 2)), "ece": float(ece), "auc": auc(p, y)}


def load(clean_dir: Path, config: Path, embed_fn=None) -> ex.Context:
    ctx = ex.load_context(clean_dir, config, embed_fn=embed_fn)
    diary = pd.read_parquet(clean_dir / "diary_tasks.parquet")
    return dataclasses_replace(ctx, df=cxm.add_labels(ctx.df, diary)), diary


def dataclasses_replace(ctx, **kw):
    import dataclasses
    return dataclasses.replace(ctx, **kw)


def run(ctx: ex.Context, diary: pd.DataFrame, test_years=TEST_YEARS) -> dict:
    pooled: dict = {}       # (factor, day) -> list of (p, y, model_only_p)
    intake = []             # per test claim at day 0: probabilities, sub-scores, baseline, realized
    for year, tr, te in ex.folds(ctx.df, test_years):
        log.info("fold %d: training on %d claims", year, len(tr))
        m = cxm.ComplexityModel(ctx).fit(tr)
        test = m.fctx.df.loc[te]
        for day in ctx.stages:
            e = tp.eligible(test, day)
            if not e.any():
                continue
            frame = test.loc[e]
            p = m.predict(frame, day)
            X = ex.tree_frame(frame, day, m.blocks).drop(columns="snapshot_day")
            raw = m._predict_models(X, day)
            for f in cxm.FACTORS:
                y = frame[f"lab_{f}"].to_numpy()
                ok = ~np.isnan(y)
                pooled.setdefault((f, day), []).append((p[f][ok], y[ok], raw[f][ok], np.full(ok.sum(), year)))
            if day in (0, 30):
                sub = cxm.subscores(p, m.reference, day)
                cfg = {**ctx.cfg, "weights": EQUAL}
                target = frame.reset_index(drop=True).assign(**{"Total Incurred": np.nan})
                train_df = ctx.df.loc[tr]
                if day == 0:  # fair: Loss Type is not known at intake, so the tables can't use it
                    train_df = train_df.assign(**{"Loss Type": pd.NA})
                    target = target.assign(**{"Loss Type": pd.NA})
                base = baseline.score(target, baseline.build_tables(train_df, cfg), cfg)
                d = pd.DataFrame({"ClaimNum": frame["ClaimNum"].to_numpy(), "fold": year, "day": day,
                                  "overall": cxm.overall(sub, EQUAL), "baseline_overall": base["complexity_score"].to_numpy(),
                                  "loss_cause": frame["Loss Cause"].astype("string").to_numpy(),
                                  "employer": frame["Insured Name"].astype("string").to_numpy()})
                for f in cxm.FACTORS:
                    d[f"p_{f}"], d[f"sub_{f}"], d[f"lab_{f}"] = p[f], sub[f], frame[f"lab_{f}"].to_numpy()
                    d[f"base_{f}"] = base[BASELINE_SLOT[f]].to_numpy()
                intake.append(d)

    out: dict = {"test_years": list(test_years), "factors": {}}
    for (f, day), parts in sorted(pooled.items(), key=lambda kv: (cxm.FACTORS.index(kv[0][0]), kv[0][1])):
        p = np.concatenate([a for a, *_ in parts]); y = np.concatenate([b for _, b, *_ in parts])
        raw = np.concatenate([c for *_, c, _ in parts]); yr = np.concatenate([d for *_, d in parts])
        r = calib(p, y)
        r["auc_model_only"] = auc(raw, y)            # without the already-settled overrides
        r["auc_by_fold"] = {str(k): auc(p[yr == k], y[yr == k]) for k in np.unique(yr)}
        out["factors"].setdefault(f, {})[str(day)] = r

    allrows = pd.concat(intake, ignore_index=True).dropna(subset=[f"lab_{f}" for f in cxm.FACTORS])
    out["vs_lookup"], out["realized"] = {}, {}
    for day, d in allrows.groupby("day"):
        # time loss is recorded from day 30, so at day 30 compare the factors still predicted
        realized = sum(d[f"lab_{f}"] for f in cxm.FACTORS)
        out["vs_lookup"][str(day)] = {f: {"model_auc": auc(d[f"p_{f}"].to_numpy(), d[f"lab_{f}"].to_numpy()),
                                          "lookup_auc": auc(d[f"base_{f}"].to_numpy(), d[f"lab_{f}"].to_numpy())}
                                      for f in cxm.FACTORS}
        out["realized"][str(day)] = {
            "n": int(len(d)),
            "share_by_count": {str(k): float((realized == k).mean()) for k in range(5)},
            "spearman_model": float(d["overall"].corr(realized, method="spearman")),
            "spearman_lookup": float(d["baseline_overall"].corr(realized, method="spearman")),
            "auc_2plus_model": auc(d["overall"].to_numpy(), (realized >= 2).to_numpy()),
            "auc_2plus_lookup": auc(d["baseline_overall"].to_numpy(), (realized >= 2).to_numpy()),
        }
    d = allrows[allrows["day"] == 0]
    out["calibration_without_newest_year"] = {
        f: {str(day): (lambda pp, yy: float(pp.mean() / yy.mean()) if yy.mean() > 0 else None)(
                np.concatenate([a[yr != max(test_years)] for a, _, _, yr in pooled[(f, day)]]),
                np.concatenate([b[yr != max(test_years)] for _, b, _, yr in pooled[(f, day)]]))
            for day in ctx.stages if (f, day) in pooled}
        for f in cxm.FACTORS}

    def spread(col: str, min_n: int = 100) -> dict:
        res = {}
        for f in cxm.FACTORS:
            g = d.groupby(col).agg(n=(f"lab_{f}", "size"), obs=(f"lab_{f}", "mean"), pred=(f"p_{f}", "mean"))
            g = g[(g["n"] >= min_n) & (g["obs"] > 0)]
            ratio = (g["pred"] / g["obs"]).to_numpy()
            res[f] = {"groups": int(len(g)), "ratio_min": float(ratio.min()) if len(ratio) else None,
                      "ratio_median": float(np.median(ratio)) if len(ratio) else None,
                      "ratio_max": float(ratio.max()) if len(ratio) else None}
        return res
    out["calibration_by_group"] = {"loss_cause": spread("loss_cause"), "employer": spread("employer")}

    tasks = diary.groupby("ClaimNum").size()
    n_tasks = d["ClaimNum"].map(tasks).fillna(0)
    out["touch_points"] = {"spearman_overall_vs_diary_task_count": float(d["overall"].corr(n_tasks, method="spearman")),
                           "note": "reported only; diary task counts are never inputs"}
    return out


def print_summary(r: dict) -> None:
    print("Per factor (pooled over test years; claims still open at each day):")
    for f, days in r["factors"].items():
        print(f"  {f}")
        for day, m in days.items():
            fold = " ".join(f"{k}:{v:.2f}" for k, v in m["auc_by_fold"].items() if v is not None)
            print(f"    day {day:>3}: n={m['n']:>5} rate {m['observed_rate']:.1%} | AUC {m['auc'] or float('nan'):.3f} "
                  f"(model only {m['auc_model_only'] or float('nan'):.3f}; folds {fold}) | pred/obs "
                  f"{m['predicted_over_observed'] or float('nan'):.2f} | ECE {m['ece']:.3f} | Brier {m['brier']:.3f}")
    for day, v in r["vs_lookup"].items():
        what = "intake (lookup without Loss Type, as the model)" if day == "0" else f"day {day} (both know Loss Type)"
        print(f"Model vs current lookup sub-scores at {what}, AUC:")
        for f, x in v.items():
            print(f"  {f}: model {x['model_auc'] or float('nan'):.3f} vs lookup {x['lookup_auc'] or float('nan'):.3f}")
        z = r["realized"][day]
        print(f"  overall vs realized complexity (n={z['n']}; claims with 0-4 outcomes "
              f"{', '.join(f'{k}:{x:.0%}' for k, x in z['share_by_count'].items())}): Spearman model "
              f"{z['spearman_model']:.3f} vs lookup {z['spearman_lookup']:.3f}; AUC for 2+ outcomes model "
              f"{z['auc_2plus_model']:.3f} vs lookup {z['auc_2plus_lookup']:.3f}")
    print("Calibration (predicted/observed) without the newest test year:")
    for f, v in r["calibration_without_newest_year"].items():
        print(f"  {f}: " + ", ".join(f"day {k} {x:.2f}" for k, x in v.items() if x is not None))
    for col, res in r["calibration_by_group"].items():
        print(f"Calibration across {col} groups (n>=100), predicted/observed min / median / max:")
        for f, v in res.items():
            if v["groups"]:
                print(f"  {f}: {v['groups']} groups, {v['ratio_min']:.2f} / {v['ratio_median']:.2f} / {v['ratio_max']:.2f}")
    print(f"Spearman, overall score vs diary task count: {r['touch_points']['spearman_overall_vs_diary_task_count']:.3f}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    clean = tp.ROOT / "data" / "clean"
    ctx, diary = load(clean, tp.ROOT / "config" / "weights.yaml")
    r = run(ctx, diary)
    out = tp.ROOT / "data" / "experiments" / "complexity"
    tp.check_out_dir(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(r, indent=2))
    print_summary(r)


if __name__ == "__main__":
    main()
