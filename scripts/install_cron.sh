#!/usr/bin/env bash
# Installs (idempotently) into the current user's crontab: the daily database backup (03:15), a daily backup
# check (04:00: recent? intact? encrypted? off-server copy matches?) and the monthly restore drill (1st, 03:45).
# Safe to run again; it replaces only its own lines.
# (Do not keep the lines in a variable called LINES: bash overwrites that with the terminal height when run from a terminal.)
#
#   ./scripts/install_cron.sh            install / refresh
#   ./scripts/install_cron.sh --print    show the lines without touching the crontab
#   ./scripts/install_cron.sh --remove   remove the lines
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARK="# printq-managed"
LOG="${VARNA_CRON_LOG:-${PRINTQ_CRON_LOG:-${ROOT}/backups/cron.log}}"   # PRINTQ_CRON_LOG = the name before the rename
MODE="${1:-install}"

CRON_LINES="15 3 * * * cd \"${ROOT}\" && bash ./scripts/backup.sh >> \"${LOG}\" 2>&1 ${MARK}
0 4 * * * cd \"${ROOT}\" && bash ./scripts/restore_test.sh --check >> \"${LOG}\" 2>&1 ${MARK}
45 3 1 * * cd \"${ROOT}\" && bash ./scripts/restore_test.sh >> \"${LOG}\" 2>&1 ${MARK}"

case "${MODE}" in
  --print) echo "${CRON_LINES}"; exit 0 ;;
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
  echo "${CRON_LINES}" >> "${TMP}"
fi
crontab "${TMP}"
if [ "${MODE}" = "--remove" ]; then
  echo "[cron] Varna backup schedule removed."
else
  echo "[cron] Installed: daily backup 03:15, daily backup check 04:00, monthly restore drill on the 1st at 03:45 (server time). Log: ${LOG}"
fi
