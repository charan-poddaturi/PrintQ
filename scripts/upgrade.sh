#!/usr/bin/env bash
# One-command zero-guesswork VPS upgrade.
# Usage: ./scripts/upgrade.sh [branch]

set -euo pipefail

BRANCH="${1:-slow-network}"

echo "[1/5] Taking pre-upgrade database backup..."
./scripts/backup.sh || echo "[warn] Backup skipped/failed (continuing if fresh setup)"

echo "[2/5] Pulling latest code (${BRANCH})..."
git fetch origin "${BRANCH}"
git checkout "${BRANCH}"
git pull --ff-only origin "${BRANCH}"

echo "[3/5] Rebuilding containers..."
docker compose build api worker

echo "[4/5] Running Alembic database migrations..."
docker compose run --rm migrate

echo "[5/5] Restarting services..."
docker compose up -d --remove-orphans
docker compose ps
echo "Upgrade complete!"
