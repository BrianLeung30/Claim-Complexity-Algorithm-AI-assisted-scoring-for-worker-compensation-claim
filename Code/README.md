# Claim Complexity: cleaning, features and baseline estimates

For each workers' compensation claim this repo produces two **separate** estimates. They are
never combined into one number.

- **Complexity score** (0–100): how hard the claim is to manage.
- **Cost estimate**: a dollar range (low / median / high) with a confidence level (0–100).

This stage (prompt 1A) covers data cleaning, features and lookup-table baselines. Storage, the
API and dashboards come later.

> The data is confidential. Keep it on this machine under `data/` (gitignored). See `CLAUDE.md`.

## Local setup

Requires Python 3.11 or newer.

```bash
python3.12 -m venv .venv          # or python3.11 / python3.13
.venv/bin/pip install -r requirements.txt
# place the extract at data/raw/CombinedData.csv
# place the identifier mask list at data/identifier_masks.yaml (see "Identifier masks")
```

## Identifier masks (local only)

The mask list names specific claims, so it is confidential and is never committed. `clean`
reads `data/identifier_masks.yaml` (gitignored). `config/identifier_masks.example.yaml` is the
tracked template: same structure, no entries.

For authorized teammates:
1. Get the current list from the data owner through the same approved channel as the extract.
   Never share it through GitHub, issues, PRs, chat or docs.
2. Save it as `data/identifier_masks.yaml`, or keep it elsewhere and pass `--masks PATH` to
   `cli.py clean`.
3. Run `cli.py clean`. If the list is missing, cleaning stops before writing any output.
4. To add or release an entry, edit only your local copy (format in the example file), then share
   the updated list the same way. Never add entries to the example.

Start from a copy of the example (an empty list) only if you know the extract has no listed
sequences; otherwise known identifiers would not be masked.

## Command order

```bash
.venv/bin/python cli.py clean            # -> data/clean/claims.parquet, diary_tasks.parquet
.venv/bin/python cli.py features         # -> data/clean/features.parquet
.venv/bin/python cli.py build-baseline   # -> data/clean/baseline_tables.parquet, holdout_metrics.json
.venv/bin/python cli.py score            # -> data/clean/estimates.parquet
.venv/bin/python cli.py all              # all four, in order
.venv/bin/pytest                         # synthetic tests; never reads the real file
```

`clean` also writes two audit files with locations only, no text:
`data/clean/dropped_test_claims.csv` (ClaimNum and the rule that fired) and
`data/clean/digit_runs_for_review.csv` (long digit runs that were kept unmasked).

## What each step does

**Cleaning (`pipeline/clean.py`)**
- Dedupes to one row per ClaimNum before any money math. Diary tasks go in their own table.
- Merges `_x`/`_y` duplicates (prefers `_x`, falls back to `_y`). `Status_y` is the diary task
  status, so it becomes `Task Status` in the diary table and is not merged.
- Drops unused columns: Body Part, Claim Type, Date Reported, and Date of Loss (which always
  equals Date Of Injury).
- Converts dates and money to proper types. Parses diary Due Date with mixed formats.
- Splits a trailing `Loss_Agent: <code> - <name>` from the description into `Loss Agent`.
- Drops test claims: descriptions made only of "test" and filler words, or short descriptions
  that are mostly non-dictionary strings. The second check uses `/usr/share/dict/words` and is
  skipped (and logged) if that file is missing.
- Identifier protection, with no blanket digit masking. Long numeric codes are kept exactly as
  provided.
  - Sequences listed in the local `data/identifier_masks.yaml` are replaced with `xxxx`. That
    file stores claim, column, occurrence and length only, never the value. Entries are
    `confirmed_identifying` or `unresolved` (masked until reviewed).
  - Formats that are identifying by nature (dashed SSN, formatted phone number, email) are
    masked in every text column.
  - Any other run of 6+ digits is kept, and its location (no value) is written to
    `data/clean/digit_runs_for_review.csv`. Review new entries and add any that could identify
    someone to the mask list.

**Features (`pipeline/features.py`)**: reporting lag, tenure at injury, prior claims by the same
claimant, days to close (closed claims only), time-loss flag (Indemnity Paid > 0), legal flag
(a diary task name or type mentions legal / BIIA / attorney), and injury year. No feature
counts diary tasks or examiner activity, because examiner touch points must not count as
complexity.

