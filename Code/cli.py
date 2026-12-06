"""Command line entry point.

    python cli.py clean            raw CSV -> data/clean/claims.parquet, diary_tasks.parquet
                                   (masks from the local data/identifier_masks.yaml, or --masks PATH)
    python cli.py features         -> data/clean/features.parquet
    python cli.py build-baseline   -> data/clean/baseline_tables.parquet, holdout_metrics.json
    python cli.py score            -> data/clean/estimates.parquet
    python cli.py all              all of the above, in order
    python cli.py train-cost-model train, validate and save the cost model in config/models.yaml
                                   (--cost-model NAME to pick another; --force to promote anyway)
    python cli.py train-complexity-model  train, validate and save the complexity model in config/models.yaml
    python cli.py init-env         -> .env with new random database passwords (once per machine)
    python cli.py init-db          migrations, then claims + initial estimates into PostgreSQL
                                   (safe to rerun; --fresh writes a pg_dump backup to data/backups,
                                   then recreates the schema and loads it again)
    python cli.py copy-sqlite      copy every row of data/estimates.db (or --sqlite PATH) into an
                                   empty PostgreSQL database, unchanged
    python cli.py serve            local API on http://127.0.0.1:8000, with one worker alongside
                                   (--workers N; 0 for the API alone)
    python cli.py worker           run queued jobs (recalculations, batch estimates, over-time
                                   paths) until Ctrl+C; --workers N for N worker processes

The database is PostgreSQL (docker compose up -d --wait); settings come from .env. --db names
another database on that server (default POSTGRES_DB).
"""
from __future__ import annotations

import argparse
import logging
from pathlib import Path

from models import baseline
from pipeline import clean, features

