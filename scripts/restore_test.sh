#!/usr/bin/env bash
# Backup checks and the restore drill.
#
#   ./scripts/restore_test.sh --check      daily quick check (cron 04:00): is there a recent backup, is it intact and
#                                          really encrypted, and does the off-server copy match? Never touches the database.
#   ./scripts/restore_test.sh              monthly restore drill (cron, 1st of the month): restores into an EMPTY scratch
#                                          database and compares the row count of every table with the dump itself.
#   ./scripts/restore_test.sh --key FILE   same drill, but on the real stored backup: it is decrypted with your private key
#                                          (use --key - to paste the key instead of copying a file; nothing is kept on the server).
#
# Without --key, an encrypted newest backup cannot be opened here (the private key is deliberately not on this server), so
# the drill restores a fresh dump of the live database instead ("mode=pipeline"): that proves dump -> restore works.
# A plain (older, unencrypted) newest backup is restored for real ("mode=full").
# Every drill result is kept in backups/restore_drill.log; a failure alerts your phone, a pass sends a short note.

set -Eeuo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env

BACKUP_DIR="${BACKUP_DIR:-./backups}"
MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-36}"
RESTORE_DB="varna_restore_verify"   # throwaway: dropped and re-created on every drill
PGUSER="${POSTGRES_USER:-printq}"
RESULT_LOG="${BACKUP_DIR}/restore_drill.log"
CRITICAL_TABLES="shops jobs commission_ledger"

KIND=drill
KEY_ARG=""
usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//' >&2; exit "${1:-2}"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --check) KIND=check ;;
    --key) [ $# -ge 2 ] || usage 2; KEY_ARG="$2"; shift ;;
    -h|--help) usage 0 ;;
    *) usage 2 ;;
  esac
  shift
done

WORK=""
DB_CREATED=0
REPORTED=0

log_result() {   # log_result PASS|FAIL "details"
  mkdir -p "${BACKUP_DIR}"
  touch "${RESULT_LOG}"
  chmod 600 "${RESULT_LOG}"
  printf '%s %s kind=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "${KIND}" "$2" >> "${RESULT_LOG}"
}

fail() {
  REPORTED=1
  echo "[restore_test] FAILED: $1" >&2
  log_result FAIL "$1"
  local title="Restore test FAILED"
  [ "${KIND}" = check ] && title="Backup check FAILED"
  varna_alert "${title}" "$1 (see backups/cron.log on the server)"
  exit 1
}

psql_db() {   # psql_db DATABASE [psql args...]
  local db="$1"; shift
  docker compose exec -T db psql -U "${PGUSER}" -d "${db}" -v ON_ERROR_STOP=1 "$@"
}

on_exit() {
  local rc=$?
  trap - EXIT
  if [ "${DB_CREATED}" = 1 ]; then
    psql_db postgres -c "DROP DATABASE IF EXISTS ${RESTORE_DB};" >/dev/null 2>&1 || true
  fi
  if [ -n "${WORK}" ]; then rm -rf "${WORK}"; fi
  if [ "${rc}" -ne 0 ] && [ "${REPORTED}" = 0 ]; then
    REPORTED=1
    log_result FAIL "unexpected error (exit ${rc})"
    varna_alert "Restore test FAILED" "unexpected error (exit ${rc}); see backups/cron.log on the server"
  fi
  exit "${rc}"
}
trap on_exit EXIT

new_work_dir() {
  mkdir -p "${BACKUP_DIR}"
  [ -n "${WORK}" ] || WORK="$(mktemp -d "${BACKUP_DIR}/.drill.XXXXXX")"
}

sha_of() { sha256sum "$1" | awk '{print $1}'; }

# --- 1. the newest backup: present, recent, intact, really encrypted -------------------------------------------
NAME="$(find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name 'printq_????????T??????Z.sql.gz' -o -name 'printq_????????T??????Z.sql.gz.age' \) -printf '%f\n' 2>/dev/null | sort -r | sed -n 1p)"
if [ -z "${NAME}" ]; then
  fail "no backup file found in ${BACKUP_DIR} - the daily backup may not be running"
fi
FILE="${BACKUP_DIR}/${NAME}"

