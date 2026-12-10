#!/usr/bin/env bash
# Installs (idempotently) the daily database backup and the weekly restore test into the
# current user's crontab. Safe to run again; it replaces only its own lines.
#
#   ./scripts/install_cron.sh            install / refresh
#   ./scripts/install_cron.sh --print    show the lines without touching the crontab
#   ./scripts/install_cron.sh --remove   remove the lines
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARK="# printq-managed"
LOG="${PRINTQ_CRON_LOG:-${ROOT}/backups/cron.log}"
MODE="${1:-install}"

LINES="15 3 * * * cd \"${ROOT}\" && bash ./scripts/backup.sh >> \"${LOG}\" 2>&1 ${MARK}
30 3 * * 0 cd \"${ROOT}\" && bash ./scripts/restore_test.sh >> \"${LOG}\" 2>&1 ${MARK}"

case "${MODE}" in
  --print) echo "${LINES}"; exit 0 ;;
  --remove|install|--install) ;;
  *) echo "usage: $0 [--print|--remove]" >&2; exit 2 ;;
esac

if ! command -v crontab >/dev/null 2>&1; then
  echo "[cron] 'crontab' not found. Install it (Ubuntu: sudo apt-get install -y cron) and run this again." >&2
  exit 1
fi

mkdir -p "${ROOT}/backups"
TMP="$(mktemp)"
trap 'rm -f "${TMP}"' EXIT
(crontab -l 2>/dev/null || true) | grep -vF "${MARK}" > "${TMP}" || true
if [ "${MODE}" != "--remove" ]; then
  echo "${LINES}" >> "${TMP}"
fi
crontab "${TMP}"
if [ "${MODE}" = "--remove" ]; then
  echo "[cron] PrintQ backup schedule removed."
else
  echo "[cron] Installed: daily backup 03:15, weekly restore test Sunday 03:30 (server time). Log: ${LOG}"
fi
