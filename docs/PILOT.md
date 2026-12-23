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
- [ ] Give each pilot owner the one-page "Run anyway" guide (`/run-anyway` on the PrintQ address) before they install the shop PC app

## Adding a second printer (3 steps, 2 minutes)
1. Plug in / install the new printer on the shop PC in Windows like any printer. Restart **PrintQ Agent** (or wait ~1 minute).
2. Open the dashboard → **Settings → Printers**. The new printer is listed. Switch it **on** and tick what it can do (B&W / Colour / Double-sided / A3).
3. Send a test order. It prints on the right printer by itself. If a printer runs out of paper the others keep printing, and the dashboard says which one needs attention.

## Day 0 two-printer test (at the shop, ~20 min)
- [ ] **First, a test page per printer** (agent folder, venv on): `python agent.py --test-print "Exact printer name"`. It prints one page through the same code real orders use and says OK or FAILED. Add `--color` on the colour printer: the three blocks must print in colour. Run `python agent.py --test-print` with no name to see the printer names.
- [ ] Both printers show in **Settings → Printers**; Print-to-PDF is off; exactly one is **Main**
- [ ] One B&W order → B&W printer. One colour order → colour printer
- [ ] Pull the paper tray of one printer → other printer keeps printing; dashboard names the faulty printer; put paper back → waiting order prints by itself
- [ ] Open an order → **Print on** → pick a printer → it prints there
- [ ] Switch the agent off mid-order and on again → no page printed twice, none missing

## Daily Log (Admin — 5 minutes each evening)
Record in a simple daily log:
1. Total orders created vs `collected` vs `failed`/`cancelled`
2. Agent uptime (`agent_offline` alerts received? auto-recovered?)
3. Customer upload failures / retries reported at counter
4. Commission ledger sum vs collected jobs GMV (`commission == sum(collected jobs)`)
5. VPS disk % (`df -h`), RAM usage, and container restart count (`docker compose ps`)
6. Daily backup status (`printq_<time>.sql.gz.age` present & non-empty; the 04:00 check did not alert)

## Go / No-Go Criteria (End of Day 7)
Launch to additional shops (**GO**) ONLY if ALL criteria pass:
- **Order completion:** >= 99% of submitted valid files print cleanly without manual intervention
- **Upload resilience:** Customers complete multi-MB uploads on mobile 4G/5G inside the shop with zero duplicate orders
- **Commission accuracy:** Platform commission total equals `sum(collected jobs * shoprate)` with zero discrepancies
- **Agent unattended stability:** Zero unexplained crashes requiring manual terminal restarts; Quick Print works during any Wi-Fi outage
- **Backup & alerts:** 7/7 daily backups succeeded, restore test passed, zero unhandled 500 alerts unresolved
