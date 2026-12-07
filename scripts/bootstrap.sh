#!/usr/bin/env bash
# Idempotent Linux/macOS bootstrap script for Automated-Social-Media.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo ""
echo "=== Media Platform Bootstrap (Linux/macOS) ==="

for cmd in python3 uv docker ffmpeg; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "[FAIL] Required binary '$cmd' not found on PATH." >&2
    exit 1
  fi
done

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[OK] Created .env from .env.example (edit secrets as needed)."
else
  echo "[OK] Preserved existing .env file."
fi

mkdir -p scratch .cache/models .cache/local_objects

UV_ACTIVE_FLAG=()
if [ -n "${VIRTUAL_ENV:-}" ]; then
  UV_ACTIVE_FLAG+=(--active)
fi

UV_SYNC_FLAGS=("${UV_ACTIVE_FLAG[@]}")
if [ -f "uv.lock" ]; then
  UV_SYNC_FLAGS+=(--frozen)
fi

echo "[..] Syncing Python 3.12 environment via uv..."
uv sync "${UV_SYNC_FLAGS[@]}"

echo "[..] Starting local Data Plane (PostgreSQL 16 + MinIO) and waiting for healthchecks..."
docker compose --env-file .env -f docker/docker-compose.infra.yml up -d --wait

echo "[..] Applying PostgreSQL Alembic migrations..."
uv run "${UV_ACTIVE_FLAG[@]}" alembic upgrade head

echo "[..] Running unit and security test suites..."
uv run "${UV_ACTIVE_FLAG[@]}" pytest tests/unit tests/security

echo ""
echo "[DONE] Bootstrap verified. Postgres (127.0.0.1:5432), MinIO (127.0.0.1:9000), and migrations are ready."
