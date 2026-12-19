#!/usr/bin/env bash
# Daily automated PostgreSQL backup + failure alert + 14-day retention.
# Cron example (03:15 daily):
#   15 3 * * * cd /opt/printq && ./scripts/backup.sh >> /var/log/printq-backup.log 2>&1

set -euo pipefail
umask 077   # backups hold password hashes, shop keys and customer phone numbers: owner-only files

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/printq_${STAMP}.sql.gz"

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"
chmod 600 "${BACKUP_DIR}"/printq_* 2>/dev/null || true   # tighten backups made by older versions

alert_failure() {
  printq_alert "Daily DB backup FAILED at ${STAMP}" "$1"
}

if ! docker compose exec -T db pg_dump -U "${POSTGRES_USER:-printq}" -d "${POSTGRES_DB:-printq}" --no-owner --no-acl | gzip -9 > "${OUT_FILE}.tmp"; then
  rm -f "${OUT_FILE}.tmp"
  alert_failure "pg_dump exited non-zero"
  exit 1
fi

if [ ! -s "${OUT_FILE}.tmp" ]; then
  rm -f "${OUT_FILE}.tmp"
  alert_failure "produced empty backup file"
  exit 1
fi

mv "${OUT_FILE}.tmp" "${OUT_FILE}"
sha256sum "${OUT_FILE}" > "${OUT_FILE}.sha256"

# Optional off-server replication (recommended for production VPS)
# Configure either:
#   OFFSITE_RCLONE_TARGET=r2:printq-backups/prod
#   OFFSITE_SSH_TARGET=backup@offsite.example:/srv/printq-backups/
if [ -n "${OFFSITE_RCLONE_TARGET:-}" ]; then
  if ! command -v rclone >/dev/null 2>&1 || ! rclone copy "${OUT_FILE}" "${OFFSITE_RCLONE_TARGET}" || ! rclone copy "${OUT_FILE}.sha256" "${OFFSITE_RCLONE_TARGET}"; then
    alert_failure "off-server rclone copy failed (${OFFSITE_RCLONE_TARGET})"
    exit 1
  fi
  echo "[backup] Off-server rclone OK -> ${OFFSITE_RCLONE_TARGET}"
elif [ -n "${OFFSITE_SSH_TARGET:-}" ]; then
  if ! rsync -az "${OUT_FILE}" "${OUT_FILE}.sha256" "${OFFSITE_SSH_TARGET}"; then
    alert_failure "off-server rsync copy failed (${OFFSITE_SSH_TARGET})"
    exit 1
  fi
  echo "[backup] Off-server rsync OK -> ${OFFSITE_SSH_TARGET}"
fi

# Prune old backups
find "${BACKUP_DIR}" -maxdepth 1 -name "printq_*.sql.gz*" -mtime +"${RETENTION_DAYS}" -delete

echo "[backup] OK: ${OUT_FILE} ($(stat -c%s "${OUT_FILE}" 2>/dev/null || wc -c < "${OUT_FILE}") bytes)"
