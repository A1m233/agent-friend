$ErrorActionPreference = "Stop"
# Build admission reclaims eligible caches before trying authorized fallback roots.
# Exact build IDs bind resume. artifact-close-validation requires confirmed dependency release.
# Runtime doctor includes offline PNG/JPEG/WebP decoding and snapshot verification.
# Staging verifies the pinned Cua Driver and notices. Doctor checks stdio MCP discovery offline.
# Frozen doctor and build-identity emit UTF-8 on both output streams.
# It also verifies bounded sandbox recovery and unknown-start no-replay behavior.
# Session uploads are verified, copied, reopened, and cleaned offline by runtime doctor.
# Scheduled inputs verify fixed targets and durable request interruption without model calls.
# QQ approval smoke uses local transport only; real client acceptance remains separate.
# Runtime doctor also exercises Windows read-ACL preparation and reuse on a temporary directory.
# Runtime doctor executes the real sandbox repair probe, including identity and both access modes.
# On Windows it compares two fresh machine-bound kernel boot observations.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location (Join-Path $PSScriptRoot "..\..")
# Local-test builds and installer smoke use a private source checkout.
# Compare with origin/main. A new matrix protocol may remeasure a retained v2 candidate.
# Windows checkout cleanup enables long paths for that Git command only.
# Skill command failures include the runtime's sanitized diagnostic facts.
# Installer smoke reports scenario progress and fails any normal installer run exceeding 600s.
# Stable builds pin freshly fetched origin/main. release-verify checks existing artifacts offline.
# Installer/all --release require --release-notes PATH and protected update signing credentials.
# Package writes preflight shell paths and relay through same-user Explorer if redirected.
# The normal host repeats all checks; AppData overrides remain rejected.
# Runtime builds enforce Guide provenance, companion hashes, and non-mutating helper load smoke.
. (Join-Path $PSScriptRoot "..\_lib\python312.ps1")
$python = Get-BuildPython
& $python -B (Join-Path $PSScriptRoot "dispatch.py") @args
exit $LASTEXITCODE
