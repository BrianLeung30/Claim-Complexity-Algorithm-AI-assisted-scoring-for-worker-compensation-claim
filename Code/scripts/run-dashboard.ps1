<#
.SYNOPSIS
  Starts the local claims dashboard: the backend API (http://127.0.0.1:8000) with a worker that
  runs its queued jobs, and the web frontend (http://127.0.0.1:5173). Press Ctrl+C to stop them.

.DESCRIPTION
  Every run starts the PostgreSQL database (Docker Desktop must be running) and applies any new
  database migrations. First run, or with -Rebuild, it also:
    - builds the cleaned data from data\CombinedData.csv (or data\raw\CombinedData.csv) if needed,
    - trains the cost and complexity models selected in config\models.yaml if they have not been
      trained (a few minutes each),
    - loads the database with estimates from those models, if it has no claims yet,
    - installs the frontend packages (web\node_modules).
  -Rebuild rebuilds the data, retrains both models and rebuilds the database (the old database
  is first backed up with pg_dump under data\backups).
  Everything runs on this machine only. Run scripts\setup.ps1 once first on a new machine.

  It can be started from any folder; paths are relative to the repository.

.EXAMPLE
  .\scripts\run-dashboard.ps1
  .\scripts\run-dashboard.ps1 -Rebuild            # rebuild data, models and database from the raw CSV
  .\scripts\run-dashboard.ps1 -NoBrowser          # don't open the browser
  .\scripts\run-dashboard.ps1 -HideDescriptions   # hide claim descriptions (e.g. when screen sharing)

  If PowerShell blocks scripts, run:
  powershell -ExecutionPolicy Bypass -File .\scripts\run-dashboard.ps1
#>
param(
    [switch]$Rebuild,
    [switch]$NoBrowser,
    [switch]$HideDescriptions   # don't show claim descriptions on claim detail (e.g. when screen sharing)
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent   # the repository (this script lives in scripts\)
Set-Location $root

function Invoke-Step($what, [scriptblock]$cmd) {
    Write-Host "==> $what" -ForegroundColor Cyan
    & $cmd
    if ($LASTEXITCODE -ne 0) { throw "Failed: $what (exit code $LASTEXITCODE)" }
}

# ---- tools
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Python virtual environment not found at $py. Run scripts\setup.ps1 first."
}
$nodeDir = Join-Path $env:LOCALAPPDATA "nodejs"
if (Test-Path (Join-Path $nodeDir "npm.cmd")) { $env:Path = "$nodeDir;$env:Path" }
if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
    throw "npm not found. Install Node 20.19 or newer (https://nodejs.org), then run scripts\setup.ps1."
}

# ---- database: PostgreSQL in Docker (settings in .env)
if (-not (Test-Path ".env")) {
    throw "Database settings (.env) not found. Run scripts\setup.ps1 first."
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker not found. Install Docker Desktop (https://www.docker.com/products/docker-desktop/), start it, then run scripts\setup.ps1."
}
$ErrorActionPreference = "Continue"
docker info *> $null
$dockerUp = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if (-not $dockerUp) { throw "Docker Desktop is not running. Start it, then run this script again." }
Invoke-Step "Starting PostgreSQL" { docker compose up -d --wait }
Invoke-Step "Applying database migrations" { & $py -m alembic upgrade head }

# ---- data and database (only when missing, or with -Rebuild)
if ($Rebuild -or -not (Test-Path "data\clean\features.parquet")) {
    $raw = @("data\CombinedData.csv", "data\raw\CombinedData.csv") | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $raw) { throw "Raw extract not found. Put it at data\CombinedData.csv (see scripts\README.md)." }
    Invoke-Step "Building cleaned data from $raw" { & $py cli.py all --raw $raw }
}
# Is the selected cost model trained? (a failed check prints to stderr, which must not stop the script)
$ErrorActionPreference = "Continue"
& $py -c "from models import cost_estimators as ce; ce.load_selected()" 2>$null
$modelReady = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if ($Rebuild -or -not $modelReady) {
    Invoke-Step "Training the cost model (a few minutes)" { & $py cli.py train-cost-model }
}
$ErrorActionPreference = "Continue"
& $py -c "from models import complexity_estimators as cx; cx.load_selected()" 2>$null
$complexityReady = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if ($Rebuild -or -not $complexityReady) {
    Invoke-Step "Training the complexity model (a few minutes)" { & $py cli.py train-complexity-model }
}
# Has the database been loaded? (a failed check prints to stderr, which must not stop the script)
$ErrorActionPreference = "Continue"
& $py -c "from backend import db; raise SystemExit(0 if db.claim_count(db.make_engine()) else 1)" 2>$null
$dbLoaded = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if ($Rebuild) {
    Invoke-Step "Rebuilding the database (the old one is backed up to data\backups first)" { & $py cli.py init-db --fresh }
} elseif (-not $dbLoaded) {
    Invoke-Step "Loading the database" { & $py cli.py init-db }
}
if (-not (Test-Path "web\node_modules")) {
    Push-Location web
    try { Invoke-Step "Installing frontend packages (first run only)" { npm.cmd install } }
    finally { Pop-Location }
}

# ---- backend and its worker, in the background
# The worker runs queued jobs: the recalculation after a weights Save, batch estimates and the
# per-day estimates on claim detail.
Write-Host "==> Starting backend and worker on http://127.0.0.1:8000" -ForegroundColor Cyan
$serveArgs = @("cli.py", "serve", "--workers", "1")
if ($HideDescriptions) { $serveArgs += "--hide-descriptions" }
$backend = Start-Process -FilePath $py -ArgumentList $serveArgs -WorkingDirectory $root -NoNewWindow -PassThru

try {
    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        if ($backend.HasExited) { throw "Backend stopped during startup (exit code $($backend.ExitCode))." }
        try {
            Invoke-WebRequest -Uri "http://127.0.0.1:8000/weights" -UseBasicParsing -TimeoutSec 2 | Out-Null
            $ready = $true; break
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $ready) { throw "Backend did not respond within 30 seconds." }
    Write-Host "    backend and worker ready" -ForegroundColor Green

    # ---- frontend, in this window (Ctrl+C stops it, then the backend below)
    Write-Host "==> Starting frontend on http://127.0.0.1:5173 (Ctrl+C to stop everything)" -ForegroundColor Cyan
    Push-Location web
    try {
        if ($NoBrowser) { npm.cmd run dev } else { npm.cmd run dev -- --open }
    } finally { Pop-Location }
}
finally {
    if ($backend -and -not $backend.HasExited) {
        # The worker notices the backend has gone and stops by itself: it finishes its current job
        # if it can within 30 seconds, otherwise puts it back in the queue for next time.
        Write-Host "==> Stopping backend and worker" -ForegroundColor Cyan
        Stop-Process -Id $backend.Id -Force -ErrorAction SilentlyContinue
    }
}
