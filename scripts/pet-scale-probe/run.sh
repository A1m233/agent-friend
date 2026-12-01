#!/usr/bin/env bash
set -euo pipefail
# --menu-replay runs a temporary Tauri component/DPR fixture; see README.md.
cd "$(dirname "$0")/../.."
exec uv run python scripts/pet-scale-probe/run.py "$@"
