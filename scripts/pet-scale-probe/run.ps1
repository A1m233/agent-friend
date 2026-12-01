$ErrorActionPreference = "Stop"
# --menu-replay runs a temporary Tauri component/DPR fixture; see README.md.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
uv run python scripts/pet-scale-probe/run.py @args
exit $LASTEXITCODE
