# PrintQ 1-Shop, 1-Week Production Pilot Plan

## Scope
- **Duration:** 7 consecutive days (Mon–Sun)
- **Scale:** 1 real print shop (active college/commercial counter, >= 30 orders/day)
- **Infrastructure:** Single Indian-region VPS (2 vCPU, 4 GB RAM, 40 GB SSD), Docker Compose (`db`, `migrate`, `api --workers 2`, `worker`, `caddy`), daily cron running `./scripts/backup.sh`

## Pre-Pilot Checklist (Day 0)
- [ ] Run `./vps_setup.sh` cleanly with a real domain + SSL + `APP_ENV=production` + random `SECRET_KEY`
- [ ] Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` and send one test alert
- [ ] Complete `./docs/PAIRING_CHECKLIST.md` on the shop PC (< 5 minutes, unattended observer confirms zero config-file editing)
- [ ] Print shop QR poster via `/admin` or `/dashboard` QR tab and tape it at the counter
- [ ] Run `./scripts/backup.sh` and `./scripts/restore_test.sh` once to confirm backup restore passes

## Daily Log (Admin — 5 minutes each evening)
Record in a simple daily log:
1. Total orders created vs `collected` vs `failed`/`cancelled`
2. Agent uptime (`agent_offline` alerts received? auto-recovered?)
3. Customer upload failures / retries reported at counter
4. Commission ledger sum vs collected jobs GMV (`commission == sum(collected jobs)`)
5. VPS disk % (`df -h`), RAM usage, and container restart count (`docker compose ps`)
6. Daily backup status (`printq_YYYYMMDD.sql.gz` present & non-empty)

## Go / No-Go Criteria (End of Day 7)
Launch to additional shops (**GO**) ONLY if ALL criteria pass:
- **Order completion:** >= 99% of submitted valid files print cleanly without manual intervention
- **Upload resilience:** Customers complete multi-MB uploads on mobile 4G/5G inside the shop with zero duplicate orders
- **Commission accuracy:** Platform commission total equals `sum(collected jobs * shoprate)` with zero discrepancies
- **Agent unattended stability:** Zero unexplained crashes requiring manual terminal restarts; Quick Print works during any Wi-Fi outage
- **Backup & alerts:** 7/7 daily backups succeeded, restore test passed, zero unhandled 500 alerts unresolved