**Baseline (`models/baseline.py`)**
- Groups claims by intake fields: Loss Type, Loss Cause and Loss Nature. A claim uses the finest
  group with at least 30 closed claims, falling back to Type + Cause, then Type, then all claims.
- **Cost**: from the group's closed claims, the median Total Incurred plus the p10–p90 range,
  inflation-adjusted to the as-of year. Confidence is 0–100 and combines group size with range
  tightness.
- **Complexity**: four sub-scores (duration, medical intensity, time loss, legal). Each one is
  the group's value as a 0–100 percentile across groups. The overall score is their weighted
  average, using weights read from `config/weights.yaml` when scoring.
- **Reason codes**: the top 3 weighted contributors, for example "Strain: long time to close".
- **Holdout check**: tables are built from claims injured before 2025 and tested on closed
  claims injured in 2025 or later. The metrics go to `holdout_metrics.json`.

## Configuration (`config/weights.yaml`)

Every entry has `value`, `source` and `approved_by`. All entries are placeholders
(`baseline placeholder` / `pending Penser`) until Penser approves them.
- Changing **complexity weights** only needs `score` to be rerun.
- Changing **inflation rate, percentiles, minimum group size or confidence parameters** needs
  `build-baseline` and then `score`. This takes seconds and involves no training.

## Adding diary notes

Sanitized diary notes will arrive later and will join on ClaimNum.

1. Put the notes file under `data/raw/` (gitignored).
2. Create a new module, for example `pipeline/notes_features.py`, with a function
   `notes_features(claims, diary) -> DataFrame` that loads the notes and returns **one row per
   ClaimNum**: a `ClaimNum` column plus new feature columns. Decorate it with
   `@register` from `pipeline.features`.
3. Import that module in `pipeline/features.py` (or before calling `build_features`) so it is
   registered. `build_features` left-joins every registered group, and it rejects duplicate
   ClaimNums and column clashes.
4. Cleaning and scoring code do not change. To feed a note feature into complexity, add a
   sub-score entry in `models/baseline.py` (`SUBSCORES`) and a weight in `config/weights.yaml`.

Do not create features that count notes or tasks per claim. Examiner touch points are not
complexity.

## Database (PostgreSQL)

The app's database is PostgreSQL 17, run locally by Docker Compose (`docker-compose.yml`). It is
published on 127.0.0.1 only, and its data stays in a Docker volume on this machine. All access
goes through SQLAlchemy 2 with the psycopg 3 driver.

### Setup

