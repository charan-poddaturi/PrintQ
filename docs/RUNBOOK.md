# PrintQ Plain-Language Operations Runbook

## 0. First-Deploy Checklist (Required Before Onboarding Shops)
Complete every step once on the fresh production VPS in `/opt/printq`:

1. **Generate real secrets in `.env` (`chmod 600 .env`)** — never reuse sample/dev strings (`validate_runtime_security()` aborts startup in production on weak secrets):
   ```bash
   umask 077
   cat > .env <<EOF
   APP_ENV=production
   SITE_ADDRESS=print.yourdomain.in
   BASE_URL=https://print.yourdomain.in
   SECRET_KEY=$(openssl rand -hex 32)
   POSTGRES_PASSWORD=$(openssl rand -hex 24)
   ADMIN_EMAIL=owner@yourdomain.in
   ADMIN_PASSWORD=$(openssl rand -base64 18)
   ENABLE_SEED=false
   TELEGRAM_BOT_TOKEN=123456:your-bot-token
   TELEGRAM_CHAT_ID=your-chat-id
   OFFSITE_RCLONE_TARGET=r2:printq-backups/prod
   EOF
   ```
   *(If bootstrapping the first admin login interactively, run `docker compose exec api python seed.py` once with `ENABLE_SEED=false` — `bootstrap_production_admin` creates only `ADMIN_EMAIL` / `ADMIN_PASSWORD` and skips demo shops.)*

2. **Confirm `ENABLE_SEED=false` (no demo shop/passwords)**:
   - Start services: `./scripts/upgrade.sh --first-install`
   - Verify `/health` returns `200` and demo `/s/test-shop` does **not** exist (`404`):
     ```bash
     curl -sf https://print.yourdomain.in/health && echo
     test "$(curl -s -o /dev/null -w '%{http_code}' https://print.yourdomain.in/s/test-shop)" = "404"
     ```

3. **Run a live test alert to your phone/webhook**:
   ```bash
   docker compose exec api python -c "from app.alerts import send_admin_alert; ok = send_admin_alert('deploy_test', 'First Deploy Test', 'PrintQ alerts are wired up'); assert ok, 'Alert delivery failed'; print('ALERT OK')"
   ```
   Confirm the `[PrintQ ALERT] First Deploy Test` message arrives in Telegram or your `ALERT_WEBHOOK_URL`.

4. **Run a backup + off-site replication + restore test**:
   ```bash
   ./scripts/backup.sh && ./scripts/restore_test.sh
   ```
   Confirm `[restore_test] PASSED` prints with table counts (`shops=`, `jobs=`, `commission_ledger=`) and the `.sql.gz` + `.sha256` landed in your off-site target (`OFFSITE_RCLONE_TARGET` or `OFFSITE_SSH_TARGET`).

## 1. If the Shop Says "Orders Aren't Printing"
1. Check `/admin` or ask owner to look at the top dot on `/dashboard`:
   - **"Offline, printing continues"** -> Shop Wi-Fi is down. Tell owner to use **Quick Print** (`http://127.0.0.1:8766` button in top bar) for walk-in USB/phone prints; online orders will sync & print automatically when internet returns.
   - **Red banner "AUTO-PAUSED"** -> Printer is out of paper, jammed, or door open. Owner adds paper / clears jam -> resumes automatically within 10s.
   - **"Printer PC Offline" (> 10m alert on phone)** -> Owner restarts PrintQ Agent from Desktop shortcut (`PrintQ Agent`) or reboots PC (auto-starts on login).

## 2. If Customers See "Upload Failed" or Slow Pages
- Ask customer to tap the **Retry** button on the file row — already-uploaded chunks are saved, so it does NOT restart from zero.
- **Emergency Kill Switches** (edit `.env`, then `docker compose up -d api` — takes 5 seconds, no code change):
  - `ENABLE_CHUNKED_UPLOAD=false` -> falls back to plain single-POST upload
  - `ENABLE_OFFLINE_QUEUE=false` -> disables dashboard action queuing
  - `ENABLE_AGENT_PREDOWNLOAD=false` -> agent downloads only at print time
- **Rate Limits Note:** HTTP sliding-window rate limits (`backend/app/ratelimit.py`) are enforced **per Uvicorn worker process** (`--workers 2` allows up to 2x burst ceiling across workers with zero DB lock overhead), while agent pairing 5-failure lockouts are persisted in Postgres and shared across all workers.

## 3. If a Payment / UPI Confirmation Is Stuck
- Never use screenshots blindly. Owner checks their UPI app (PhonePe/GPay/Paytm bank SMS) and taps **Cash** or **UPI** on the order row once money arrives.

## 4. If the Server / Website Is Down or Throws 500s
1. SSH to VPS: `cd /opt/printq`
2. Check status: `docker compose ps`
3. Check last errors with Request ID: `docker compose logs --tail=100 api worker`
4. Restart cleanly: `docker compose restart api worker`

## 5. Backups, Upgrades & Database Migration Rollback
- **One-command upgrade:** `./scripts/upgrade.sh` (runs `./scripts/backup.sh` first and **aborts immediately** if backup fails; pass `--first-install` only for initial empty-VPS setup).
- **Manual backup & restore test:** `./scripts/backup.sh && ./scripts/restore_test.sh`
- **Off-Server Backup Copy (required before taking real shop payments):**
  - Never rely only on `./backups` on the same VPS disk. Set one of the following in `.env` so `./scripts/backup.sh` replicates every `.sql.gz` + `.sha256` off-server automatically:
    - **Object storage (Cloudflare R2 / S3 via `rclone`):** install `rclone`, configure remote `r2`, set `OFFSITE_RCLONE_TARGET=r2:printq-backups/prod`.
    - **Second VPS / Storage Box (SSH `rsync`):** set `OFFSITE_SSH_TARGET=backup@offsite.example:/srv/printq-backups/` with key-based auth.
  - Note: `./scripts/backup.sh` alerts and exits non-zero if off-server replication fails.
- **Rollback a bad schema migration (written rollback procedure):**
  1. Stop API & worker so no writes happen: `docker compose stop api worker`
  2. Roll back 1 migration step cleanly: `docker compose run --rm api alembic downgrade -1`
     - Notice: for `c1d2e3f4a5b6` (`uq_commission_ledger_job_id`) or `d2e3f4a5b6c7` (`idempotency_keys`), `downgrade` cleanly drops only the new constraint/table without deleting job/shop rows.
  3. Or restore pre-upgrade `.sql.gz` dump: `gunzip -c backups/<file>.sql.gz | docker compose exec -T db psql -U printq printq`
  4. Restart older code commit: `git checkout <prev-commit> && docker compose up -d --build`

## 6. If VPS Disk Alert Fires (> 80%)
1. Run manual cleanup: `docker compose exec api python -c "from app.cleanup import cleanup_old_files; cleanup_old_files()"`
2. Prune unused Docker build cache/images: `docker system prune -f`
3. Check old backups in `./backups` (14-day rotation runs in `backup.sh`).
