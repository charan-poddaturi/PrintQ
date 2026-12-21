#!/usr/bin/env bash
# PrintQ - one-command setup for a fresh Ubuntu/Debian VPS (Docker + Postgres + Caddy).
#
#   sudo ./vps_setup.sh
#
# It asks 3 things (domain, your admin email, optional Telegram alerts), creates strong secrets,
# starts everything, schedules the daily backup, and prints your admin login ONCE.
#
# Non-interactive (automation): DOMAIN=print.example.in ADMIN_EMAIL=you@example.in \
#   [TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...] ./vps_setup.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

say() { printf '%s\n' "$*"; }
ask() { # ask VAR "prompt" [default]  - skips when VAR is already set in the environment
  local var="$1" prompt="$2" def="${3:-}" ans=""
  if [ -n "${!var:-}" ]; then return 0; fi
  if [ -t 0 ]; then read -r -p "${prompt}" ans || true; fi
  printf -v "${var}" '%s' "${ans:-$def}"
}

say "=================================================="
say "  PrintQ - server setup (Docker + Postgres + Caddy)"
say "=================================================="

# 1. Docker
if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker..."
  curl -fsSL https://get.docker.com | sh
fi

# 2. Firewall (only if ufw is active). 443/udp is for HTTP/3.
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp || true
  ufw allow 443/tcp || true
  ufw allow 443/udp || true
fi

# 3. .env (only on first run; an existing .env is never touched)
NEW_ENV=0
if [ ! -f .env ]; then
  NEW_ENV=1
  ask DOMAIN "Your domain, e.g. print.yourshop.in (press Enter to test with the server's IP over plain HTTP): "
  ask ADMIN_EMAIL "Your email (this becomes your admin login): "
  until [[ "${ADMIN_EMAIL:-}" == *"@"*"."* ]]; do
    if [ ! -t 0 ]; then say "ERROR: set ADMIN_EMAIL (a valid email)"; exit 1; fi
    read -r -p "Please type a valid email: " ADMIN_EMAIL || true
  done
  ask TELEGRAM_BOT_TOKEN "Telegram bot token for phone alerts (optional, press Enter to skip): "
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
    ask TELEGRAM_CHAT_ID "Telegram chat id: "
  fi

  if [ -n "${DOMAIN:-}" ]; then
    SITE_ADDR="${DOMAIN}"
    BASE_URL_VAL="https://${DOMAIN}"
  else
    VPS_IP="$(curl -4 -s -m 10 ifconfig.me || hostname -I | awk '{print $1}')"
    SITE_ADDR=":80"
    BASE_URL_VAL="http://${VPS_IP}"
    say "NOTE: no domain given - running on plain HTTP at ${BASE_URL_VAL} (fine for a test, not for real customers)."
  fi
  ADMIN_PASSWORD_VAL="$(openssl rand -base64 24 | tr -d '/+=\n' | cut -c1-20)"

  umask 077
  cat > .env <<EOT
SITE_ADDRESS=${SITE_ADDR}
BASE_URL=${BASE_URL_VAL}
SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 16)
ADMIN_EMAIL=${ADMIN_EMAIL}
ADMIN_PASSWORD=${ADMIN_PASSWORD_VAL}
ENABLE_SEED=false
PLATFORM_COMMISSION_PCT=5.0
AUTO_DELETE_HOURS=24
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID:-}
EOT
  chmod 600 .env
  say "Created .env with strong random secrets (readable only by you)."
else
  say "Keeping your existing .env."
fi

# shellcheck source=scripts/lib_env.sh
source ./scripts/lib_env.sh
load_dotenv ./.env

# 4. Build and start
docker compose up -d --build

# 5. Wait until the API answers
say "Waiting for the server to come up (up to 2 minutes)..."
HEALTHY=0
for _ in $(seq 1 60); do
  if docker compose exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)" >/dev/null 2>&1; then
    HEALTHY=1; break
  fi
  sleep 2
done
if [ "${HEALTHY}" != "1" ]; then
  say "ERROR: the server did not become healthy. Look at: docker compose logs --tail 80 api migrate"
  exit 1
fi

# 6. Daily backup, daily backup check, monthly restore drill
if ./scripts/install_cron.sh; then :; else say "WARNING: could not schedule backups. Run ./scripts/install_cron.sh yourself."; fi

# 6b. Backup encryption key: the private half is shown ONCE below and is not kept on this server
if ./scripts/backup_key.sh; then :; else say "WARNING: backup encryption is not set up. Run ./scripts/backup_key.sh yourself."; fi

# 7. Alerts
ALERTS="OFF"
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] || [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
  if docker compose exec -T api python -c "from app.alerts import send_admin_alert as s; import sys; sys.exit(0 if s('deploy_test','PrintQ setup','Alerts are working') else 1)" >/dev/null 2>&1; then
    ALERTS="ON - a test message was sent, please confirm it arrived on your phone"
  else
    ALERTS="FAILED - check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in .env, then run: docker compose up -d"
  fi
fi

say ""
say "=================================================="
say "  PrintQ is running"
say "  Admin page : ${BASE_URL}/admin"
say "  Admin email: ${ADMIN_EMAIL:-see .env}"
if [ "${NEW_ENV}" = "1" ]; then
  say "  Password   : ${ADMIN_PASSWORD_VAL}   <- shown only now. Save it, then change it at /admin (Change my password)."
else
  say "  Password   : (unchanged - see ADMIN_PASSWORD in .env if you never changed it)"
fi
say "  Phone alerts: ${ALERTS}"
if grep -q '^BACKUP_AGE_RECIPIENT=' .env 2>/dev/null; then
  say "  Backups     : daily 03:15 server time, encrypted (./backups). Keep the BACKUP KEY shown above: it is the only way to restore."
else
  say "  Backups     : daily 03:15 server time (./backups), NOT encrypted yet - run ./scripts/backup_key.sh."
fi
if grep -q '^OFFSITE_' .env 2>/dev/null; then
  say "  Off-server  : each encrypted backup is also copied off this server (see OFFSITE_* in .env)."
else
  say "  Off-server  : no off-server copy yet - see docs/RUNBOOK.md, section 5."
fi
say ""
say "  Next: log in, create your first shop, print its QR sheet, install the shop agent with the pairing code."
say "=================================================="