DEFAULT_RAW = "data/raw/CombinedData.csv"
DEFAULT_CLEAN = "data/clean"
DEFAULT_CONFIG = "config/weights.yaml"
DEFAULT_DB = None                      # POSTGRES_DB from .env
DEFAULT_SQLITE = "data/estimates.db"
DEFAULT_BACKUPS = "data/backups"
DEFAULT_MODELS = "config/models.yaml"
DEFAULT_JOBS = str(Path(__file__).resolve().parent / "config" / "jobs.yaml")  # works from any folder
HOST = "127.0.0.1"  # local only; never bind publicly


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Penser claims: cleaning, features, baseline estimates and API")
    p.add_argument("command", choices=["clean", "features", "build-baseline", "score", "all", "train-cost-model",
                                       "train-complexity-model", "init-env", "init-db", "copy-sqlite", "serve",
                                       "worker"])
    p.add_argument("--raw", default=DEFAULT_RAW)
    p.add_argument("--masks", default=None,
                   help="local identifier mask list (default data/identifier_masks.yaml; never commit it)")
    p.add_argument("--clean-dir", default=DEFAULT_CLEAN)
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.add_argument("--db", default=DEFAULT_DB,
                   help="PostgreSQL database name on the server in .env (default: POSTGRES_DB)")
    p.add_argument("--sqlite", default=DEFAULT_SQLITE, help="copy-sqlite: the SQLite file to copy (opened read-only)")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--models-config", default=DEFAULT_MODELS)
    p.add_argument("--cost-model", default=None, help="train-cost-model: model name (default: the selected one)")
    p.add_argument("--complexity-model", default=None,
                   help="train-complexity-model: model name (default: the selected one)")
    p.add_argument("--force", action="store_true", help="train-cost-model: promote even if checks fail")
    p.add_argument("--fresh", action="store_true",
                   help="init-db: write a pg_dump backup to data/backups, then recreate the schema and load it again")
    p.add_argument("--hide-descriptions", action="store_true",
                   help="serve: don't show claim descriptions on claim detail (e.g. when screen sharing)")
    p.add_argument("--workers", type=int, default=1,
                   help="serve: worker processes started alongside the API (0: none); worker: how many to run")
    p.add_argument("--jobs-config", default=DEFAULT_JOBS, help="job queue and worker settings")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if a.command == "train-cost-model":
        from models import cost_estimators as ce
        mcfg = ce.read_models_config(a.models_config)
        res = ce.train_and_save(ce.ClaimData.from_clean_dir(a.clean_dir), baseline.load_config(a.config), mcfg,
                                name=a.cost_model, force=a.force)
        for day, m in (res.get("report") or {}).get("by_day", {}).items():
            print(f"day {day:>3}: n={m['n']}, typical miss {m['miss_median']:.0%}, inside range "
                  f"{m['share_inside_range']:.0%}, bias {m['bias_ratio']:.2f}")
        print("saved:", res["saved"], "| promoted:", res["promoted"],
              "| failed checks:", res.get("failed_checks") or "none")
        return
    if a.command == "train-complexity-model":
        from models import complexity_estimators as cxe
        from models import cost_estimators as ce
        mcfg = ce.read_models_config(a.models_config)
        res = cxe.train_and_save(ce.ClaimData.from_clean_dir(a.clean_dir), baseline.load_config(a.config), mcfg,
                                 name=a.complexity_model, force=a.force)
        for f, days in (res.get("report") or {}).get("by_factor", {}).items():
            print(f"{f}: " + "; ".join(
                f"day {d} AUC {m['auc']:.2f} pred/obs {m['predicted_over_observed']:.2f}"
                for d, m in days.items() if m["auc"] is not None and m["predicted_over_observed"] is not None))
        print("saved:", res["saved"], "| promoted:", res["promoted"],
              "| failed checks:", res.get("failed_checks") or "none")
        return
    if a.command == "init-env":
        from backend import settings
        try:
            names = settings.write_env_file()
        except FileExistsError:
            raise SystemExit(f"{settings.ENV_FILE} already exists; it was left unchanged") from None
        print(f"wrote {settings.ENV_FILE} with new random values for {', '.join(names)} (never commit it)")
        return
    if a.command == "init-db":
        from backend import backup, db
        engine = db.make_engine(a.db, role="owner")
        if a.fresh:
            if db.claim_count(engine):       # back up first; if that fails nothing is changed
                print("backed up the database to", backup.dump(engine, DEFAULT_BACKUPS))
            db.reset_schema(engine)
        print(db.run_init(a.clean_dir, engine, a.config, a.models_config, jobs_config=a.jobs_config))
        return
    if a.command == "copy-sqlite":
        from sqlalchemy.exc import DataError, IntegrityError
        from backend import copy_sqlite, db
        try:
            counts = copy_sqlite.copy(a.sqlite, db.make_engine(a.db, role="owner"))
        except (IntegrityError, DataError) as e:   # the server's message can quote values from the data
            diag = getattr(e.orig, "diag", None)
            where = f", constraint {diag.constraint_name}" if diag is not None and diag.constraint_name else ""
            raise SystemExit(f"copy failed, nothing was copied: {type(e.orig).__name__} "
                             f"(SQLSTATE {getattr(e.orig, 'sqlstate', '?')}{where})") from None
        for table, n in counts.items():
            print(f"{table}: {n['source']} rows in {a.sqlite}, {n['copied']} rows copied")
        return
    if a.command in ("serve", "worker"):
        from backend.worker import WorkerOptions, WorkerPool, run_pool
        options = WorkerOptions(db=a.db, config=a.config, models_config=a.models_config, clean_dir=a.clean_dir,
                                jobs_config=a.jobs_config)
        if a.workers < (1 if a.command == "worker" else 0):
            raise SystemExit(f"--workers must be at least {1 if a.command == 'worker' else 0}")
        if a.command == "worker":
            raise SystemExit(run_pool(a.workers, options))
        import uvicorn
        from backend.api import create_app
        app = create_app(a.db, a.config, models_config=a.models_config, clean_dir=a.clean_dir,
                         show_descriptions=not a.hide_descriptions, jobs_config=a.jobs_config)
        pool = WorkerPool(a.workers, options) if a.workers else None
        if pool is not None:
            pool.handle_signals()    # uvicorn hands Ctrl+C / SIGTERM on to these when it stops
            pool.start()
        try:
            uvicorn.run(app, host=HOST, port=a.port)
        finally:
            if pool is not None:
                pool.stop()
        return

    steps = ["clean", "features", "build-baseline", "score"] if a.command == "all" else [a.command]
    for step in steps:
        if step == "clean":
            clean.run(a.raw, a.clean_dir, a.masks or clean.DEFAULT_MASKS_PATH)
        elif step == "features":
            features.run(a.clean_dir)
        elif step == "build-baseline":
            baseline.run_build(a.clean_dir, a.config)
        elif step == "score":
            baseline.run_score(a.clean_dir, a.config)


if __name__ == "__main__":
    main()
