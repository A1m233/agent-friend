#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

# Planning reports final package evidence separately. It never builds an installer or syncs Python.
source scripts/_lib/python312.sh
build_python
exec "$BUILD_PYTHON" -B scripts/check/run.py "$@"
