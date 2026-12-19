$ErrorActionPreference = "Stop"
# The launcher has a dedicated build target. dev receives its own lease-bound copy.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
& uv run python (Join-Path $PSScriptRoot "run.py") @args
exit $LASTEXITCODE
