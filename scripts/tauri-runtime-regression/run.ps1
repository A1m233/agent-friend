$ErrorActionPreference = "Stop"
# unit and stress select one managed target before invoking Cargo, honoring --target-dir.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python scripts/tauri-runtime-regression/run.py @args
exit $LASTEXITCODE
