#!/usr/bin/env bash
# Daily automated PostgreSQL backup: encrypted with age, copied off the server, failure alert, 14-day retention.
# Cron example (03:15 daily):
#   15 3 * * * cd /opt/printq && ./scripts/backup.sh >> /var/log/printq-backup.log 2>&1
#
# Encryption: set up once with ./scripts/backup_key.sh (puts BACKUP_AGE_RECIPIENT=age1... in .env; the matching
# private key is shown to the owner once and is NOT kept on the server). Backups are then written as
# printq_<time>.sql.gz.age and ONLY those encrypted files ever leave this server.

set -euo pipefail
umask 077   # backups hold password hashes, shop keys and customer phone numbers: owner-only files

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RECIPIENT="${BACKUP_AGE_RECIPIENT:-}"
if [ -n "${RECIPIENT}" ]; then EXT="sql.gz.age"; else EXT="sql.gz"; fi
OUT_FILE="${BACKUP_DIR}/printq_${STAMP}.${EXT}"
OUT_NAME="$(basename "${OUT_FILE}")"

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"
chmod 600 "${BACKUP_DIR}"/printq_* 2>/dev/null || true   # tighten backups made by older versions

alert_failure() {
  printq_alert "Daily DB backup FAILED at ${STAMP}" "$1"
}

# Encryption must never silently turn into plain text: a bad key setting or a missing tool is a failure.
if [ -n "${RECIPIENT}" ]; then
  if ! [[ "${RECIPIENT}" =~ ^age1[a-z0-9]{58}$ ]]; then
    alert_failure "BACKUP_AGE_RECIPIENT in .env is not a valid age public key (it must look like age1...). Nothing was backed up"
    exit 1
  fi
  if ! command -v age >/dev/null 2>&1; then
    alert_failure "the 'age' tool is not installed but backups must be encrypted. Install it: sudo apt-get install -y age"
    exit 1
  fi
fi

dump_database() {
  docker compose exec -T db pg_dump -U "${POSTGRES_USER:-printq}" -d "${POSTGRES_DB:-printq}" --no-owner --no-acl
}

# pipefail makes a failure of pg_dump, gzip or age fail the whole line; no plain-text dump is ever written to disk.
if [ -n "${RECIPIENT}" ]; then
  if ! dump_database | gzip -9 | age -r "${RECIPIENT}" > "${OUT_FILE}.tmp"; then
    rm -f "${OUT_FILE}.tmp"
    alert_failure "pg_dump / encryption exited non-zero"
    exit 1
  fi
elif ! dump_database | gzip -9 > "${OUT_FILE}.tmp"; then
  rm -f "${OUT_FILE}.tmp"
  alert_failure "pg_dump exited non-zero"
  exit 1
fi

if [ ! -s "${OUT_FILE}.tmp" ]; then
  rm -f "${OUT_FILE}.tmp"
  alert_failure "produced empty backup file"
  exit 1
fi

if [ -n "${RECIPIENT}" ] && ! head -c 21 "${OUT_FILE}.tmp" | grep -qa '^age-encryption.org/v1$'; then
  rm -f "${OUT_FILE}.tmp"
  alert_failure "the encrypted backup does not look like an age file"
  exit 1
fi

mv "${OUT_FILE}.tmp" "${OUT_FILE}"
# The checksum file holds only the file name (no folder), so it also verifies on an off-server copy.
( cd "${BACKUP_DIR}" && sha256sum "${OUT_NAME}" > "${OUT_NAME}.sha256" )

if [ -z "${RECIPIENT}" ]; then
  printq_alert "Backups are NOT encrypted" "run ./scripts/backup_key.sh once (one minute). Until then backups stay on this server only"
fi

