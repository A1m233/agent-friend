$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")

# Planning reports final package evidence separately. It never builds an installer or syncs Python.
. (Join-Path $PSScriptRoot "..\_lib\python312.ps1")
$checkPython = Get-BuildPython
& $checkPython -B scripts/check/run.py @args
exit $LASTEXITCODE
