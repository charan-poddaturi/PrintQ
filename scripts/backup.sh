#!/usr/bin/env bash
# Daily automated PostgreSQL backup + failure alert + 14-day retention.
# Cron example (03:15 daily):
#   15 3 * * * cd /opt/printq && ./scripts/backup.sh >> /var/log/printq-backup.log 2>&1

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/printq_${STAMP}.sql.gz"

mkdir -p "${BACKUP_DIR}"

alert_failure() {
  local msg="[PrintQ ALERT] Daily DB backup FAILED at ${STAMP}: $1"
  echo "$msg" >&2
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    curl -fsS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=${msg}" >/dev/null || true
  fi
  if [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
    curl -fsS -X POST "${ALERT_WEBHOOK_URL}" \
      -H "Content-Type: application/json" \
      -d "{\"alert_key\":\"backup_failed\",\"title\":\"Backup failed\",\"detail\":\"$1\"}" >/dev/null || true
  fi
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
