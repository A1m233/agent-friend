#!/usr/bin/env bash
# The launcher has a dedicated build target. dev receives its own lease-bound copy.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec uv run python scripts/desktop-application/run.py "$@"
