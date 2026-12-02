$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
# Smoke exercises the shared read-only PDF/Office baseline and isolated package writes offline.
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python scripts/execution-environment/run.py @args
exit $LASTEXITCODE