Needs Docker Desktop, running. Once per machine:

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/python cli.py init-env     # .env from .env.example, with new random passwords
docker compose up -d --wait          # start PostgreSQL; the first start creates the database and roles
.venv/bin/python cli.py init-db      # migrations, then claims + initial estimates
```

Moving over from the SQLite version? Run `cli.py copy-sqlite` instead of `init-db` (see
[Copying the old SQLite database](#copying-the-old-sqlite-database)).

- **Settings** come from environment variables. `.env` (gitignored) fills in any that are not set.
  `.env.example` lists the names with placeholder values only. Never commit `.env` or share its
  passwords. `init-env` never overwrites an existing `.env`.
- **Port**: `POSTGRES_PORT` defaults to 5433, so it doesn't clash with a PostgreSQL installed
  directly on the machine.
- **Sorting**: the database uses the C collation, so text compares and sorts byte by byte, as in
  SQLite, on every operating system.
- **Stopping**: `docker compose stop` stops the database and keeps its data. `docker compose down -v`
  deletes the database.

**Two roles.** The first start creates them (`docker/postgres/initdb/10-create-roles.sh`). The
container's superuser is used only for that.

| Role | Used by | Can |
|---|---|---|
| owner (`DB_OWNER_USER`) | migrations, `init-db`, `copy-sqlite` | own and change the tables. `CREATEDB` only so the tests can create a throwaway database. |
| app (`DB_APP_USER`) | `serve` | read claims; read and add estimates. Nothing else. |

**Append-only estimates.** Estimates are never changed or removed:
- PostgreSQL triggers reject any UPDATE, DELETE or TRUNCATE on `estimates`, whoever runs it;
- the app role has no UPDATE, DELETE or TRUNCATE privilege on it either.

### Migrations

The schema is created and changed only by Alembic migrations in `backend/migrations/versions/`,
run as the owner role. The first one creates the schema the SQLite database had (same tables,
columns, types, keys, indexes and constraints), plus the append-only triggers and the app role's
privileges.

```bash
.venv/bin/python -m alembic upgrade head            # apply new migrations (init-db also does this)
.venv/bin/python -m alembic current                 # which migration the database is at
.venv/bin/python -m alembic revision -m "add ..."   # start a new migration
```

- Change the schema only with a new migration, and update the models in `backend/db.py` to match.
  A test checks that the migrations create exactly the models' schema.
- Never edit a migration that has already been applied.
- Grant the app role only what the app needs, in the same migration.
- At startup the backend checks that the database is at the newest migration. If not, it stops
  and asks you to run `init-db`.

### Backups and starting over

`init-db --fresh` first writes a `pg_dump` backup to `data/backups/<database>-<date>-<time>.dump`
(custom format, readable only by you; gitignored with the rest of `data/`). Then it drops and
recreates the schema and loads it again. If the backup fails, nothing is changed. An empty
database is not backed up.

pg_dump runs inside the Docker container, so its version always matches the server. Without
Docker Compose, it uses `pg_dump` 17 or newer from PATH, or the one `PG_DUMP` names.

To restore a backup over the current database:

```bash
docker compose exec -T postgres pg_restore --clean --if-exists --single-transaction --exit-on-error \
  -U claims_owner -d claims < data/backups/claims-YYYYMMDD-HHMMSS.dump
```

### Copying the old SQLite database

`cli.py copy-sqlite` copies every row of `data/estimates.db` (or `--sqlite PATH`) into PostgreSQL
unchanged, including ids and timestamps. Run it once, on a database with no claims yet:

```bash
docker compose up -d --wait
.venv/bin/python cli.py copy-sqlite
```

- It runs the migrations, then refuses to go on unless the `claims` and `estimates` tables are
  empty.
- The copy is one transaction. It commits only after every table's row count, and every copied
  value, matches the SQLite file. On any failure nothing is copied.
- New estimates continue after the copied ids.
- The SQLite file is opened read-only and never changed. It reports row counts only. If a row
  fails a constraint, it names the constraint but not the row.
- Older SQLite files lack nine estimate columns added later (for example `cost_mean` and
  `complexity_model`). Those are copied as empty, as the old in-place upgrade left them.

## Backend (local database and API)

The backend runs locally only. Data stays in the local PostgreSQL database (see
[Database](#database-postgresql)).

```bash
.venv/bin/pip install -r requirements.txt
docker compose up -d --wait       # PostgreSQL (first time on a machine: see Database)
.venv/bin/python cli.py init-db   # migrations, then claims + initial estimates from data/clean/*.parquet; safe to rerun
.venv/bin/python cli.py serve     # http://127.0.0.1:8000 (interactive docs at /docs), with one worker alongside
```

- The server binds to 127.0.0.1 only. CORS allows only `http://localhost:5173` and
  `http://127.0.0.1:5173`. There is no authentication yet, so don't expose it.
- **`claims` table**: one row per ClaimNum, with only the fields needed for search, filters,
  workload, analytics and baseline reference statistics. No descriptions, diary notes,
  claimant or birth-date tokens. A claim with no financial record has NULL money fields, not $0.
- **`estimates` table**: append-only history. Database triggers block UPDATE, DELETE and
  TRUNCATE, and the app role the backend connects as has no UPDATE or DELETE privilege.
  - The latest estimate is the highest `id` per claim.
  - Each row stores `weights_version` and a UTC `created_at`.
  - The initial import is tagged `initial_import` and is unique per claim, so rerunning
    `init-db` never duplicates it.

