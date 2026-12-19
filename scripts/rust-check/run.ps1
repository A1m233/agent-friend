$ErrorActionPreference = "Stop"
# Both stages share one admitted Cargo target, including a user-supplied CARGO_TARGET_DIR.
# Windows test harnesses receive Common Controls v6 through the shared Python runner.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
. (Join-Path $PSScriptRoot "..\_lib\python312.ps1")
$python = Get-BuildPython
& $python -B (Join-Path $PSScriptRoot "run.py") @args
exit $LASTEXITCODE
