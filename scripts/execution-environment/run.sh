#!/usr/bin/env bash
set -euo pipefail
# Smoke exercises the shared read-only PDF/Office baseline and isolated package writes offline.
cd "$(dirname "$0")/../.."
exec uv run python scripts/execution-environment/run.py "$@"
