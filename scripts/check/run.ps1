$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")

# --plan reports checks and advisory architecture matches. Execution verifies the knowledge base.
# Neither entry point builds an installer or syncs Python for planning.
. (Join-Path $PSScriptRoot "..\_lib\python312.ps1")
$checkPython = Get-BuildPython
& $checkPython -B scripts/check/run.py @args
exit $LASTEXITCODE
