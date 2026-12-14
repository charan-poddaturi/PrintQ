#!/usr/bin/env bash
# Weekly/on-demand restore verification: restores the latest backup into an
# isolated temporary Postgres database and verifies critical tables + row counts.

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env
trap 'printq_alert "Weekly restore test FAILED" "see backups/cron.log on the server"' ERR

BACKUP_DIR="${BACKUP_DIR:-./backups}"
LATEST_GZ="$(ls -1t "${BACKUP_DIR}"/printq_*.sql.gz 2>/dev/null | head -n 1 || true)"

if [ -z "${LATEST_GZ}" ]; then
  echo "[restore_test] No backup .sql.gz found in ${BACKUP_DIR}" >&2
  printq_alert "Restore test FAILED" "no backup file found in ${BACKUP_DIR} - the daily backup may not be running"
  exit 1
fi

if [ -f "${LATEST_GZ}.sha256" ]; then
  sha256sum -c "${LATEST_GZ}.sha256"
fi

RESTORE_DB="printq_restore_verify"
PGUSER="${POSTGRES_USER:-printq}"

docker compose exec -T db psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${RESTORE_DB};"
docker compose exec -T db psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${RESTORE_DB};"
gunzip -c "${LATEST_GZ}" | docker compose exec -T db psql -U "${PGUSER}" -d "${RESTORE_DB}" -v ON_ERROR_STOP=1 >/dev/null

docker compose exec -T db psql -U "${PGUSER}" -d "${RESTORE_DB}" -t -A -c \
  "SELECT 'shops=' || COUNT(*) FROM shops UNION ALL SELECT 'jobs=' || COUNT(*) FROM jobs UNION ALL SELECT 'commission_ledger=' || COUNT(*) FROM commission_ledger;"

docker compose exec -T db psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${RESTORE_DB};"
echo "[restore_test] PASSED using ${LATEST_GZ}"
