#!/usr/bin/env bash
# One command, cold start: ./run.sh
# Creates a virtualenv, starts the two local external sources (BazaarPulse site, partner API),
# refreshes all data, and serves the control tower on http://localhost:8000.
set -euo pipefail
cd "$(dirname "$0")"

DB="${KESTREL_DB:-data/kestrel_ops.db}"
if [[ ! -f "$DB" ]]; then
  echo "kestrel_ops.db not found at $DB."
  echo "Copy it to data/kestrel_ops.db or run: KESTREL_DB=/path/to/kestrel_ops.db ./run.sh"
  exit 1
fi
export KESTREL_DB="$DB"

PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  for c in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] < (3,15) else 1)'; then PY="$c"; break; fi
  done
fi
[[ -z "$PY" ]] && { echo "Need Python 3.10-3.14 (set PYTHON=/path/to/python)"; exit 1; }

if [[ ! -x .venv/bin/python ]]; then
  echo "Creating virtualenv with $PY"
  "$PY" -m venv .venv
fi
.venv/bin/pip install -q --disable-pip-version-check -r requirements.txt

PIDS=()
cleanup() { for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM

mkdir -p build
if ! curl -sf http://localhost:8080/robots.txt >/dev/null; then
  (cd bazaarpulse_site && ../.venv/bin/python -m http.server 8080 >../build/bazaarpulse.log 2>&1) &
  PIDS+=($!)
fi
if ! curl -sf http://localhost:8088/v1/health >/dev/null; then
  .venv/bin/python partner_api/server.py >build/partner_api.log 2>&1 &
  PIDS+=($!)
fi
for i in $(seq 1 30); do
  curl -sf http://localhost:8080/robots.txt >/dev/null && curl -sf http://localhost:8088/v1/health >/dev/null && break
  sleep 0.5
done

.venv/bin/python -m controltower.pipeline "$@"
echo
echo "Open http://localhost:${CT_PORT:-8000}   (Ctrl-C to stop)"
.venv/bin/python -m controltower.app
