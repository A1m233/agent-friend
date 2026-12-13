$ErrorActionPreference = "Stop"
# installed-evidence and first-chat use governed Windows installer-smoke candidates.
# first-chat --check-optimistic adds separate restore and new-chat observations.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python scripts/startup-profile/run.py @args
exit $LASTEXITCODE
