#!/usr/bin/env bash
# Idempotent Linux bootstrap script for Automated-Social-Media.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo ""
echo "=== Media Platform Bootstrap (Linux) ==="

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

mkdir -p scratch .cache/models

echo "[..] Syncing Python 3.12 environment via uv..."
uv sync

echo "[..] Starting local Data Plane (PostgreSQL 16 + MinIO)..."
docker compose --env-file .env -f docker/docker-compose.infra.yml up -d

echo "[..] Running unit test suite..."
uv run pytest tests/unit

echo ""
echo "[DONE] Bootstrap complete. Postgres (5432) and MinIO (9000 / Console 9001) are up."