| Endpoint | Purpose |
|---|---|
| `GET /claims` | Paginated list (`page`, `page_size` ≤ 200). Search with `search` (ClaimNum contains). Filter with `status`, `loss_type`, `adjuster`, `employer`. Sort with `sort_by` = complexity, cost or injury_date, plus `order`. |
| `GET /claims/{claim_number}` | Claim info, then separate `complexity` and `cost` objects, reasons, latest estimate date, and previous estimates newest first. |
| `GET /claims` extras | `status` may repeat (e.g. Open and Reopened); `unassigned=true`; items include `subscores`. |
| `POST /estimate` | `{"claim_number": ...}`. Recalculates one claim with the current settings and appends a record, in the request (201). |
| `POST /estimate/batch` | `{"claim_numbers": [...]}` (up to 2,000). Queued as a job: 202 with the `job` and claim-level `errors` for claims not in the database. The job's result has the estimates. |
| `GET /claims/{claim_number}/cost-path`, `.../complexity-path` | The claim's estimate at each snapshot day it has reached, from storage. 202 with the `job` while it is being calculated. `supported: false` for models without one. |
| `GET /workload` | Open and Reopened claims grouped by adjuster. Optional read-only `w_duration`, `w_medical_intensity`, `w_time_loss`, `w_legal` preview weights (no writes). Thresholds come from `config/workload.yaml` (placeholders pending Penser). |
| `GET /analytics?group_by=employer\|tier_2\|loss_cause\|injury_year` | One row per claim. Incurred to date is kept separate from final cost (closed claims). |
| `GET /filters` | Distinct statuses, loss types, adjusters and employers for the filter controls (read-only). |
| `GET /weights` / `PUT /weights` | Read settings, or change the four complexity weights and the annual inflation rate. `PUT` answers 202 with the recalculation `job`. |
| `GET /jobs`, `GET /jobs/{id}`, `POST /jobs/{id}/cancel` | Recent jobs, one job's status and result, and cancelling a queued job. See [Jobs and workers](#jobs-and-workers). |

How `PUT /weights` works:

1. It validates the input:
   - weights must be at least 0 and must not sum to 0;
   - inflation must be between 0 and 0.25;
   - unknown fields are rejected, so the cost percentiles can't be changed here.
2. It normalises the weights to sum to 1.
3. It marks changed entries `approved_by: pending Penser` and increments `version`.
4. It records the change at once: it queues the recalculation as a job and atomically replaces
   `weights.yaml`, together. If either fails, nothing changes. It answers 202 with the job.
5. A worker recalculates every Open and Reopened claim with exactly the saved settings (the job
   carries them) and appends all the new records in one transaction. Until then the claims keep
   their previous estimates.

Changing weights changes only complexity. Changing inflation rebuilds the cost reference tables
with the existing baseline logic. No model is retrained.

Estimation leakage guard: the claim being estimated contributes only its intake fields (Loss
Type, Loss Cause, Loss Nature, injury year, status). Reference statistics come from closed
claims in the database. A closed claim's own outcome is part of its group's history, the same
way as in prompt 1A.

### Jobs and workers

Work that can take long runs in workers, not in the API's requests. The design load is about
one claim a minute on average, designed for three a minute, with a 10-minute ceiling for any
inference.

| Work | How it runs |
|---|---|
| Recalculation after a weights Save | Job (`recalculate`). The Save is recorded in the request; 202 with the job. |
| `POST /estimate/batch` | Job (`estimate_batch`), up to 2,000 claims. |
| Over-time paths (`cost-path`, `complexity-path`) | Served from the `claim_paths` table. A missing or out-of-date path is queued as a job (`claim_paths`) and the endpoint answers 202. |
| `POST /estimate` (one claim) | Synchronous, in the request: one claim takes well under a second once the models are loaded, far inside the limits. Its paths are queued if missing. |
| `init-db` | Command line, not a request: loads the initial estimates itself, then queues the claims' paths for the workers. |

**Running workers.** `cli.py serve` starts one worker process alongside the API (`--workers N`
for more, `--workers 0` for none). To run workers on their own (for example a second terminal,
or more of them):

```bash
.venv/bin/python cli.py worker              # one worker process; Ctrl+C to stop
.venv/bin/python cli.py worker --workers 2  # two
```

Each worker connects as the app role, loads the models in `config/models.yaml` once, and then
runs one job at a time. Workers take the settings from `config/weights.yaml` before each job, so
they follow Saves without a restart; restart them after retraining a model or rerunning
`init-db`.

