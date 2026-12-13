#!/usr/bin/env bash
# installed-evidence and first-chat use governed Windows installer-smoke candidates.
# first-chat --check-optimistic adds separate restore and new-chat observations.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec uv run python scripts/startup-profile/run.py "$@"
