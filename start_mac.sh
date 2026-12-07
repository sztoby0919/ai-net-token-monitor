#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if [ ! -d ".venv" ]; then
  echo "[AI Net & Token Monitor] Creating Python virtualenv (.venv)..."
  python3 -m venv .venv
fi

PY="$DIR/.venv/bin/python"
if ! "$PY" -c "import fastapi, uvicorn, psutil, httpx" >/dev/null 2>&1; then
  echo "[AI Net & Token Monitor] Installing dependencies..."
  "$PY" -m pip install --upgrade pip
  "$PY" -m pip install -r "$DIR/requirements.txt"
fi

export PYTHONPATH="$DIR/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1

exec "$PY" -m monitor "$@"