**Rules.**
- **One worker per job.** Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, so two
  workers never take the same job. Waiting examiners' jobs (an over-time card) run first, then
  Saves and batches, then background paths.
- **Time limit.** Each attempt has 10 minutes (`time_limit_seconds`). A job past it is marked
  failed and retried as below; its results are never written. A worker whose stopped job does
  not finish is restarted.
- **Retries.** A failed attempt is retried after a backoff (`retry_backoff_seconds`, doubling up
  to `retry_backoff_max_seconds`) until `max_attempts`; then the job stays failed.
- **Recovery.** Workers send a heartbeat while they run a job. A job whose worker died (no
  heartbeat for `lease_timeout_seconds`) can be claimed again, counted as a failed attempt.
- **Shutdown.** On Ctrl+C or SIGTERM a worker takes no new job and finishes its current one, for
  up to `shutdown_grace_seconds`; then it puts the job back in the queue (not counted as an
  attempt). A second Ctrl+C puts it back at once.
- **One transaction.** A job writes all its results, and its completion, in one transaction,
  after checking that its attempt still holds the job and is inside the time limit. A failed,
  timed-out or retried attempt never leaves partial or duplicate estimates. Estimates stay
  append-only.
- **One recalculation at a time.** At most one recalculation runs; a newer Save replaces
  (cancels) one that is still queued. A running one finishes and the newer one runs after it.
- **Error summaries** in jobs never contain claim values: fixed texts, exception type names and
  database error codes only. Worker logs name jobs by id and type.

**Stored over-time paths.** `claim_paths` holds each claim's paths, keyed by claim, kind (cost or
complexity), model and model version (which includes when a trained model was trained). A path is
current while the data's as-of date is unchanged. Complexity paths keep the sub-scores and are
scored with the saved weights when served, so a Save never makes them out of date. Paths are
queued when a claim's estimates are made (one claim, a batch, a recalculation, `init-db`), in
small background jobs.

**Job endpoints** (same 127.0.0.1 binding as the rest of the API):

| Endpoint | Purpose |
|---|---|
| `GET /jobs?limit=&status=&type=` | Recent jobs, newest first (`limit` ≤ 200). |
| `GET /jobs/{id}` | Status (`queued`, `running`, `succeeded`, `failed`, `cancelled`), attempts, times, `retry_at`, `error`, the model and weights versions used, and `result` (for example `claims_recalculated` and the ids of the estimates written). A finished batch also lists its estimates. |
| `POST /jobs/{id}/cancel` | Cancel a queued job (also one waiting to retry). 409 once it is running or finished. |

**Job settings** (`config/jobs.yaml`; restart the API and workers after changing them):

| Setting | Default | Meaning |
|---|---|---|
| `time_limit_seconds` | 600 | Limit for one attempt. |
| `max_attempts` | 3 | Attempts per job, the first included. |
| `retry_backoff_seconds` | 30 | Wait before the first retry; each later one waits twice as long. |
| `retry_backoff_max_seconds` | 600 | Longest wait between retries. |
| `heartbeat_seconds` | 10 | How often a worker confirms it is alive. |
| `lease_timeout_seconds` | 60 | No heartbeat for this long: the job can be claimed again. At least twice `heartbeat_seconds`. |
| `poll_seconds` | 1 | How often an idle worker looks for work. |
| `shutdown_grace_seconds` | 30 | How long a stopping worker lets its job finish before putting it back. |
| `path_chunk_claims` | 25 | Claims per background paths job. |

**Moving to a managed queue.** The API and workers use only the `JobQueue` interface in
`backend/jobs.py`. A queue on Amazon SQS, for example, would keep the job records in PostgreSQL
and use SQS to deliver them (visibility timeout as the lease); the API would not change.

## Frontend (React dashboard)

Stack: React 18, TypeScript 5.9, Vite 7, Tailwind CSS 3 and Tremor 3. Tremor 3 requires React 18 and Tailwind 3. Requires Node 20.19 or newer.

```bash
# terminal 1: backend
docker compose up -d --wait        # PostgreSQL
.venv/bin/python cli.py init-db    # once
.venv/bin/python cli.py serve      # http://127.0.0.1:8000

# terminal 2: frontend
cd web
npm install
npm run dev                        # http://127.0.0.1:5173
```

