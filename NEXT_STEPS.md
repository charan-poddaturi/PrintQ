# Varna: next steps

Order matters. Each item names who acts. "Planned" means not built.

## M1 Milestone: the first real shop runs a full day on Varna

Done when all of these are true: patches 5 to 9 are merged and deployed; the shop PC app 1.4.1 (`Varna.exe`) is installed on the shop PC; a test print and then at least 10 real customer orders printed on the real printer without the owner touching a file on WhatsApp; the owner's closing report matches his cash and UPI; the next morning's backup exists.

Steps:
1. (Owner) Apply patches, build the app, upgrade the server (`CURRENT_TASK.md`).
2. (Owner) Decide the web address and, if wanted, register it (`DEPLOYMENT_AND_MIGRATION.md`). Best done before the shop is live.
3. (Owner) Visit the shop with the checklist (printed list of what to check; the artifact "shop visit checklist" still says PrintQ and should be refreshed by the AI first).
4. (AI) Refresh the shop-visit checklist artifact to say Varna.

## P1 Planned: simple onboarding in 5 steps (`TECHNICAL_ARCHITECTURE.md` section 8)

The pieces exist except the dashboard **Test print** button. Build order:
1. (AI) Test print from the dashboard: owner picks a printer, the server creates a one-page test job flagged `is_test` that does not count in reports or commission, the shop PC app prints it, the dashboard shows "printed" or the reason. Tests first, including: not counted in the closing report, not commissioned, files deleted at once, tenant isolation.
2. (AI) Put the five steps on one "Get started" card in the dashboard with ticks that turn green by themselves (paid, approved, PC connected, printer found, test printed).
3. (Owner, at a shop) Time a real owner doing it. Target under 10 minutes, no terminal.

## P2 Planned: prove the print-once guarantee on a real Windows PC

1. (AI) Write a manual test sheet: kill the app while a file is in the spooler, start it again; kill the PC power (owner does this); two printers; a printer out of paper; Wi-Fi drop during the status report.
2. (Owner) Run it at home with a real printer and report. Do not describe "never prints twice" as proven until this is done. Today's design never reprints automatically after a crash; the owner decides with **Reprint** or **Mark ready** (`TECHNICAL_ARCHITECTURE.md` section 7).

## P3 Planned: delivery stage 1d, a shop list by area

Customers pick a shop from a list by college or locality instead of only scanning a QR.
- Admin maintains areas; each shop lists the areas it serves (new table and migration, SQLite and Postgres).
- Public page `/shops?area=...` shows only shops that are active and have the delivery or pick-up setting the customer wants; no GPS in the first version.
- Tests: a shop that is not approved or is closed never appears; no shop data other than name, area, open/closed and delivery fee is exposed.

## P4 Freelance riders (decided 2026-12-31, see `DECISIONS.md` D-11)

- **Patch A (built, patch 11):** rider sign-up on `/rider`, admin approval, wallet, withdraw queue paid by UPI, admin wallet adjustment (also the only way to test earnings until patch B), two admin settings.
- **Patch B (not built):** riders see delivery orders and claim them (decide: the shop asks for a rider, or a board), pickup, delivery with the customer's 4-digit handover code, wallet credited with `riders.credit_earning` using the fee share setting, the rider's share added to the shop's commission bill (extra columns on `rider_wallet_entries`, a commission-table column, **Mark Settled** includes it, the archive blocker counts it), notifications, privacy (never show a customer's phone to a rider; room only after the rider has claimed), rider terms wording.
- Open: rider terms wording; what happens if a rider takes an order and vanishes (timeout and re-offer); Telugu and Hindi for the rider page.

## P5 Planned: shop PC app, installer and updates

- A simple installer or "install" button that copies the app to a fixed folder and registers the start-up entry (it already registers one by itself); an update that replaces the app without a new download. Signing is skipped (cost); keep the `/run-anyway` guide.
- Several PCs per shop (database change: a device table).

## P6 Housekeeping

- After a few days, delete the legacy cookie name and header value from `backend/app/auth.py` (and the test that proves them), and after a few months the browser-key shim in the three frontends.
- After the repository is renamed on GitHub: update the repository address (`DEPLOYMENT_AND_MIGRATION.md` section 3).
- Refresh `docs/PROGRESS.md` (it is a log from before the rename) or retire it into `DEVELOPMENT_LOG.md`.
- MilesWeb renewal or a cheaper server; staging server only after 10 to 15 shops.
- Razorpay or another payment gateway: not wanted now; revisit only if shops ask.

## Decisions waiting for the owner

1. Final web address (varna.duckdns.org if free, or a paid domain).
2. MilesWeb renewal before 14 Jan 2027.
3. Rename the GitHub repository now or later.
4. Whether delivery is switched on for the first shop (needs his approval in the admin page for that shop and patch 7 deployed).