STAMP="${NAME#printq_}"; STAMP="${STAMP%%.*}"
DAY="${STAMP%T*}"; CLOCK="${STAMP#*T}"; CLOCK="${CLOCK%Z}"
MADE_AT="$(date -u -d "${DAY:0:4}-${DAY:4:2}-${DAY:6:2} ${CLOCK:0:2}:${CLOCK:2:2}:${CLOCK:4:2}" +%s 2>/dev/null || true)"
if [ -z "${MADE_AT}" ]; then
  fail "cannot read the time from the backup name ${NAME}"
fi
AGE_HOURS=$(( ( $(date +%s) - MADE_AT ) / 3600 ))
if [ "${AGE_HOURS}" -gt "${MAX_AGE_HOURS}" ]; then
  fail "the newest backup (${NAME}) is ${AGE_HOURS} hours old (limit ${MAX_AGE_HOURS}) - the daily backup has stopped"
fi

LOCAL_SHA="$(sha_of "${FILE}")"
if [ -f "${FILE}.sha256" ]; then
  if [ "$(awk '{print $1}' "${FILE}.sha256")" != "${LOCAL_SHA}" ]; then
    fail "checksum does not match for ${NAME}: the backup file is damaged"
  fi
else
  echo "[restore_test] note: ${NAME} has no .sha256 file, checksum not compared"
fi

if [[ "${NAME}" == *.age ]] && ! head -c 21 "${FILE}" | grep -qa '^age-encryption.org/v1$'; then
  fail "${NAME} is named like an encrypted backup but is not an encrypted age file"
fi

check_offsite() {   # check_offsite <label> <fetch command...>   (the command must write the file to "$WORK/offsite.copy")
  local label="$1"; shift
  new_work_dir
  rm -f "${WORK}/offsite.copy"
  if ! "$@" 2>/dev/null || [ ! -f "${WORK}/offsite.copy" ]; then
    fail "the off-server copy of ${NAME} could not be fetched from ${label}"
  fi
  if [ "$(sha_of "${WORK}/offsite.copy")" != "${LOCAL_SHA}" ]; then
    fail "the off-server copy on ${label} does not match the local backup ${NAME}"
  fi
  echo "[restore_test] off-server copy on ${label} matches"
}

if [ -n "${OFFSITE_RCLONE_TARGET:-}" ]; then
  command -v rclone >/dev/null 2>&1 || fail "OFFSITE_RCLONE_TARGET is set but rclone is not installed"
  new_work_dir
  check_offsite "${OFFSITE_RCLONE_TARGET}" rclone copyto "${OFFSITE_RCLONE_TARGET%/}/${NAME}" "${WORK}/offsite.copy"
fi
if [ -n "${OFFSITE_SSH_TARGET:-}" ]; then
  new_work_dir
  check_offsite "${OFFSITE_SSH_TARGET}" rsync -az "${OFFSITE_SSH_TARGET%/}/${NAME}" "${WORK}/offsite.copy"
fi
if [ -z "${OFFSITE_RCLONE_TARGET:-}${OFFSITE_SSH_TARGET:-}" ]; then
  if [ "${OFFSITE_TELEGRAM:-}" = "1" ]; then
    echo "[restore_test] off-server copy goes to Telegram: it cannot be fetched back from here, so it is not compared"
  else
    echo "[restore_test] note: no off-server copy is configured (see docs/RUNBOOK.md, section 5)"
  fi
fi

if [ "${KIND}" = check ]; then
  echo "[restore_test] check OK: ${NAME} (${AGE_HOURS} hours old)"
  exit 0
fi

