#!/usr/bin/env bash
# unit and stress select one managed target before invoking Cargo, honoring --target-dir.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec uv run python scripts/tauri-runtime-regression/run.py "$@"