# Encrypt backups made by older versions (plain .sql.gz) once a key exists, then remove the plain copy.
if [ -n "${RECIPIENT}" ]; then
  for old in "${BACKUP_DIR}"/printq_*.sql.gz; do
    [ -f "${old}" ] || continue
    old_name="$(basename "${old}")"
    if age -r "${RECIPIENT}" < "${old}" > "${old}.age.tmp" && [ -s "${old}.age.tmp" ]; then
      mv "${old}.age.tmp" "${old}.age"
      ( cd "${BACKUP_DIR}" && sha256sum "${old_name}.age" > "${old_name}.age.sha256" )
      rm -f "${old}" "${old}.sha256"
    else
      rm -f "${old}.age.tmp"
      alert_failure "could not encrypt the older backup ${old_name}; it was left as it is"
      exit 1
    fi
  done
fi

# Off-server copies (recommended for production): every configured target gets the ENCRYPTED file only.
#   OFFSITE_RCLONE_TARGET=r2:printq-backups/prod
#   OFFSITE_SSH_TARGET=backup@offsite.example:/srv/printq-backups/
#   OFFSITE_TELEGRAM=1        (free: sends the encrypted file to your Telegram chat, up to ~50 MB)
if [ -n "${OFFSITE_RCLONE_TARGET:-}" ] || [ -n "${OFFSITE_SSH_TARGET:-}" ] || [ "${OFFSITE_TELEGRAM:-}" = "1" ]; then
  if [ -z "${RECIPIENT}" ]; then
    alert_failure "off-server copy skipped: a backup is never sent off this server unencrypted. Run ./scripts/backup_key.sh once"
    exit 1
  fi
fi

if [ -n "${OFFSITE_RCLONE_TARGET:-}" ]; then
  if ! command -v rclone >/dev/null 2>&1 || ! rclone copy "${OUT_FILE}" "${OFFSITE_RCLONE_TARGET}" || ! rclone copy "${OUT_FILE}.sha256" "${OFFSITE_RCLONE_TARGET}"; then
    alert_failure "off-server rclone copy failed (${OFFSITE_RCLONE_TARGET})"
    exit 1
  fi
  echo "[backup] Off-server rclone OK -> ${OFFSITE_RCLONE_TARGET}"
fi

if [ -n "${OFFSITE_SSH_TARGET:-}" ]; then
  if ! rsync -az "${OUT_FILE}" "${OUT_FILE}.sha256" "${OFFSITE_SSH_TARGET}"; then
    alert_failure "off-server rsync copy failed (${OFFSITE_SSH_TARGET})"
    exit 1
  fi
  echo "[backup] Off-server rsync OK -> ${OFFSITE_SSH_TARGET}"
fi

if [ "${OFFSITE_TELEGRAM:-}" = "1" ]; then
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then
    alert_failure "OFFSITE_TELEGRAM=1 but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set in .env"
    exit 1
  fi
  SIZE="$(stat -c%s "${OUT_FILE}" 2>/dev/null || wc -c < "${OUT_FILE}")"
  if [ "${SIZE}" -gt "${TELEGRAM_MAX_FILE_BYTES:-45000000}" ]; then
    alert_failure "the backup is ${SIZE} bytes: too big to send through Telegram (limit about 50 MB). Set OFFSITE_RCLONE_TARGET or OFFSITE_SSH_TARGET instead"
    exit 1
  fi
  HASH="$(cut -d' ' -f1 "${OUT_FILE}.sha256")"
  if ! curl -fsS -m 180 -o /dev/null \
      --form-string "chat_id=${TELEGRAM_CHAT_ID}" \
      --form-string "caption=PrintQ encrypted backup ${OUT_NAME} sha256=${HASH}" \
      -F "document=@${OUT_FILE}" \
      "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendDocument"; then
    alert_failure "off-server Telegram copy failed"
    exit 1
  fi
  echo "[backup] Off-server Telegram OK -> chat ${TELEGRAM_CHAT_ID}"
fi

# Prune old backups
find "${BACKUP_DIR}" -maxdepth 1 -name "printq_*.sql.gz*" -mtime +"${RETENTION_DAYS}" -delete

echo "[backup] OK: ${OUT_FILE} ($(stat -c%s "${OUT_FILE}" 2>/dev/null || wc -c < "${OUT_FILE}") bytes)"
