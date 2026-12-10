#!/usr/bin/env bash
# Start the service locally with keys from .env (port 7860).
set -a; [ -f .env ] && . ./.env; set +a
export COMPILE_CACHE_FILE="${COMPILE_CACHE_FILE:-.cache/compile_cache.json}"
mkdir -p .cache
exec ./.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-7860}" --workers 1
