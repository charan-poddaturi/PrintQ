#!/usr/bin/env bash
# Shared helpers for the ops scripts (sourced, never run directly).
#
# load_dotenv  - loads KEY=VALUE pairs from the repo's .env into the environment WITHOUT executing
#                anything in it and WITHOUT overriding variables that are already set. Safe for
#                values with spaces, $, & and quotes. Never prints values.
# printq_alert - sends "title: detail" to Telegram and/or ALERT_WEBHOOK_URL when configured.
#                Always returns 0 so an alert problem never hides the real failure.
# printq_notice - sends a calm "all good" note to Telegram (e.g. the monthly restore drill passed),
#                so that silence means something is wrong. Always returns 0.

load_dotenv() {
  local file="${1:-}"
  if [ -z "$file" ]; then
    file="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.env"
  fi
  [ -f "$file" ] || return 0
  local line key val
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in ''|\#*) continue ;; esac
    line="${line#export }"
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    val="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [[ "$val" =~ ^\"(.*)\"$ ]] || [[ "$val" =~ ^\'(.*)\'$ ]]; then
      val="${BASH_REMATCH[1]}"
    fi
    if [ -z "${!key+x}" ]; then
      export "$key=$val"
    fi
  done < "$file"
  return 0
}

printq_alert() {
  local title="$1" detail="${2:-}"
  local msg="[PrintQ ALERT] ${title}: ${detail}"
  echo "$msg" >&2
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    curl -fsS -m 15 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=${msg}" >/dev/null || true
  fi
  if [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
    curl -fsS -m 15 -X POST "${ALERT_WEBHOOK_URL}" -H "Content-Type: application/json" \
      -d "{\"alert_key\":\"ops\",\"title\":\"${title}\",\"detail\":\"${detail//\"/\\\"}\"}" >/dev/null || true
  fi
  return 0
}

printq_notice() {
  local title="$1" detail="${2:-}"
  local msg="[PrintQ] ${title}: ${detail}"
  echo "$msg"
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    curl -fsS -m 15 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=${msg}" >/dev/null || true
  fi
  return 0
}
