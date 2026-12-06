<#
.SYNOPSIS
  Starts the local demo of the two models (cost and complexity) at http://127.0.0.1:8060.
  Press Ctrl+C to stop it.

.DESCRIPTION
  Trains both models on claims injured before the holdout year (about a minute), then opens the
  page. No dashboard, database or frontend build is needed. Everything runs on this machine only.
  Run scripts\setup.ps1 once first on a new machine. It can be started from any folder.

.EXAMPLE
  .\scripts\run-model-demo.ps1
  .\scripts\run-model-demo.ps1 -HoldoutYear 2023
  .\scripts\run-model-demo.ps1 -ShowDescriptions     # show real claims' descriptions (mind screen sharing)

  If PowerShell blocks scripts, run:
  powershell -ExecutionPolicy Bypass -File .\scripts\run-model-demo.ps1
#>
param(
    [int]$HoldoutYear = 2024,
    [int]$Port = 8060,
    [switch]$ShowDescriptions,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent   # the repository (this script lives in scripts\)
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "Python virtual environment not found at $py. Run scripts\setup.ps1 first." }
if (-not (Test-Path "data\clean\features.parquet")) {
    throw "Cleaned data not found. Run scripts\setup.ps1 -Prepare (or scripts\run-dashboard.ps1 once)."
}
$demoArgs = @("models\model-demo\demo.py", "--holdout-year", $HoldoutYear, "--port", $Port)
if ($ShowDescriptions) { $demoArgs += "--show-descriptions" }
if ($NoBrowser) { $demoArgs += "--no-browser" }
& $py @demoArgs
