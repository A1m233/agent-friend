$ErrorActionPreference = "Stop"
# home-smoke --home PATH --report FILE verifies Windows host ACL recovery without provisioning.
# lifecycle-probe --report NEW_FILE observes isolated host/RPC behavior, not sandbox readiness.
# workspace-probe --report NEW_FILE checks disposable workspaces with an existing sandbox identity.
# workspace-probe --case safety|descendant selects separate native boundary checks.
# workspace-probe --case production checks the shipped worker source and host cleanup.
# workspace-probe --case workflow checks public commands and confirmed recovery end to end.
# MAA dry-run errors 10013 and 11001 verify launch only, not the task plan.
# workspace-admin-probe --report NEW_FILE inspects installer-smoke workspace recovery prerequisites.
# Its Windows prepare-fixture case requires protected recovery state and ticket directories.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")

& uv run python scripts/command-runtime/run.py @args
exit $LASTEXITCODE
