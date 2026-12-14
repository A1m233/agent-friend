#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

# run.py checks architecture references before product stages. --plan only reports the plan.
# Neither entry point builds an installer or syncs Python for planning.
source scripts/_lib/python312.sh
build_python
exec "$BUILD_PYTHON" -B scripts/check/run.py "$@"
