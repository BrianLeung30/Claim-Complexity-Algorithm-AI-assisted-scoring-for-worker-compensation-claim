# Project rules (Penser claims capstone)

Penser North America is a Washington workers' compensation TPA. This repo produces
per-claim estimates for examiners.

## Two separate estimates — never combine them
- **Complexity score**: 0–100, how hard the claim is to manage.
- **Cost estimate**: a dollar range (low / median / high) plus a confidence level 0–100.
- Never merge these into one number, and never let one feed the other.
- Examiner touch points (counts of diary tasks or examiner activity) must NOT be used as
  complexity features. Penser has said touch points are not complexity.

## Confidential data stays local
- The data is confidential and stays on this machine. Penser has approved sending the sanitized
  extract to the Anthropic API; no other external service. Never paste it into issues, PRs,
  chats or docs.
- Data lives under `data/` (gitignored). Never write data or derived outputs (parquet, csv,
  db, database dumps) anywhere that could be committed.
- Never print raw rows or free text from the data. Report counts and aggregates only.
- Tests use synthetic fixtures generated inside the tests, never the real file.
- No blanket digit masking. Legitimate numeric codes are kept exactly. Sequences that could
  identify a person go in the local `data/identifier_masks.yaml` (gitignored; claim, column,
  occurrence and length only, never the value). Never put entries in the tracked
  `config/identifier_masks.example.yaml`. Review new rows in `data/clean/digit_runs_for_review.csv`.

## Database (PostgreSQL)
- The app database is PostgreSQL 17 in Docker (`docker-compose.yml`): 127.0.0.1 only, data in a
  named Docker volume. All access goes through SQLAlchemy 2 + psycopg 3; keep backend code
  free of database-specific SQL where a portable form exists.
- Connection settings come from environment variables over the local `.env` (gitignored; create
  it with `python cli.py init-env`). `.env.example` holds names and placeholders only. Never
  print, log or commit a database password.
- Change the schema only with a new Alembic migration in `backend/migrations/versions/` (run as
  the owner role), and keep `backend/db.py`'s models in step. Never edit an applied migration.
  Grant the app role only what the app needs, in the same migration.
- The backend and its workers connect as the app role: SELECT on claims; SELECT and INSERT on
  estimates; SELECT, INSERT and UPDATE on jobs and claim_paths (never DELETE).
  Estimates are append-only: triggers block UPDATE, DELETE and TRUNCATE. Never work around them.
- `init-db --fresh` writes a pg_dump backup to `data/backups` before recreating the schema.
  `copy-sqlite` copies `data/estimates.db` into an empty database; never modify that file.
- Tests run in a throwaway database the test session creates and drops; never point tests at
  the development database. Never run `init-db --fresh` against the real database during
  development or tests: it replaces the estimate history (the backup keeps the old one).

## Job queue
- Long work runs as jobs in workers (`backend/worker.py`; `python cli.py worker`, and `serve`
  starts one), never in a request: the recalculation after a weights Save, batch estimates and
  over-time paths. Only one claim's `POST /estimate` stays synchronous.
- The API and workers use only the `JobQueue` interface in `backend/jobs.py`, so the PostgreSQL
  queue can be swapped for a managed one (e.g. SQS) later. Don't read or change the `jobs`
  table anywhere else.
- Workers claim with `SELECT ... FOR UPDATE SKIP LOCKED`. A job writes all its results and its
  completion in one transaction through `JobContext.commit` (verify the lease, write, complete).
  Never write a job's results outside it, so failed or retried attempts leave nothing behind.
- Time limit, retries, backoff, heartbeats and shutdown grace come from `config/jobs.yaml`. A new
  job type gets a handler in `backend/worker.py` that calls `ctx.check()` between steps.
- One recalculation at a time; a newer Save replaces a queued one. The job carries the saved
  settings, so it computes exactly what was saved.
- Over-time endpoints never run a model: they serve `claim_paths` or queue a job (202).
- Job error summaries and worker logs never contain claim values: store `jobs.error_summary(exc)`,
  never `str(exc)`, and log jobs by id and type only.
- Tests run jobs in-process (`tests.conftest.run_jobs`, `backend.worker.Worker`) against the
  throwaway test database, never the development one.

## Version control
- Do not run `git add`, `git commit` or `git push`. The user handles all version control.
  Read-only git (`status`, `diff`, `log`) is fine.

## GitHub issues are read-only
- Reading issues with `gh` is fine
  (`gh issue list --repo penserna.ghe.com/Penser-Capstone/Claim-Complexity`).
- Never create, edit, comment on, label, assign or close issues.

## When blocked
- If something can't be done, or an approach isn't working, stop and report what blocked
  you. Do not grind on workarounds.

## Layout
- `pipeline/clean.py`: raw CSV → `data/clean/claims.parquet`, `data/clean/diary_tasks.parquet`
- `pipeline/features.py`: modular, registered feature groups → `data/clean/features.parquet`
- `models/baseline.py`: lookup-table baselines → `data/clean/estimates.parquet`
- `config/weights.yaml`: all weights and parameters (each has value / source / approved_by)
- `cli.py`: `clean`, `features`, `build-baseline`, `score`, `all`, `init-env`, `init-db`,
  `copy-sqlite`, `serve`, `worker`
- `backend/`: PostgreSQL access (`db.py`, `settings.py`, `backup.py`, `copy_sqlite.py`), Alembic
  migrations (`migrations/`, configured by `alembic.ini`), the job queue (`jobs.py`), workers
  (`worker.py`), stored over-time paths (`paths.py`) and the FastAPI app, local only
  (127.0.0.1, CORS for localhost:5173). `config/workload.yaml` holds placeholder workload thresholds;
  `config/jobs.yaml` the job time limit, retries and worker settings.
- `web/`: React + TypeScript + Vite + Tailwind 3 + Tremor 3 frontend (local only, talks to the
  backend via `web/src/services/api.ts`). Frontend tests use synthetic fixtures only.
- Weight sliders are a local/read-only preview; only an explicitly confirmed Save calls `PUT /weights`.
  Never run `PUT /weights` against the real database during development or tests.
- Python 3.11+, virtual env in `.venv/`, run tests with `.venv/bin/pytest` (PostgreSQL must be
  running: `docker compose up -d --wait`); frontend checks with
  `npm run typecheck && npm run lint && npm test && npm run build` in `web/`.
