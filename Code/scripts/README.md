# Scripts (Windows)

PowerShell scripts to set up a machine and run the demos. They work from any folder. All paths
are relative to the repository, and everything runs locally (127.0.0.1 only).

| Script | What it does |
|---|---|
| `setup.ps1` | One-time setup of a new machine. Safe to run again. |
| `run-dashboard.ps1` | The full dashboard: starts PostgreSQL (Docker), then the backend on port 8000 with a worker for its queued jobs, and the frontend on http://127.0.0.1:5173. |
| `run-model-demo.ps1` | A standalone page for the two models (cost and complexity) on http://127.0.0.1:8060. No dashboard or database. |

If PowerShell blocks scripts, run one with
`powershell -ExecutionPolicy Bypass -File .\scripts\<name>.ps1`.

## First time on a new machine
1. **Install the prerequisites:**
   - [Python](https://www.python.org) 3.11 or newer (tick "Add python.exe to PATH");
   - [Node](https://nodejs.org) 20.19 or newer, for the dashboard only;
   - [Docker Desktop](https://www.docker.com/products/docker-desktop/), running, for the
     dashboard only: its database is PostgreSQL in a local container.
2. **Put the data in place.** It is confidential and not in git, so get it through Penser's
   approved channel, never GitHub, email or chat:
   - the claims extract as `data\CombinedData.csv`;
   - the identifier mask list as `data\identifier_masks.yaml`.
3. **Run `.\scripts\setup.ps1 -Prepare`.** It:
   - creates `.venv`;
   - installs PyTorch (CPU) and the Python and frontend packages;
   - checks the data;
   - creates `.env` with new random database passwords (first run only; never commit or share it),
     starts PostgreSQL with Docker Compose and runs the database migrations;
   - builds the cleaned data, trains both models and loads the dashboard database.

   The first run downloads the Industry-BERT description model (about 0.9 GB; model files only,
   no claim data is sent) and takes several minutes. Without `-Prepare`, the dashboard does the
   same on its first start.

## Everyday use
```powershell
.\scripts\run-model-demo.ps1             # Ctrl+C to stop
.\scripts\run-dashboard.ps1              # Ctrl+C stops backend, worker and frontend
```

## Options
| Script | Option | Effect |
|---|---|---|
| `setup.ps1` | `-Prepare` | Also build data, train both models and load the database. |
| | `-Recreate` | Delete and rebuild `.venv` first. |
| | `-SkipFrontend` | Skip Node and the frontend; enough for the model demo. |
| `run-dashboard.ps1` | `-Rebuild` | Rebuild data, retrain both models and rebuild the database. The old database is first backed up with pg_dump to `data\backups`. |
| | `-HideDescriptions` | Don't show claim descriptions, e.g. when screen sharing. |
| | `-NoBrowser` | Don't open the browser. |
| `run-model-demo.ps1` | `-HoldoutYear 2023` | Test on another injury year (default 2024). |
| | `-ShowDescriptions` | Show real claims' descriptions (hidden by default). |
| | `-Port`, `-NoBrowser` | Change the port; don't open the browser. |

## Notes
- **Windows only for now.** On macOS or Linux, run the commands in the main `README.md` by hand.
- **Results can differ slightly by operating system.** Cleaning uses `/usr/share/dict/words` to
  spot junk test claims when it exists, and Windows has no such file, so that check is skipped.
- **Saving weights changes real settings.** On the dashboard, Save in Model Settings rewrites
  `config\weights.yaml` at once, and the worker then adds new estimates to the database (the
  panel shows its progress); slider previews never do.
- **The worker.** The backend starts one worker alongside it. It runs the recalculation after a
  Save, batch estimates and the per-day estimates on claim detail, so no request waits for a
  model. Settings such as its 10-minute limit per job are in `config\jobs.yaml`.
- **The database runs in Docker.** `run-dashboard.ps1` starts it each time and applies any new
  migrations. Its data stays in a Docker volume on this machine, published on 127.0.0.1 only.
  Stop it with `docker compose stop`. Deleting the volume (`docker compose down -v`) deletes the
  database. If port 5433 is taken, change `POSTGRES_PORT` in `.env`.
- **Coming from the SQLite version?** To keep the old estimate history, copy `data\estimates.db`
  into the new database while it is still empty: run `setup.ps1` without `-Prepare`, then
  `.venv\Scripts\python.exe cli.py copy-sqlite`, then `run-dashboard.ps1` (see the main
  `README.md`). The copy refuses to run once the database holds any claims.