- **Environment:**
  - `VITE_API_BASE_URL` (default `http://127.0.0.1:8000`).
  - Copy `web/.env.example` to `web/.env.local` to override it. `.env.local` is gitignored.
- **Connection:**
  - All requests go through `web/src/services/api.ts`, straight to the local backend.
  - The backend allows only `localhost:5173` and `127.0.0.1:5173`.
  - No other network requests or analytics are made. If the backend is down, the UI shows a
    connection error.
- **Checks:** `npm run typecheck`, `npm run lint`, `npm test` (synthetic fixtures only),
  `npm run build`.

### Dashboards

| Page | What it does |
|---|---|
| Claim Scorer | Server-side search, filters (options from `GET /filters`), sorting and pagination. Claim detail shows separate complexity and cost estimates, plus estimate history. |
| Workload Board | Open and Reopened claims by adjuster (`GET /workload`): claim count beside total complexity, average, high-complexity count, warnings, Unassigned row. Clicking an adjuster (or Unassigned) opens a slide-out panel on the right with their totals, claims (complexity and cost range) and a simulated reassignment. |
| Cost & Risk Insights | `GET /analytics` grouped by employer, Tier 2, loss cause or injury year: summary cards, cost and complexity charts (top 12 groups), a full sortable table, the injury-year trends and an illustrative inflation comparison. Lazy-loaded. |
| Model Settings | Current settings, plus the weights editor. The editor also opens from **Model weights** in the header on every dashboard. |

**Adjuster panel.** Opens in view without scrolling; full width on small screens. Close or Escape
closes it and returns focus to the adjuster; clicking another adjuster updates it in place. It is
non-modal, so the board stays usable behind it.

**Simulated reassignment.** In the panel, pick a claim and a destination adjuster to see
before-and-after claim counts, totals and warnings. The warning rules mirror `GET /workload`, using
its thresholds. Nothing is sent to the backend: no assignment changes and no database writes.
Reset (in the panel, or **Reset simulation** above the board) clears it, and a new preview or save
also discards it. The board marks simulated rows until then.

**Injury-year trends.** The cost trend and inflation charts open on **Recent years**: the six most
recent injury years in the data (`RECENT_INJURY_YEARS` in `web/src/lib/config.ts`). **All years**
shows every year, including the oldest. Only the view changes: no records are removed, and the
summary table (group by injury year) always lists every year. Missing money is a gap or "—",
never $0; groups with no financial records are marked "No financial data", and recorded $0 shows
as $0.

**Cost labels.** "Predicted median (sum)" adds up baseline median estimates; "Incurred to date" is
recorded paid plus reserves; "Final cost (closed)" covers closed claims only. They measure
different things and are not a model-accuracy comparison. Short definitions are in the ⓘ tooltips.

**Weight changes.**
- Each weight is shown as its share of the complexity score (the shares total 100%). Raw slider
  values are under **Technical details**.
- Moving a slider changes only a local preview:
  - claim scores are recomputed in the browser from the four stored sub-scores, with the
    backend's formula, `sum(w × s) / sum(w)`;
  - workload and analytics call `GET /workload` / `GET /analytics` with read-only `w_*`
    preview parameters.
- Moving a slider never sends `PUT` and never adds estimate history. **Reset** returns to the last
  saved settings and discards the preview.
- **Save** asks for confirmation, then calls `PUT /weights`. That updates `config/weights.yaml`
  at once and queues the recalculation of Open and Reopened claims. The panel shows the
  recalculation's status until it succeeds or fails; when it succeeds the dashboards refresh
  with the new estimates.
- The over-time cards on claim detail show a loading state while their paths are calculated.
- Complexity weights never change cost. Inflation changes cost estimates only after Save and is
  not previewed.
- The inflation chart on Insights uses its own illustrative rate and never changes the model.

**Still pending Penser approval:**
- all four complexity weights, the annual inflation rate (0%), the cost range (P10–P90) and the
  confidence formula, in `config/weights.yaml`;
- the workload thresholds (high ≥ 75, 1.25 × team median, 15 high claims), in
  `config/workload.yaml`;
