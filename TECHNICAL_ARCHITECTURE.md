# Varna: technical architecture

"Built" means it is in the repository and covered by tests. "Planned" means it is a proposal only. Nothing marked planned exists in code.

## 1. Shape of the system

```
Customer phone ──HTTPS──┐                         ┌── Shop PC (Windows): Varna.exe (shop PC app)
Shop owner (browser) ───┼──► Caddy ─► api (FastAPI, 2 workers) ◄── polls every few seconds over HTTPS
Platform admin (browser)┘      │            │                       prints on the shop's printers
                               │            ├─► db  (Postgres 16)
                               │            └─► uploads volume (customer files, deleted when an order ends)
                               └─ worker (LibreOffice conversions)   migrate (alembic upgrade head, runs before api)
```

The shop PC always calls out to the server; the server never calls the shop. That is why shops need no router settings.

## 2. Backend (`backend/app/`)

- `main.py`: app, security headers, static page routes, start-up guard (`APP_ENV=production` refuses a default `SECRET_KEY` or the old default DB password), background scheduler for clean-up.
- Routers: `shop_public.py` (`/s/{slug}/...` customer side: shop config, uploads, create order, status, my-orders, UPI link), `dashboard.py` (`/api/dashboard/...` owner/staff), `admin.py` (`/api/admin/...`), `jobs.py` (`/api/jobs/...` shop PC app), `join.py`, `account.py`, `agent_app.py` (download of the shop PC app), `payments.py` (UPI SMS webhook), `qr.py`.
- Admin page layout (`frontend/admin.html` + `admin.js`): six sections (Overview, Shops, Signups, Money, Riders, Account) chosen by the address hash (`/admin#riders`); a tab bar on a phone, a side menu on a PC. The Overview lists what waits for the admin (`attentionItems`/`navBadges`, pure functions run by `tests/test_admin_layout.py` with node); each loader reports its count through `reported()`. Every control keeps its old element id, so each click handler and test still finds it; `#ridersCard` must keep wrapping all rider buttons (one click listener).
- Auth: JWT bearer for the dashboard; for the admin page an HttpOnly cookie `varna_admin_session` plus the header `X-Requested-With: Varna` on state-changing calls (`auth.py`; the old cookie name and header value are still accepted for 24 h). Shop PC app: per-shop API key (stored only as a hash) in `X-API-Key`.
- Idempotency (`idempotency.py`): an order-creating request carries an `Idempotency-Key`; a repeated key returns the first answer instead of creating a second order. Tests cover two workers racing.
- Cleanup (`cleanup.py`, called by the scheduler in `main.py`): delete files of finished orders after `FINISHED_DELETE_MINUTES` (10), of unfinished/failed orders after `AUTO_DELETE_HOURS` (24), half-finished chunked uploads after `ABANDONED_UPLOAD_HOURS`, expire unpaid delivery orders, purge delivery details.
- Money: `pricing.py`, `commission.py` (ledger row created once, only when an order is `collected`; settled periods are immutable), `payments.py` (matches a credit SMS to an order by the order code like `A-007` and the amount; the text prefix before the code does not matter, so notes from before the rename still match).
- Alerts (`alerts.py`): Telegram and/or webhook when configured, otherwise log only.
- Deleting a shop (`shopdelete.py`, routes `GET/POST /api/admin/shops/{id}/delete-check|delete`): `Shop.archived_at` marks an archived shop (hidden, slug and owner emails renamed to free them, keys cleared, files and customer details removed, money records kept); erase removes every row and is allowed only without money records. Both refuse while orders are open or commission is unpaid. See `DECISIONS.md` D-10.

## 3. Order life cycle (`Job.status`)

`awaiting_payment` (delivery orders only, before UPI is confirmed) → `queued` → `printing` → `printed` → `ready` → (delivery only) `out_for_delivery` → `collected` (for a delivery order "collected" means delivered). Also `cancelled`, `failed`.

- Payment status is separate: `unpaid` / `verifying` / `paid`.
- Commission is booked at `collected` only, on the print amount (`total_price`), never on the delivery fee.
- A delivery order is never queued for printing before it is paid, cash is refused for it, and the shop PC app's auto-collect skips it (server and app both guard this).
- Handover code (`Job.delivery_code`): shown only to the customer through `POST /s/{slug}/my-orders` (order code + phone). Never in the public status endpoint, the owner queue, the agent view or the delivery action response.

## 4. Shop PC app (`agent/agent.py`)

Loop: heartbeat (reports printers, health, what is waiting) → `GET /api/jobs` → download files ahead of time → route each file to a printer → print → `PATCH /api/jobs/{id}/status` → on network failure keep the result in a local outbox (`agent_state.db`) and replay it. Keeps a readable copy of each order for 24 h. Settings in `config.ini` beside the app (`server.url`, key or one-time pairing code). `VARNA_CONFIG` (or the old `PRINTQ_CONFIG`) points to another settings file.

## 5. Printers and routing (built)

