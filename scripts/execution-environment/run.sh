#!/usr/bin/env bash
# dev passes --dev-storage to account for the fixed payload and temporary volumes.
set -euo pipefail
# Smoke includes offline Cua Driver MCP discovery, PDF/Office and isolated package writes.
cd "$(dirname "$0")/../.."
exec uv run python scripts/execution-environment/run.py "$@"