- the UI complexity bands (Low < 40, Medium 40–74, High ≥ 75), in `web/src/lib/config.ts`. High
  must equal the workload threshold in `config/workload.yaml`; a frontend test checks that they
  match, so change both together.

**Current limitations.**
- Estimates are preliminary lookup-table baselines, not trained or validated models. Claims in the
  same baseline group share the same scores and cost ranges. Diary-note data is not included yet.
- Cost confidence is a baseline heuristic (group size and spread), not a validated probability.
- Workload warnings are caseload indicators using placeholder thresholds, not performance measures.
- A save recalculates only Open and Reopened claims (as designed in 1B). Closed claims keep
  older-version estimates, so after a save analytics can mix settings versions; Insights says so.
- Between a save and the end of its recalculation job, Open and Reopened claims still show the
  estimates made with the previous settings; the settings panel shows the job's status.
- Some claims, and some older injury years, have no financial records.
- Incurred to date includes reserves on open claims, so recent injury years are not final.
- The inflation comparison compounds by injury year, which is a simplification: payments happen
  over several years.
- Bands use the unrounded score, as the workload board does: 74.6 shows as 75 but is Medium. The
  badge's hover text gives the exact score.
- Claim-list sorting uses saved scores while a preview is active, and reason codes always come
  from the saved estimate.

## Running tests

Synthetic data only; the tests never read the real extract or the development database.

```bash
docker compose up -d --wait          # the database tests need PostgreSQL
.venv/bin/pytest                     # Python tests
cd web && npm run typecheck && npm run lint && npm test && npm run build   # frontend checks
```

- **Throwaway database.** The test session creates its own PostgreSQL database
  (`<POSTGRES_DB>_test_<random>`) as the owner role, and drops it at the end. Each database test
  starts from an empty, freshly migrated schema. The backend under test connects as the app role,
  so a missing privilege fails a test.
- **What the database tests check**: the migrations create exactly the models' schema and
  downgrade cleanly, the triggers block UPDATE, DELETE and TRUNCATE, and the app role cannot
  change or remove estimates. They also cover `copy-sqlite`, and the `init-db --fresh` backup and
  its restore.
- **Jobs and workers** (`tests/test_jobs.py`): concurrent workers never share a job, the time
  limit, retries and then failure, recovery after a worker dies, shutdown, cancellation, Save
  returning 202 with the estimates written by the job, a newer Save replacing a queued one, and
  over-time paths served from storage and queued when missing. Two of them start the real
  `cli.py worker` and `cli.py serve` against the test database (macOS and Linux only).
- **If PostgreSQL isn't running**, the database tests fail with a message saying so; the other
  tests still run.
- **macOS: run the PyTorch tests apart.** PyTorch's macOS wheel brings its own OpenMP runtime
  (libomp) and LightGBM uses Homebrew's. With both loaded in one process, LightGBM training aborts
  ("OMP: Error #15") and takes the whole pytest run down. So on a Mac, run the two test files that
  load PyTorch in one pytest process and every other test file in a second one:

  ```bash
  .venv/bin/pytest tests/test_experiments.py tests/test_expected_payout.py
  .venv/bin/pytest --ignore=tests/test_experiments.py --ignore=tests/test_expected_payout.py
  ```

  Don't set `KMP_DUPLICATE_LIB_OK` to get around it: the OpenMP runtime itself calls that unsafe.
  Linux, as in CI, is not affected, and runs everything with one `pytest`.

## Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request, with read-only access to the
repository contents. It uses synthetic data and throwaway credentials only; no secrets.

- **Backend** (Python 3.12):
  - a PostgreSQL service container on the same `postgres:17.x` image as `docker-compose.yml` (a
    test checks they match);
  - pip caching, then CPU-only PyTorch and both requirements files;
  - the PostgreSQL 17 client (for the `init-db --fresh` backup tests);
  - creates the roles with the same script Docker Compose uses, runs the migrations, then pytest.
- **Frontend** (Node 20.19): `npm ci`, then `npm run lint`, `npm run typecheck`, `npm test` and
  `npm run build`.
- **Pinned actions**: each action is pinned to a full commit SHA, with its version in a comment.
  To update one, replace both.
- **No backend lint or type check**: the backend has none set up, so CI runs only the frontend's.
