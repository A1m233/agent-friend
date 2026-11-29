#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
# Isolated model double for scheduled requests and live chat steering.
exec uv run python scripts/scheduled-request-desktop/run.py "$@"
