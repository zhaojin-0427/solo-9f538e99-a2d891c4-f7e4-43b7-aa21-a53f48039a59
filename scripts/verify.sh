#!/usr/bin/env bash
# One-command verification: unit tests + golden references + semantic oracle +
# HTTP API smoke + 300 MB / 64 MiB memory check.
#
# Environment knobs:
#   SKIP_LARGE=1      skip the 300 MB stress test
#   SKIP_API=1        skip booting the HTTP server
#   LARGE_BYTES=N     override stress-log size (e.g. 20000000)
#   SOLO_CHECK_OUTPUT_DIR=DIR  where large artifacts/temp outputs go
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
export PYTHONUNBUFFERED=1

PY="${PYTHON:-python3}"

echo "==> Python: $(${PY} --version 2>&1)"
echo "==> Regenerating deterministic fixtures (logs + manifest)"
"${PY}" tools/build_fixtures.py

echo "==> Running full verification"
exec "${PY}" tools/verify.py "$@"
