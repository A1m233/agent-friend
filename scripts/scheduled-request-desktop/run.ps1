$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
# Isolated model double for scheduled requests and live chat steering.
uv run python scripts/scheduled-request-desktop/run.py @args
exit $LASTEXITCODE
