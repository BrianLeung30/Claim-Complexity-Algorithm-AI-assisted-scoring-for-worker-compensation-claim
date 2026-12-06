<#
.SYNOPSIS
  One-time setup of a new Windows machine for the claims project. Safe to run again: it skips
  whatever is already in place.

.DESCRIPTION
  1. Finds Python 3.11 or newer and creates the virtual environment (.venv).
  2. Installs the Python packages: PyTorch (CPU build) and both requirements files.
  3. Finds Node 20.19 or newer and installs the frontend packages (web\node_modules).
     Node is needed only for the dashboard; the model demo works without it.
  4. Checks that the confidential data files are in place. It never downloads or copies data:
     get them through Penser's approved channel and save them under data\.
  5. Database: creates .env with new random database passwords (first run only; never commit
     it), checks Docker Desktop, starts PostgreSQL (docker compose) and runs the migrations.
     Needed for the dashboard only; the model demo works without it.
  6. With -Prepare, also builds the cleaned data, trains both models and loads the database,
     so the first run of the dashboard starts straight away. This downloads the Industry-BERT
     description model once from Hugging Face (about 0.9 GB; model files only, no claim data is
     sent) and takes several minutes on a laptop CPU.

  It can be started from any folder; paths are relative to the repository.

.EXAMPLE
  .\scripts\setup.ps1                 # Python, packages, frontend, data check, database
  .\scripts\setup.ps1 -Prepare        # ...and build data, train both models, load the database
  .\scripts\setup.ps1 -Recreate       # delete and rebuild .venv first
  .\scripts\setup.ps1 -SkipFrontend   # model demo only (no Node needed)

  If PowerShell blocks scripts, run:
  powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
#>
param(
    [switch]$Prepare,
    [switch]$Recreate,
    [switch]$SkipFrontend
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent   # the repository (this script lives in scripts\)
Set-Location $root

$MinPython = [version]"3.11"
$MinNode = [version]"20.19"
$TorchVersion = "2.15.0"                    # keep in step with models\expected-payout-model\requirements.txt
$problems = @()

function Write-Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Write-Ok($text) { Write-Host "    $text" -ForegroundColor Green }
function Write-Warn($text) { Write-Host "    $text" -ForegroundColor Yellow }
function Invoke-Native($what, [scriptblock]$cmd) {
    & $cmd
    if ($LASTEXITCODE -ne 0) { throw "Failed: $what (exit code $LASTEXITCODE)" }
}

# ------------------------------------------------------------------ 1. Python and .venv
Write-Step "Python"
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
if ($Recreate -and (Test-Path ".venv")) {
    Write-Warn "Removing the existing .venv"
    Remove-Item -Recurse -Force ".venv"
}
if (-not (Test-Path $venvPy)) {
    # the Python launcher (py) knows every installed version; fall back to python on PATH
    $candidates = @(@("py", "-3.13"), @("py", "-3.12"), @("py", "-3.11"), @("python"))
    $base = $null
    foreach ($c in $candidates) {
        if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
        $extra = @($c | Select-Object -Skip 1)
        $ErrorActionPreference = "Continue"
        $v = & $c[0] @extra -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        $ErrorActionPreference = "Stop"
        if ($LASTEXITCODE -eq 0 -and $v -and [version]$v -ge $MinPython) { $base = $c; break }
    }
    if (-not $base) {
        throw "Python $MinPython or newer not found. Install it from https://www.python.org (tick 'Add python.exe to PATH'), then run this script again."
    }
    $baseExtra = @($base | Select-Object -Skip 1)
    Write-Ok "Using $($base -join ' ') to create .venv"
    Invoke-Native "creating .venv" { & $base[0] @baseExtra -m venv .venv }
} else {
    Write-Ok ".venv already exists (use -Recreate to rebuild it)"
}
$ver = & $venvPy -c "import sys; print('%d.%d.%d' % sys.version_info[:3])"
Write-Ok "Python $ver in .venv"

# ------------------------------------------------------------------ 2. Python packages
Write-Step "Python packages (a few minutes the first time)"
Invoke-Native "upgrading pip" { & $venvPy -m pip install --quiet --upgrade pip }
$ErrorActionPreference = "Continue"
$haveTorch = & $venvPy -c "import torch; print(torch.__version__.split('+')[0])" 2>$null
$ErrorActionPreference = "Stop"
if ($haveTorch -ne $TorchVersion) {
    # CPU-only build: much smaller download; the models run on CPU
    Invoke-Native "installing PyTorch (CPU)" {
        & $venvPy -m pip install --quiet "torch==$TorchVersion" --index-url https://download.pytorch.org/whl/cpu
    }
}
Invoke-Native "installing requirements.txt" { & $venvPy -m pip install --quiet -r requirements.txt }
Invoke-Native "installing model requirements" {
    & $venvPy -m pip install --quiet -r models\expected-payout-model\requirements.txt
}
Invoke-Native "checking imports" { & $venvPy -c "import alembic, dotenv, fastapi, lightgbm, pandas, psycopg, torch, transformers, yaml" }
Write-Ok "Python packages installed"

# ------------------------------------------------------------------ 3. Node and frontend
if ($SkipFrontend) {
    Write-Step "Frontend skipped (-SkipFrontend): the model demo works without it"
} else {
    Write-Step "Node and frontend packages"
    $nodeDir = Join-Path $env:LOCALAPPDATA "nodejs"   # a per-user Node install also works
    if (Test-Path (Join-Path $nodeDir "node.exe")) { $env:Path = "$nodeDir;$env:Path" }
    if (-not (Get-Command node.exe -ErrorAction SilentlyContinue)) {
        $problems += "Node $MinNode or newer not found: install it from https://nodejs.org (needed for the dashboard only), then run this script again."
        Write-Warn "Node not found (needed for the dashboard only)"
    } else {
        $nodeVer = [version]((& node.exe --version).TrimStart("v"))
        if ($nodeVer -lt $MinNode) {
            $problems += "Node $nodeVer is too old: install $MinNode or newer from https://nodejs.org."
            Write-Warn "Node $nodeVer is too old (need $MinNode or newer)"
        } else {
            Write-Ok "Node $nodeVer"
            Push-Location web
            try {
                # npm ci installs exactly the versions in package-lock.json
                Invoke-Native "installing frontend packages" { npm.cmd ci --no-audit --no-fund }
            } finally { Pop-Location }
            Write-Ok "Frontend packages installed"
        }
    }
}

# ------------------------------------------------------------------ 4. Data (never downloaded or copied)
Write-Step "Data files (confidential; not in git)"
$raw = @("data\CombinedData.csv", "data\raw\CombinedData.csv") | Where-Object { Test-Path $_ } | Select-Object -First 1
$cleaned = Test-Path "data\clean\features.parquet"
if ($raw) { Write-Ok "Extract found: $raw" }
elseif ($cleaned) { Write-Ok "Cleaned data found (data\clean); the raw extract is only needed to rebuild it" }
else { $problems += "Claims extract missing: save it as data\CombinedData.csv (from Penser, through the approved channel)." }
if (Test-Path "data\identifier_masks.yaml") { Write-Ok "Identifier mask list found" }
elseif (-not $cleaned) {
    $problems += "Identifier mask list missing: save it as data\identifier_masks.yaml (from the data owner; never commit it). Cleaning stops without it."
}

# ------------------------------------------------------------------ 5. Database (PostgreSQL in Docker)
Write-Step "Database (PostgreSQL in Docker)"
if (Test-Path ".env") {
    Write-Ok ".env already exists (database settings; never commit it)"
} else {
    Invoke-Native "creating .env" { & $venvPy cli.py init-env }
    Write-Ok "Created .env with new random database passwords (never commit it)"
}
$dbReady = $false
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $problems += "Docker not found: install Docker Desktop (https://www.docker.com/products/docker-desktop/), start it, then run this script again. Needed for the dashboard only."
    Write-Warn "Docker not found (needed for the dashboard only)"
} else {
    $ErrorActionPreference = "Continue"
    docker info *> $null
    $dockerUp = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"
    if (-not $dockerUp) {
        $problems += "Docker Desktop is not running: start it, then run this script again."
        Write-Warn "Docker Desktop is not running"
    } else {
        # first start creates the database and its two roles from .env; later starts reuse them
        Invoke-Native "starting PostgreSQL" { docker compose up -d --wait }
        Invoke-Native "running database migrations" { & $venvPy -m alembic upgrade head }
        Write-Ok "PostgreSQL is running and its schema is up to date"
        $dbReady = $true
    }
}

