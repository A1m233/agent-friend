$ErrorActionPreference = "Stop"
# installed-evidence and first-chat use governed Windows installer-smoke candidates.
# first-chat --check-optimistic adds separate restore and new-chat observations.
# first-chat --check-recovery checks a legacy migration block and a healthy restart.
# first-chat --check-migration adds an isolated export/import and backup round trip.
# first-chat --check-service-recovery interrupts only the owned isolated services.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python scripts/startup-profile/run.py @args
exit $LASTEXITCODE
