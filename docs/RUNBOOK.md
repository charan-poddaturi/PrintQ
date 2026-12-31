# Varna Plain-Language Operations Runbook

## 0. First-Deploy Checklist (once, about 10 minutes)
1. Rent an Ubuntu VPS in an Indian region (2 GB RAM or more) and point your domain's **A record** at its IP.
2. On the server:
   ```bash
   git clone https://github.com/charan-poddaturi/PrintQ.git ~/PrintQ && cd ~/PrintQ
   sudo ./vps_setup.sh
   ```
   It asks for: your **domain**, your **email** (your admin login) and, optionally, a **Telegram bot token + chat id** for phone alerts.
   *(Telegram: message @BotFather, send `/newbot`, copy the token. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat` `id`.)*
3. The script creates strong random `SECRET_KEY` and `POSTGRES_PASSWORD` values in `.env` (readable only by you), sets `ENABLE_SEED=false` (no demo shop or demo passwords on a live server), starts everything, schedules the backups, creates the **backup key**, sends a test alert and prints your **admin password once** and your **backup key once**. Save the backup key in a password manager and one more safe place right away: it is not kept on the server, and without it the backups cannot be restored. Open `https://<domain>/admin`, log in, and change the password under **Change my password** (at the bottom of the page).
4. Check these three things before onboarding a shop:
   - The test alert arrived on your phone. If not: fix `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` in `.env`, then `docker compose up -d` and re-run the test below.
   - `docker compose ps` shows every service healthy.
   - `./scripts/backup.sh && ./scripts/restore_test.sh` prints `[restore_test] PASSED`, and the backup file in `./backups` ends in `.sql.gz.age` (encrypted).
5. Copy backups off the server (section 5). Then: create the first shop in the admin page, print its QR sheet, install the shop agent and pair it with the code shown.

Re-test alerts any time:
```bash
docker compose exec api python -c "from app.alerts import send_admin_alert as s; print('ALERT OK' if s('test','Alert test','hello') else 'ALERT NOT SENT - check .env')"
```
Three jobs are scheduled by `vps_setup.sh` (and refreshed by every `./scripts/upgrade.sh`): the daily backup (03:15), a daily backup check (04:00: is the newest backup recent, intact, really encrypted, and does the off-server copy match?) and the monthly restore drill (1st of the month, 03:45). Re-install with `./scripts/install_cron.sh`, check with `crontab -l`, log in `backups/cron.log`. A failed backup, check or drill alerts your phone, and a passed monthly drill sends a short "PASSED" note: **if a month goes by without that note, something is wrong**. Every drill result is kept in `backups/restore_drill.log`. If the check says "no backup file found" or "hours old", the daily backup is not running.

## 0b. Forgot a Password
- **Shop owner:** open `/admin`, find the shop, press **Reset password**. A new temporary password is shown once; give it to the owner, who changes it under **Settings, Change password**. Anyone signed in with the old password is signed out.
- **You (admin):** on the server run `cd ~/PrintQ && docker compose exec api python reset_admin_password.py` (add your email at the end if you have several admins). It prints a new password once. After you change your password, the `ADMIN_PASSWORD` line in `.env` is no longer the real one; do not rely on it.
- Wrong passwords are limited: 8 wrong tries from one place for one account, or 40 for all accounts, block sign-in from that place for 15 minutes.

## 1. If the Shop Says "Orders Aren't Printing"
1. Check `/admin` or ask owner to look at the top dot on `/dashboard`:
   - **"Offline, printing continues"** -> Shop Wi-Fi is down. Tell owner to use **Quick Print** (`http://127.0.0.1:8766` button in top bar) for walk-in USB/phone prints; online orders will sync & print automatically when internet returns.
   - **Amber banner "<printer name>: Out of Paper — orders that need it wait; other orders keep printing"** -> One of several printers has a fault. The other printers keep printing; orders that can only go to the faulty printer show "Waiting: <printer>: <reason>" in the queue. Owner fixes that printer -> they print automatically within ~10s. A B&W order is never held for a colour printer's fault if a B&W printer is healthy.
   - **Red banner "AUTO-PAUSED"** -> Every usable printer has a fault (out of paper, jammed, door open) or the shop has only one printer and it has a fault. Owner adds paper / clears jam -> resumes automatically within 10s.
   - **A printer is missing or shows "not connected" in Settings → Printers** -> That printer is off / unplugged / renamed in Windows, or the agent is not running. Turn it on; it reappears within a minute. Printers are never deleted automatically.
   - **Wrong printer used** -> Settings → Printers: check the ticks (B&W / Colour / A3 / Double-sided) and which one is **Main**. For one order: open it → **Print on**.
   - **Emergency switch (agent PC):** in `agent/config.ini` set `parallel_printers = false` (one printer works at a time) and restart the agent. Routing and fault isolation stay on.
   - **"Printer PC Offline" (> 10m alert on phone)** -> Owner restarts Varna from Desktop shortcut (`Varna`) or reboots PC (auto-starts on login).

## 2. If Customers See "Upload Failed" or Slow Pages
- Ask customer to tap the **Retry** button on the file row — already-uploaded chunks are saved, so it does NOT restart from zero.
- **Emergency Kill Switches** (edit `.env`, then `docker compose up -d api` — takes 5 seconds, no code change):
  - `ENABLE_CHUNKED_UPLOAD=false` -> falls back to plain single-POST upload
  - `ENABLE_OFFLINE_QUEUE=false` -> disables dashboard action queuing
  - `ENABLE_AGENT_PREDOWNLOAD=false` -> agent downloads only at print time
- **Upload guards** (they keep strangers from filling the one shared disk; settings in `.env`, `0` switches one off):
  - Customer sees *"This shop has reached its upload limit for today"* (HTTP 429): the shop received `UPLOAD_DAILY_MB_PER_SHOP` MB today (default 5000). The count restarts at 05:30 IST. To let one busy day through, raise the number in `.env` and run `docker compose up -d api`.
  - Customer sees *"Too many files have been uploaded from your network today"* (429): one network (for example a whole college Wi-Fi) sent `UPLOAD_DAILY_MB_PER_IP` MB today (default 2000). Raise it the same way if a real campus hits it.
  - Customer sees *"The shop cannot take new files right now"* (HTTP 503) and you get a Telegram alert: less than `MIN_FREE_DISK_MB` (default 2048) is free. Orders already placed still print. Free space with section 6, and uploads resume by themselves.
  - Today's usage: `docker compose exec db psql -U printq printq -c "SELECT scope, key, bytes_used/1048576 AS mb FROM upload_usage WHERE day = to_char(now() at time zone 'utc', 'YYYY-MM-DD') ORDER BY bytes_used DESC LIMIT 20"` (`shop` rows are shop ids, `ip` rows are networks).
  - File size: a new shop accepts 100 MB per file. To give one shop more (up to `MAX_FILE_SIZE_MB`, default 500): `docker compose exec db psql -U printq printq -c "UPDATE shops SET max_file_size_mb = 250 WHERE slug = 'the-shop-slug'"`.
  - Half-finished uploads (a phone that lost signal and never came back) are deleted automatically after `ABANDONED_UPLOAD_HOURS` (default 6).
- **Rate Limits Note:** HTTP sliding-window rate limits (`backend/app/ratelimit.py`) are enforced **per Uvicorn worker process** (`--workers 2` allows up to 2x burst ceiling across workers with zero DB lock overhead), while agent pairing 5-failure lockouts are persisted in Postgres and shared across all workers.

## 3. If a Payment / UPI Confirmation Is Stuck
- Never use screenshots blindly. Owner checks their UPI app (PhonePe/GPay/Paytm bank SMS) and taps **Cash** or **UPI** on the order row once money arrives.

## 4. If the Server / Website Is Down or Throws 500s
1. SSH to VPS: `cd ~/PrintQ`
2. Check status: `docker compose ps`
3. Check last errors with Request ID: `docker compose logs --tail=100 api worker`
4. Restart cleanly: `docker compose restart api worker`

## 5. Backups, Upgrades & Database Migration Rollback
- **One-command upgrade:** `./scripts/upgrade.sh` (runs `./scripts/backup.sh` first and **aborts immediately** if backup fails; pass `--first-install` only for initial empty-VPS setup).
- **Manual backup & restore test:** `./scripts/backup.sh && ./scripts/restore_test.sh` (quick check only: `./scripts/restore_test.sh --check`).
- **Backups are encrypted** with [age](https://github.com/FiloSottile/age). `./scripts/backup_key.sh` (run once; `vps_setup.sh` does it for new servers) puts the public key in `.env` as `BACKUP_AGE_RECIPIENT` and shows the private key **once**. Backups are written as `printq_<time>.sql.gz.age`; no plain-text copy is ever written, and older plain backups are encrypted the next time `backup.sh` runs. The script never replaces an existing key (older backups would become unreadable). If the private key is lost, the backups cannot be restored: store it in a password manager **and** a second place. If `BACKUP_AGE_RECIPIENT` is missing, backups still run (unencrypted, local only) and the daily alert says so.
  - On a server set up before this change: `git pull` (or `./scripts/upgrade.sh`), then run `./scripts/install_cron.sh` and `./scripts/backup_key.sh` once.
- **Off-Server Backup Copy (required before taking real shop payments):**
  - Never rely only on `./backups` on the same VPS disk. Only the **encrypted** file (plus its `.sha256`) is ever sent off the server; with no key set up, nothing is sent and `backup.sh` alerts. Set one or more of these in `.env`:
    - **Telegram (free, nothing to install):** `OFFSITE_TELEGRAM=1` (needs `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`; `backup_key.sh` switches it on by itself when Telegram alerts are already set up). Works while the encrypted backup is under about 45 MB; bigger ones alert and need one of the options below.
    - **Object storage (Cloudflare R2 / S3 via `rclone`):** install `rclone`, configure remote `r2`, set `OFFSITE_RCLONE_TARGET=r2:varna-backups/prod`.
    - **Second VPS / Storage Box (SSH `rsync`):** set `OFFSITE_SSH_TARGET=backup@offsite.example:/srv/varna-backups/` with key-based auth.
  - Note: `./scripts/backup.sh` alerts and exits non-zero if off-server replication fails. The daily check downloads the newest copy from the `rclone` / `rsync` target and compares it with the local file; a Telegram copy cannot be fetched back by a script, so it is not compared.
- **Restore drill (monthly, automatic):** restores into an empty scratch database and compares the row count of **every table** with the dump itself; `shops`, `jobs` and `commission_ledger` must be present. The private key is deliberately not on the server, so by default the drill restores a fresh dump of the live database (`mode=pipeline`: proves dump and restore work). To test the stored encrypted file itself (`mode=full`), run `./scripts/restore_test.sh --key -` and paste the private key (or `--key /path/to/key.txt`); nothing is kept on the server. Do this after any key change and now and then.
- **Rollback a bad schema migration (written rollback procedure):**
  1. Stop API & worker so no writes happen: `docker compose stop api worker`
  2. Roll back 1 migration step cleanly: `docker compose run --rm api alembic downgrade -1`
     - Notice: for `c1d2e3f4a5b6` (`uq_commission_ledger_job_id`) or `d2e3f4a5b6c7` (`idempotency_keys`), `downgrade` cleanly drops only the new constraint/table without deleting job/shop rows.
  3. Or restore a pre-upgrade dump (`.sql.gz.age` is encrypted: have the private key in `key.txt`; for an older plain `.sql.gz` use `gunzip -c` alone): `age -d -i key.txt backups/<file>.sql.gz.age | gunzip | docker compose exec -T db psql -U printq printq`, then delete `key.txt`
  4. Restart older code commit: `git checkout <prev-commit> && docker compose up -d --build`

## 5b. Releasing a new shop PC app version
1. Bump `AGENT_VERSION` in `agent/agent.py` (for example `1.3.0` to `1.4.0`) and merge it.
2. GitHub, Actions, **Build shop PC app**, Run workflow. It builds the Windows app and publishes the zip with a `VERSION.txt` inside (version, SHA-256 of `Varna.exe`, build time). The release notes list both SHA-256 numbers.
3. Nothing to configure on the server: it keeps that zip, reads `VERSION.txt` from it (checked hourly on a live server, so the notice can take up to an hour and a little more to appear), and every owner whose shop PC reports an older version sees **"A new Varna app is ready"** on the dashboard and in Settings, Connect your shop PC. Steps for the owner are on `/run-anyway`.
4. The app is **not code-signed** (your decision of 20 December), so Windows shows "Run anyway". Owners get the one-page guide at `https://<your address>/run-anyway`; it also shows the published SHA-256 of `Varna.exe` so a careful owner can check the file with `certutil -hashfile Varna.exe SHA256`.
5. A release built before this change has no `VERSION.txt`: nobody gets a notice until the workflow is run once.
6. **The app files are called `Varna.exe`, `Varna-debug.exe`, folder `Varna-ShopPC`, zip `Varna-ShopPC.zip`** (they were `PrintQ...` until 2026-12-25). Deploy order does not matter: the server accepts a zip with either `Varna.exe` or the older `PrintQ.exe`, and asks GitHub for `Varna-ShopPC.zip` first, then for the older `PrintQ-ShopPC.zip` while the new one is not built yet. Run the workflow once after the rename so new downloads carry the Varna file names. A PC that already runs the old app keeps working; when its owner installs the new one, the new app removes the old `PrintQAgent` start-up entry itself, so two copies never start.
7. Not done yet (needs a database change, waits for your approval and PostgreSQL in CI): several PCs for one shop.

## 5c. Shop PC keys, a lost zip, and the payment-SMS secret
- **What is stored:** a shop PC's key is kept only as a SHA-256 hash plus its first 8 characters. Nobody, including you, can read it back; owners see only the first 8 characters (Settings, Connect your shop PC, More).
- **How a PC gets its key:** the downloaded zip holds a one-time **pairing code** (good for 24 hours, one use), not a key. On its first start the app trades the code for its own key and saves it in `config.ini`. A zip that is shared by WhatsApp or email is useless after a day, or after the first PC used it.
- **The last PC to pair is the shop's PC.** Pairing (a download, or a code from the dashboard or admin page) makes a new key and replaces the old one. A second PC still on the old key is refused until it pairs again. A newer download or code also replaces an unused older one: tell the owner to use the newest download.
- **Lost zip, stolen or shared PC, or an owner who left:** owner dashboard, Settings, Connect your shop PC, More, **Disconnect the shop PC**; or the admin page, the shop's **Disconnect PC** button. The old key stops at once, the dashboard shows the shop PC as not connected, and the PC shows "cannot sign in". Reconnect with **Download** (or a **Code**) on the shop PC. Each reset is written to the audit log (`agent_key_reset`).
- **UPI payment-SMS forwarder (optional):** it no longer uses the PC key. The owner makes its own secret (More, **Make a secret**, shown once; making another replaces it) and the phone app sends it as the header `X-Webhook-Secret`. Until a secret is made the webhook accepts nothing. Resetting the PC key does not touch the webhook secret, and the webhook secret cannot call the shop PC routes.
- **Order when you first ship this change:** push, then run the GitHub workflow **Build shop PC app** and wait for green, then upgrade the server. Until the released app is version 1.4.0 or newer the server refuses to hand out a download (the owner sees "The shop PC app is being updated", and no pairing code is spent), because an older app cannot read a pairing code. Once the workflow has finished, the next download fetches the new app at once; no need to wait for the six-hour copy to expire. Shop PCs that are already running are not affected.
- **Upgrading from an older version:** the database upgrade (`alembic upgrade head`, run by `scripts/upgrade.sh`) hashes every key already in use, so **shop PCs that are running keep working** and nobody has to do anything. Forwarders that used the old key in `X-API-Key` stop (HTTP 401) until the owner makes a secret and puts it in the phone app as `X-Webhook-Secret`.
- **Rolling back this migration** (`alembic downgrade -1`, or restoring a dump) brings the plain `api_key` column back filled with NEW random keys, because a hash cannot be turned back into a key: **every shop PC must pair again**. Restoring a pre-upgrade dump restores the old keys instead.

## 5d. Changing the web address (moving to a new domain)
Nothing in the code holds the address: it is two lines in `.env`. Keep the old address working the whole time, so QR sheets already on shop counters, installed shop PC apps and saved links keep working.
1. **Buy the domain.** In the registrar's DNS page add an **A record** (name `@`, or the sub-domain you want) pointing to the server's IP address (`103.191.209.91` today). Wait until `nslookup <new domain>` shows that IP (usually minutes; up to a few hours).
2. On the server: `cd ~/PrintQ && nano .env` and set both lines (new name first, old name second, with a comma and a space):
   ```
   SITE_ADDRESS="new-domain.in, printq.duckdns.org"
   BASE_URL=https://new-domain.in
   ```
3. `docker compose up -d`. Caddy asks Let's Encrypt for the new certificate by itself (ports 80 and 443 must stay open; the first load can take a few seconds). Open `https://new-domain.in` **and** the old address: both must show the Varna home page with the padlock.
4. Everyone is logged out once (the login cookie belongs to one address) and customers' phones ask again about notifications. Log in again at `https://new-domain.in/dashboard` (owners) and `/admin`.
5. In the admin page print the **QR sheets** again: they now carry the new address. Old printed QR sheets keep working because the old address is still served; replace them when you visit each shop.
6. The shop PC app needs nothing: it talks to the address inside its own `config.ini`, and the old address still answers. A newly downloaded zip carries the new address.
7. If the new address shows a certificate error after 10 minutes: `docker compose logs caddy --tail 50` tells why (usually the A record is not yet pointing at this server). If the log keeps saying `order pending, authorizations remaining` and retries without ever getting the certificate (this happened on 2026-12-30 with `varnaa.duckdns.org`), one `docker compose restart caddy` starts a fresh attempt and got the certificate within a minute. Do not restart again and again: Let's Encrypt limits failed attempts. Setting `SITE_ADDRESS` back to the old name and running `docker compose up -d` undoes everything.
8. Only when no QR sheet or shop PC uses the old address any more (months), drop it from `SITE_ADDRESS`.

## 5e. Deleting a shop (platform admin only)
In `/admin`, press **🗑️ Delete** on the shop's row. The page first checks the shop:
- It **cannot be deleted** while an order is open (a customer is waiting, or has paid and not collected), while the shop still owes commission (press **Mark Settled** first), or while its sign-up waits for your decision.
- **Archive** (default): the shop vanishes from the list, its QR, link, shop PC and owner login stop working, customer files are deleted, customers' names, phone numbers and delivery details are blanked, and the shop name, address and owner email can be used again. Order amounts, commission and settlement records stay (the commission table shows the shop as "(archived)").
- **Erase completely**: removes every row and file of the shop. Offered only when the shop has no money records at all (no commission, no settlement, no paid order, no received setup fee).
- You must type the shop's name. An archive cannot be undone from the page (the database row stays with `archived_at` set, a developer could restore it).
- The shop PC of a deleted shop shows "cannot connect": remove the app from that PC.

## 5f. Delivery riders: approving, paying, passwords
Riders sign up on **`/rider`** in their phone browser (nothing to install). In `/admin`, the **Delivery riders** card:
- **Approve / Reject** a new sign-up. **Suspend** signs the rider out at once (wallet kept); **Allow again** undoes it.
- **Withdrawals to pay:** press **Pay in UPI app** (opens your UPI app with the rider's UPI ID and amount filled in), pay, then press **Paid** and type the UPI reference (UTR). Press **Not paid** with a reason if you cannot pay; the money returns to the rider's wallet and he sees the reason. A withdrawal can be marked paid once only.
- **Adjust wallet:** type `50` to add or `-50` to take away, with a note the rider can see. A wallet never goes below zero. Until patch B (riders delivering real orders) this is the only way to put money in a wallet, so you can test the whole flow.
- **Reset password:** shows a temporary password once; the rider's phone is signed out. He can change it under **My account**.
- **Rider money rules:** lowest withdrawal (default Rs.100) and the rider's share of the delivery fee (default 80%; used from patch B).
Accounts: every approval, suspension, payment, rejection, adjustment and setting change is written to the audit log. Keep the UTRs: they are your proof of payment.

## 6. If VPS Disk Alert Fires (> 80%)
1. Run manual cleanup: `docker compose exec api python -c "from app.cleanup import cleanup_old_files; cleanup_old_files()"`
2. Prune unused Docker build cache/images: `docker system prune -f`
3. Check old backups in `./backups` (14-day rotation runs in `backup.sh`).
