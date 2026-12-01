#!/usr/bin/env bash
set -euo pipefail

echo "=================================================="
echo "  PrintQ - Ubuntu VPS Setup (Docker + Postgres + Caddy)"
echo "=================================================="

# 1. Install Docker & Compose plugin if missing
if ! command -v docker >/dev/null 2>&1; then
  echo "Installing Docker..."
  curl -fsSL https://get.docker.com | sh
fi

# 2. Open HTTP/HTTPS firewall ports if ufw is active
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp || true
  ufw allow 443/tcp || true
fi

# 3. Create .env if not present
if [ ! -f .env ]; then
  read -r -p "Enter your domain (e.g. printq.in) OR press Enter to test via VPS IP (:80): " DOMAIN_INPUT
  SITE_ADDR="${DOMAIN_INPUT:-:80}"
  if [ -n "$DOMAIN_INPUT" ]; then
    BASE_URL_VAL="https://${DOMAIN_INPUT}"
  else
    VPS_IP=$(curl -4 -s ifconfig.me || hostname -I | awk '{print $1}')
    BASE_URL_VAL="http://${VPS_IP}"
  fi

  SECRET_KEY_VAL=$(openssl rand -hex 32)
  PG_PASS_VAL=$(openssl rand -hex 16)

  cat > .env <<EOF
SITE_ADDRESS=${SITE_ADDR}
BASE_URL=${BASE_URL_VAL}
SECRET_KEY=${SECRET_KEY_VAL}
POSTGRES_PASSWORD=${PG_PASS_VAL}
PLATFORM_COMMISSION_PCT=5.0
AUTO_DELETE_HOURS=24
RAZORPAY_KEY_ID=rzp_test_XXXX
RAZORPAY_KEY_SECRET=rzp_secret_XXXX
RAZORPAY_WEBHOOK_SECRET=
EOF
  echo "Created .env with secure random SECRET_KEY and POSTGRES_PASSWORD."
fi

# 4. Build and launch stack
docker compose up -d --build

echo ""
echo "=================================================="
echo "  PrintQ is UP! Wait ~10s for DB + migrations."
echo "  Check logs: docker compose logs -f api"
echo "  Admin login: admin@printq.local / admin123 (change password in production!)"
echo "  Staff login: staff@test-shop.local / staff123"
echo "=================================================="
