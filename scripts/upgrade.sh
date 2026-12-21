#!/usr/bin/env bash
# One-command zero-guesswork VPS upgrade.
# Usage: ./scripts/upgrade.sh [--first-install] [branch]
#   With no branch it upgrades the branch this server is already on (never jumps to another one).

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env

FIRST_INSTALL=false
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
if [ -z "${BRANCH}" ] || [ "${BRANCH}" = "HEAD" ]; then BRANCH="main"; fi

for arg in "$@"; do
  case "${arg}" in
    --first-install)
      FIRST_INSTALL=true
      ;;
    *)
      BRANCH="${arg}"
      ;;
  esac
done

if [ "${FIRST_INSTALL}" = "true" ]; then
  echo "[1/5] First install (--first-install) — skipping pre-upgrade database backup."
else
  echo "[1/5] Taking pre-upgrade database backup..."
  if ! ./scripts/backup.sh; then
    echo "[error] Pre-upgrade backup failed; aborting upgrade. Pass --first-install only for initial setup." >&2
    exit 1
  fi
fi

echo "[2/5] Pulling latest code (${BRANCH})..."
git fetch origin "${BRANCH}"
git checkout "${BRANCH}"
git pull --ff-only origin "${BRANCH}"

echo "[3/5] Rebuilding containers..."
# Build every service: "migrate" has its own image and must get the new migrations too.
docker compose build

echo "[4/5] Running Alembic database migrations..."
docker compose run --rm migrate

echo "[5/5] Restarting services..."
docker compose up -d --remove-orphans
docker compose ps

# Keep the backup schedule current on servers installed before it changed (idempotent), and remind once about encryption.
if ! ./scripts/install_cron.sh; then
  echo "[warn] could not refresh the backup schedule; run ./scripts/install_cron.sh yourself" >&2
fi
if [ -z "${BACKUP_AGE_RECIPIENT:-}" ]; then
  echo "[reminder] Backups are not encrypted yet. Run once: ./scripts/backup_key.sh"
fi
echo "Upgrade complete!"
