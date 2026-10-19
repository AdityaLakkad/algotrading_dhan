#!/usr/bin/env bash
# Start the IOF Live Monitor. Creates its own venv on first run.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/streamlit ]; then
  if command -v uv >/dev/null; then
    uv venv .venv -q && uv pip install --python .venv/bin/python -q -r requirements.txt
  else
    python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt
  fi
fi
exec .venv/bin/python serve.py --server.headless true --server.port "${MONITOR_PORT:-8501}" "$@"