- Printers are reported in every heartbeat and stored in `shop_printers` (`printers.py`). Virtual printers (PDF, OneNote, XPS, fax) are inserted disabled so a real order never "prints" into a file.
- The owner edits name, on/off, colour/B&W, paper sizes, duplex, default; heartbeats never overwrite those edits.
- `choose_printer` / `route_one` / the ready-waiting split in the agent pick a printer by capability and current load; a job starts only when all its files can print now; a job with no capable or healthy printer waits with a stated reason and does not block the ones behind it. The owner can override the printer for a file (`PATCH /api/dashboard/jobs/{id}/files/{file_id}/printer`).
- Safe fallback today = wait and say why. There is no silent fallback to a wrong printer.

## 6. Print Bridge: what exists and what is planned

The master prompt's "Windows Print Bridge" is, today, the shop PC app above. Gap list against the prompt:

| Wish | State |
|---|---|
| Background agent that starts with Windows | Built: start-up entry `VarnaAgent` (registered by the app); runs without a black window in the frozen build. |
| Printer discovery | Built (heartbeat). |
| Test print | Built as `--test-print` on the command line only. **Planned:** a "Test print" button in the dashboard that queues a one-page test job for the chosen printer and shows the result. |
| Installer | Not built. Today: unzip, double-click `Varna.exe`, accept the SmartScreen warning (`/run-anyway`). **Planned:** a signed installer only once there is budget; until then keep the zip. |
| Auto-update | Not built. The dashboard shows an update notice with the SHA-256 and a download button (H6 part 1). |
| Several PCs per shop | Not built (needs a database change: a device table). |

## 7. Automatic printing and duplicate-print prevention

- Built: an order is printed without any owner approval as soon as it is queued (for a delivery order: once it is paid). The owner does not tap anything per order.
- Built, orders: a duplicate **order** is prevented by idempotency keys (server side) and by the customer page resending the same key after a network drop.
- Built, prints (`agent/agent.py`): the app keeps a local table `printed_files` (job, file, attempt, printer, status). Before sending a file to the printer it records `printing`, afterwards `printed`. On the next start a file already marked `printed` is skipped ("already printed, not printing it again"). Results go to the server through an outbox that is replayed after an outage.
- Built, restart: a job found in `printing` whose files are all marked `printed` is moved to `ready` by itself. A job interrupted **before** all files are marked is NOT re-printed automatically: after 10 minutes the app logs a warning and the owner sees it in the dashboard and chooses **Reprint** or **Mark ready**. So a crash can cost one owner tap but cannot silently print twice.
- Not proven: this has only run in automated tests with fake printers. The window "printer accepted the file, PC lost power before `printed` was written" has never been exercised on a real Windows PC and spooler. Do not claim more than the paragraph above. See `NEXT_STEPS.md` P2.
- Note: `auto_collect_unpaid` (a shop setting) decides whether the app marks a **ready** order collected by itself even before payment is marked; it does not decide whether printing starts.

## 8. Planned: 4–5 step shop onboarding

Today the steps exist but are spread over three screens. Target flow (all pieces except step 5's button exist):

1. Owner opens `/join`, enters shop details, ticks the terms, pays the ₹2,000 setup fee by UPI and sends the reference. *(built)*
2. Admin approves with one tap; the owner receives a login. *(built)*
3. Owner signs in and taps one big **Connect your PC** button: downloads `Varna-ShopPC.zip` that already contains the shop's settings and a one-time pairing code. *(built)*
4. Owner opens `Varna.exe` (first time: the `/run-anyway` page shows the two clicks). The app pairs itself and lists the printers it found. *(built)*
5. Owner taps **Test print** and then **Print the QR poster**. *(Test print button: planned; poster: built)*

Measure of success: a non-technical owner finishes in under 10 minutes with no terminal. Never tested with a real shop yet.

- Riders (`riders.py`, `routers/rider.py`, `routers/admin_riders.py`, tables `riders`, `rider_wallet_entries`, `rider_withdrawals`, page `frontend/rider.html` + `rider.js`): see `DECISIONS.md` D-11. Rider token has claim `typ: "rider"`, `sub` = rider id, `pwv` = password fingerprint, lifetime 7 days; `auth.get_current_user` refuses it and `riders.get_current_rider` accepts nothing else (Authorization header only, never a cookie). Money rules live in `riders.py` (`credit_earning`, `adjust`, `request_withdrawal`, `mark_paid`, `reject_withdrawal`); settings in `platform_settings` keys `rider_min_withdrawal` and `rider_fee_share_pct`.

## 9. Planned: delivery and discovery (not built)

- Stage 1d: a customer chooses a shop from a list by area (college/locality), instead of only scanning a QR. Area list maintained by the admin; no GPS in the first version.
- Stage 2: freelance riders. Wallet, sign-up, approval and payout are built (patch A); picking up and delivering orders and the shop's bill for the rider's share are patch B (`NEXT_STEPS.md` P4).
- Courier API: an option for shops without own riders; not designed.

## 10. Where to look when something breaks

`docs/RUNBOOK.md` (server), `docs/SECURITY.md`, `docs/SLOW_NETWORK_DESIGN.md`, `docs/MULTI_PRINTER_SPEC.md`, tests in `backend/tests/` and `agent/test_*.py`.