# --- 2. get a plain-text dump to restore -------------------------------------------------------------------------
new_work_dir
DUMP="${WORK}/dump.sql"
MODE=""
if [ -n "${KEY_ARG}" ] && [[ "${NAME}" == *.age ]]; then
  command -v age >/dev/null 2>&1 || fail "the 'age' tool is not installed (sudo apt-get install -y age)"
  KEYFILE="${KEY_ARG}"
  if [ "${KEY_ARG}" = "-" ]; then
    KEYFILE="${WORK}/key.txt"
    if [ -t 0 ]; then echo "Paste the backup key (the line starting with the secret key prefix), then press Enter and Ctrl-D:" >&2; fi
    cat > "${KEYFILE}"
  fi
  [ -f "${KEYFILE}" ] || fail "key file ${KEY_ARG} not found"
  if ! age -d -i "${KEYFILE}" "${FILE}" 2>"${WORK}/age.err" | gunzip > "${DUMP}"; then
    fail "could not decrypt ${NAME} with the key you gave (wrong key?)"
  fi
  MODE=full
elif [[ "${NAME}" == *.sql.gz ]]; then
  gunzip -c "${FILE}" > "${DUMP}" || fail "could not unpack ${NAME}"
  MODE=full
else
  docker compose exec -T db pg_dump -U "${PGUSER}" -d "${POSTGRES_DB:-printq}" --no-owner --no-acl > "${DUMP}" \
    || fail "could not take a fresh dump of the live database"
  MODE=pipeline
fi

# --- 3. what the dump says it holds, per table ---------------------------------------------------------------------
awk '
  /^COPY / { t = $2; sub(/^public\./, "", t); gsub(/"/, "", t); copying = 1; n[t] = 0; next }
  copying && $0 == "\\." { copying = 0; next }
  copying { n[t]++ }
  END { for (t in n) print t "=" n[t] }
' "${DUMP}" | sort > "${WORK}/expected.txt"
[ -s "${WORK}/expected.txt" ] || fail "the dump contains no tables (empty or damaged backup)"
if grep -qvE '^[A-Za-z0-9_]+=[0-9]+$' "${WORK}/expected.txt"; then
  fail "the dump contains a table name this check does not understand"
fi
for t in ${CRITICAL_TABLES}; do
  grep -q "^${t}=" "${WORK}/expected.txt" || fail "table ${t} is missing from the dump"
done

# --- 4. restore into an empty scratch database and compare --------------------------------------------------------
psql_db postgres -c "DROP DATABASE IF EXISTS ${RESTORE_DB};" >/dev/null || fail "cannot reach the database container"
psql_db postgres -c "CREATE DATABASE ${RESTORE_DB};" >/dev/null || fail "cannot create the scratch database"
DB_CREATED=1
psql_db "${RESTORE_DB}" -q < "${DUMP}" >/dev/null || fail "restoring the dump into an empty database failed"

QUERY="$(awk -F= '{ printf "%sSELECT '"'"'%s='"'"' || COUNT(*) FROM \"public\".\"%s\"", sep, $1, $1; sep = " UNION ALL " } END { print ";" }' "${WORK}/expected.txt")"
psql_db "${RESTORE_DB}" -t -A -c "${QUERY}" > "${WORK}/actual.txt" || fail "counting the restored rows failed"

PROBLEMS=""
TABLES=0
ROWS=0
while IFS='=' read -r table want; do
  [ -n "${table}" ] || continue
  got="$(grep "^${table}=" "${WORK}/actual.txt" | head -n 1 | cut -d= -f2 || true)"
  TABLES=$(( TABLES + 1 ))
  ROWS=$(( ROWS + want ))
  if [ "${got}" != "${want}" ]; then
    PROBLEMS="${PROBLEMS}${PROBLEMS:+; }${table}: the dump has ${want} rows, the restored database has ${got:-none}"
  fi
done < "${WORK}/expected.txt"
[ -z "${PROBLEMS}" ] || fail "row counts differ after the restore - ${PROBLEMS}"

psql_db postgres -c "DROP DATABASE IF EXISTS ${RESTORE_DB};" >/dev/null || true
DB_CREATED=0

DETAIL="mode=${MODE} backup=${NAME} tables=${TABLES} rows=${ROWS}"
log_result PASS "${DETAIL}"
echo "[restore_test] PASSED (${DETAIL})"
NOTE=""
if [ "${MODE}" = pipeline ]; then
  NOTE=" - proves dump and restore work on a fresh dump of the live data; to test the stored encrypted file itself run ./scripts/restore_test.sh --key -"
fi
varna_notice "Restore drill PASSED" "${DETAIL}${NOTE}"
