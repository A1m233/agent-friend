#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

# --plan reports checks and advisory architecture matches. Execution verifies the knowledge base.
# Neither entry point builds an installer or syncs Python for planning.
source scripts/_lib/python312.sh
build_python
exec "$BUILD_PYTHON" -B scripts/check/run.py "$@"
