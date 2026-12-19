$ErrorActionPreference = "Stop"
# dev passes --dev-storage to reserve the fixed cache volume only for cold preparation.
# home-smoke --home PATH --report FILE verifies Windows host ACL recovery without provisioning.
# lifecycle-probe --report NEW_FILE observes isolated host/RPC behavior, not sandbox readiness.
# host-lifecycle-probe --report NEW_FILE checks real host commands, cross-session Job isolation and workspace leases.
# workspace-reboot-probe --case prepare|verify checks synthetic leases across a user restart.
# The reboot probe restores only its own environment keys, preserving unrelated empty values.
# workspace-probe --report NEW_FILE checks disposable workspaces with an existing sandbox identity.
# workspace-probe --case safety|descendant selects separate native boundary checks.
# workspace-probe --case production checks the shipped worker source and host cleanup.
# workspace-probe --case workflow checks public commands while an old sibling stays private.
# --case reliability checks host/sandbox admission and service reopen without screenshots or MAA.
# --case reliability-capture adds one 64x64 capture and image read, never MAA.
# MAA dry-run errors 10013 and 11001 verify launch only, not the task plan.
# workspace-admin-probe --report NEW_FILE inspects installer-smoke workspace recovery prerequisites.
# Its Windows prepare-fixture case requires protected recovery state and ticket directories.
# Count fixtures only demonstrate local denial. They cannot trigger administrator recovery.
# After four desktop commands, python_healthy checks the managed alias and a fifth counter.
# Desktop waits for this launch's payload verification (300s total), then its owned CDP.
# Startup failures preserve the primary error and cleanup of the shell's Windows Job.
# The host prepares one counter per phase without changing the private directory's permissions.
# workspace-failure-lifecycle-probe requires the pinned installer-smoke candidate and live guard.
# workspace-build-guard --doctor-build-id ID diagnoses only a registered failed smoke stage.
# --capture-native observes only that doctor; --capture-dump additionally keeps a private crash dump.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")

# The guarded installer smoke actions use the locked packaging and Windows identity tools.
$guardedActions = @(
    "workspace-build-guard",
    "workspace-identity-guard",
    "workspace-desktop-probe",
    "workspace-failure-lifecycle-probe"
)
if ($args.Count -gt 0 -and $args[0] -in $guardedActions) {
    & uv run --group package --group memory-retrieval-benchmark python scripts/command-runtime/run.py @args
} else {
    & uv run python scripts/command-runtime/run.py @args
}
exit $LASTEXITCODE