# ------------------------------------------------------------------ 6. Optional: build everything now
if ($Prepare) {
    if ($problems | Where-Object { $_ -like "*extract missing*" -or $_ -like "*mask list missing*" }) {
        throw "Cannot -Prepare: data files are missing (see above)."
    }
    if (-not $dbReady) {
        throw "Cannot -Prepare: the database is not running (see above)."
    }
    if ($raw -and -not $cleaned) {
        Write-Step "Building cleaned data from $raw"
        Invoke-Native "building cleaned data" { & $venvPy cli.py all --raw $raw }
    }
    Write-Step "Training the cost model (a few minutes; downloads Industry-BERT the first time)"
    Invoke-Native "training the cost model" { & $venvPy cli.py train-cost-model }
    Write-Step "Training the complexity model (a few minutes)"
    Invoke-Native "training the complexity model" { & $venvPy cli.py train-complexity-model }
    Write-Step "Loading the dashboard database (an existing one is backed up to data\backups first)"
    Invoke-Native "loading the database" { & $venvPy cli.py init-db --fresh }
}

# ------------------------------------------------------------------ summary
Write-Host ""
if ($problems.Count) {
    Write-Host "Setup finished with things to fix:" -ForegroundColor Yellow
    $problems | ForEach-Object { Write-Host "  - $_" -ForegroundColor Yellow }
} else {
    Write-Host "Setup complete." -ForegroundColor Green
}
Write-Host "Next:"
Write-Host "  .\scripts\run-model-demo.ps1    # the two models (http://127.0.0.1:8060)"
if (-not $SkipFrontend) { Write-Host "  .\scripts\run-dashboard.ps1     # the full dashboard (http://127.0.0.1:5173)" }
