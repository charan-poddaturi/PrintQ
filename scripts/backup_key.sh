#!/usr/bin/env bash
# One-time setup of backup encryption (run once; vps_setup.sh does it for new servers).
#
#   ./scripts/backup_key.sh
#
# Makes a key pair with `age`. The PUBLIC key goes into .env (BACKUP_AGE_RECIPIENT) so backup.sh can encrypt.
# The PRIVATE key is shown ONCE on screen and is NOT kept on this server: save it in your password manager
# and one more safe place. Without it the backups cannot be restored (by anyone, including us).
# Safe to run again: it never replaces an existing key (older backups would become unreadable).
set -euo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env
ENV_FILE=./.env

if [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
  echo "[backup_key] Backup encryption is already set up (BACKUP_AGE_RECIPIENT is in .env). Nothing changed."
  echo "             A new key would make your older backups unreadable. To start over on purpose,"
  echo "             delete that line from .env and run this again (keep the old key for the old backups)."
  exit 0
fi

if ! command -v age-keygen >/dev/null 2>&1; then
  echo "[backup_key] Installing 'age' (the encryption tool)..."
  if [ "$(id -u)" = "0" ] && command -v apt-get >/dev/null 2>&1; then
    apt-get install -y age >/dev/null
  elif command -v sudo >/dev/null 2>&1; then
    sudo apt-get install -y age >/dev/null
  fi
  if ! command -v age-keygen >/dev/null 2>&1; then
    echo "[backup_key] Could not install 'age'. Run: sudo apt-get install -y age   then run this script again." >&2
    exit 1
  fi
fi

SCRATCH_BASE=/dev/shm
{ [ -d "${SCRATCH_BASE}" ] && [ -w "${SCRATCH_BASE}" ]; } || SCRATCH_BASE="${TMPDIR:-/tmp}"
SCRATCH="$(mktemp -d "${SCRATCH_BASE}/printq-key.XXXXXX")"
trap 'rm -rf "${SCRATCH}"' EXIT

age-keygen -o "${SCRATCH}/key.txt" 2>/dev/null
PUBLIC="$(grep -o 'age1[a-z0-9]*' "${SCRATCH}/key.txt" | head -n 1)"
PRIVATE="$(grep -v '^#' "${SCRATCH}/key.txt" | head -n 1)"
if ! [[ "${PUBLIC}" =~ ^age1[a-z0-9]{58}$ ]] || [ -z "${PRIVATE}" ]; then
  echo "[backup_key] Key generation gave an unexpected result; nothing was changed." >&2
  exit 1
fi

echo ""
echo "=================================================="
echo "  BACKUP KEY - save it NOW (password manager + one more safe place)"
echo ""
echo "  ${PRIVATE}"
echo ""
echo "  Shown only this once. It is NOT stored on this server."
echo "  Without it, your backups cannot be restored."
echo "=================================================="
echo ""

if [ -t 0 ]; then
  ANSWER=""
  until [ "$(printf '%s' "${ANSWER}" | tr '[:upper:]' '[:lower:]')" = "saved" ]; do
    read -r -p "Type SAVED once the key is stored safely (encryption is switched on after that): " ANSWER || { echo "[backup_key] Cancelled; nothing was changed." >&2; exit 1; }
  done
fi

touch "${ENV_FILE}"
chmod 600 "${ENV_FILE}"
if [ -s "${ENV_FILE}" ] && [ -n "$(tail -c 1 "${ENV_FILE}")" ]; then echo >> "${ENV_FILE}"; fi
echo "BACKUP_AGE_RECIPIENT=${PUBLIC}" >> "${ENV_FILE}"

if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ] \
   && [ -z "${OFFSITE_RCLONE_TARGET:-}" ] && [ -z "${OFFSITE_SSH_TARGET:-}" ] && [ -z "${OFFSITE_TELEGRAM:-}" ]; then
  echo "OFFSITE_TELEGRAM=1" >> "${ENV_FILE}"
  echo "[backup_key] Backups are now encrypted. Each night's encrypted backup is also sent to your Telegram chat (the off-server copy)."
else
  echo "[backup_key] Backups are now encrypted (from the next backup on; older ones are encrypted at the same time)."
  if [ -z "${OFFSITE_RCLONE_TARGET:-}${OFFSITE_SSH_TARGET:-}${OFFSITE_TELEGRAM:-}" ]; then
    echo "[backup_key] No off-server copy is set up yet: backups only exist on this server. See docs/RUNBOOK.md, section 5."
  fi
fi
