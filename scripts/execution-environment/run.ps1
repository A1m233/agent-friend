$ErrorActionPreference = "Stop"
# dev passes --dev-storage to account for the fixed payload and temporary volumes.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
# Smoke includes offline Cua Driver MCP discovery, PDF/Office and isolated package writes.
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python scripts/execution-environment/run.py @args
exit $LASTEXITCODE
