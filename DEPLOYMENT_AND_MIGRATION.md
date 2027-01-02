# Varna: deployment and migration

Nothing in this file has been done on the live server by an AI session. Every server or DNS step below is the owner's (Charan's) own action. Server operations in general: `docs/RUNBOOK.md`.

## 1. The live setup today

- One MilesWeb VPS (plan SM-L1), IP `103.191.209.91`, paid until 14 Jan 2027. Project folder on the server: `~/PrintQ`. Docker Compose services: `db`, `migrate`, `api`, `worker`, `caddy`.
- Web address today: `printq.duckdns.org` (a free DuckDNS name). Caddy gets the HTTPS certificate by itself (Let's Encrypt).
- Upgrade routine after a merge to `main`: SSH in (key login only), `cd ~/PrintQ && git pull && ./scripts/upgrade.sh`. The script builds all images, runs `alembic upgrade head` in the `migrate` container, restarts, and refreshes the cron lines.
- After a merge that changes the shop PC app: GitHub, Actions, **Build shop PC app**, Run workflow, wait for green (the server refuses to hand out an app older than the version it expects).
- Not moving to AWS Amplify (decision of 2026-12-29): the app needs a server for uploads, a database and a Windows-app download; Amplify hosts static front-ends. Not planned.

## 2. Deploying the Varna rename (patches 8 and 9)

Order: patches 5, 6, 7 (delivery) first, then 8 (rename), then 9 (documents). Do not apply the earlier "Varna patch 1/2 rebuilt" files: they were built without the delivery stages.

1. Apply, push, PR into `main`, merge when 3 checks are green (commands in the chat).
2. Run **Build shop PC app** (the app is now `Varna.exe`; version 1.4.2).
3. On the server: `cd ~/PrintQ && git pull && ./scripts/upgrade.sh`. No database migration comes with the rename. The delivery stage 1c migration `7b1d4e8a2c60` (column `jobs.delivery_code`) comes with patch 7.
4. What people notice: every page says Varna. Nobody is logged out (the old cookie is read for 24 h; saved settings in browsers are copied to the new names on the first page load). Shop PCs keep working and keep the old start-up entry until they download the new app; the new app removes the old entry.
5. Rollback: revert the merge on `main` and run the upgrade again. The migration `7b1d4e8a2c60` can be downgraded to `9a8b7c6d5e4f` (tested on Postgres), and it only matters if patch 7 is also rolled back.

## 3. The domain: moving to a Varna address (not done; waiting for the owner)

Intended temporary name: `varna.duckdns.org`.

**Availability cannot be checked from the AI workspace** (its network cannot resolve any DuckDNS name, not even the live one). So it is unknown whether `varna` is free. The owner finds out in one minute: sign in at duckdns.org, type `varna` in the box, press **add domain**. If the name is taken DuckDNS says so; pick another (for example `varna-print` or `varnaprint`), and use that name everywhere below.

Cost: DuckDNS and Let's Encrypt are free. DuckDNS is a hobby service without a service guarantee; for real shops a paid domain (about ₹700 to ₹1,000 a year for a `.in` name, an estimate to be checked with a registrar) is the proper answer and costs nothing extra to switch to later, because the steps are the same (`docs/RUNBOOK.md` section 5d).

Steps (all by the owner; nothing here has been executed):

1. At duckdns.org register the name; in its `current ip` box put `103.191.209.91`; press **update ip**.
2. On the owner's Windows PC: `nslookup varna.duckdns.org` must answer `103.191.209.91` (can take minutes).
3. On the server: `cd ~/PrintQ && nano .env` and set exactly (new name first, old name second):
   ```
   SITE_ADDRESS="varna.duckdns.org, printq.duckdns.org"
   BASE_URL=https://varna.duckdns.org
   ```
4. `docker compose up -d`. Caddy requests the certificate itself. Ports 80 and 443 (TCP) and 443 (UDP, for HTTP/3) must stay open. Check `https://varna.duckdns.org` and the old address both show the home page. If a certificate error persists after 10 minutes: `docker compose logs caddy --tail 50`.
5. Print the QR sheets again from the admin page (they carry `BASE_URL`).
6. Keep the old name in `SITE_ADDRESS` for months. Shop PC apps installed earlier have the old address inside their `config.ini`, and printed QR sheets carry it.

What the domain change resets, because browsers keep data per address: the owner and the admin log in again once; customers' saved "my orders", drafts and notification permission on that phone start empty on the new address. This is why the change is best made before real shops go live.

Places in the code or docs that mention the address, to update if the final name differs from `varna.duckdns.org`: the fallback address in `agent/agent.py` (`run_setup_wizard`: `https://varna.duckdns.org`), `docs/RUNBOOK.md` section 5d, this file, and `.env` on the server.

Also pending (owner's decision): rename the GitHub repository from `PrintQ` to `Varna`. GitHub redirects the old address. After renaming: `git remote set-url origin https://github.com/charan-poddaturi/Varna.git` on every clone, and change `AGENT_APP_ZIP_URL` (and the legacy URL) in `backend/app/config.py`; also the clone lines in `README.md`, `DEPLOYMENT_GUIDE.md`, `docs/RUNBOOK.md`; then remove the rules for the repository address from `backend/tests/test_brand.py`.

## 4. Names that did not change, and why

Short list here; the full table with reasons is the `RULES` list in `backend/tests/test_brand.py` and `DECISIONS.md` D-4.

- Postgres database and user `printq` (`docker-compose.yml`): the data lives in a Docker volume under that name; renaming means a dump/restore with downtime and risk, and gains nothing a user sees.
- Backup file prefix `printq_<time>.sql.gz.age`, cron marker `# printq-managed`: the backup, check and restore-drill scripts find backups by that name and the installer finds its own cron lines by that marker; renaming either would orphan existing backups or install the cron lines twice.
- Push-key seed in `backend/app/push.py`: changing it invalidates every customer's push subscription.
- Server folder `~/PrintQ`, repository address: the owner's own steps (see above).

If a rename of the database is ever wanted: take a backup, `pg_dump` to a file, create the new database, restore, point `DATABASE_URL` and the three compose services at it, test, keep the old volume for a month. Not recommended before there is a reason.

## 5. HTTPS and certificates

Caddy handles it: any name in `SITE_ADDRESS` gets a Let's Encrypt certificate automatically and renews it. Let's Encrypt limits how many certificates it issues per domain per week; a handful of changes is fine, repeated failed attempts are not (check the logs rather than retrying in a loop). Security headers and HSTS are set by the app (`main.py`).

## 6. Costs to know (estimates, check current prices)

- VPS renewal at MilesWeb: decision needed before 14 Jan 2027; cheaper or free-tier alternatives were offered but not researched yet.
- Domain: ₹0 on DuckDNS, a paid `.in` name roughly ₹700 to ₹1,000 a year.
- SMS/WhatsApp, payment gateway, code-signing certificate: none in use. A code-signing certificate would remove the Windows SmartScreen warning but costs real money every year; skipped on purpose.
- Telegram alerts: free.
