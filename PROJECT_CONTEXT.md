# Varna: project context

Written 2026-12-29 from the repository as it stands on branch `varna-final` (main + delivery stages 1a/1b/1c + the Varna rename), the earlier working sessions and the owner's messages. Where something could not be checked it says so. Read `AI_HANDOFF.md` next.

## What it is

Varna (called PrintQ until 2026-12-25) is a QR-based print-shop service for Indian college-area print shops.

- A customer scans the shop's QR code, opens `/s/<shop-slug>` on their own phone, uploads files, picks options (colour, sides, paper, pages, copies, binding), sees the price and orders. They pay the shop at the counter or by UPI. They get an order code and a live tracker, and the phone buzzes when the print is ready.
- The shop PC runs a small Windows app (the "shop PC app", source `agent/agent.py`) that polls the server and prints on the shop's printers by itself.
- The shop owner uses `/dashboard` (queue, printers, prices, payments, closing report). The platform admin (the owner of Varna, Charan) uses `/admin` (shops, signups, commission, settings).

**The main goal:** the shop owner no longer receives files on WhatsApp and no longer saves customers' phone numbers. The queue and the owner's dashboard still exist, so never claim "no queue".

**Priority #1: simplicity for non-technical shop owners.** No config files, no terminal for owners, plain words, and a shop with one printer must see no new steps.

## People and money

| Who | Role |
|---|---|
| Charan | Owner and only developer. CS undergraduate (AI/ML). Applies patches himself on Windows PowerShell (`C:\dev\PrintQ`), opens PRs into `main`, merges when 3 CI checks are green, then upgrades the server. Wants short replies. |
| Shop owner / staff | Use `/dashboard`. Non-technical. |
| Customers | Students; mobile data, mostly Android phones. |

Business model: no subscription. ₹2,000 one-time onboarding fee plus 5% commission on print amount by default; the admin has a slider that links the two per shop. The admin collects commission manually and records it in the app (no payment gateway; Razorpay was removed). Delivery fees are not commissioned.

## Technology actually in the repository

| Part | What |
|---|---|
| Backend | Python, FastAPI, SQLAlchemy 2.1 (pinned), Alembic. Postgres 16 in production, SQLite in development and tests. `backend/app/`, routers in `backend/app/routers/`. |
| Worker | `backend/worker.py` converts Word/PowerPoint to PDF (LibreOffice) outside the web process (`CONVERSION_MODE=worker` in production). |
| Frontends | Plain HTML/JS/CSS in `frontend/` (no build step): `index.html` (customer), `dashboard.html` (shop), `admin.html` + `admin.js`, `join.html`, `portal.html`, `terms.html`, `run-anyway.html`, `i18n.js` (English, Telugu, Hindi), `idcard.js`, `sw.js` (push). |
| Shop PC app | `agent/agent.py` (Python, Windows mainly, Linux/CUPS too). Built into `Varna.exe` by GitHub Actions (`.github/workflows/shop-pc-app.yml`, PyInstaller), delivered as `Varna-ShopPC.zip`. |
| Deployment | Docker Compose: `db` (postgres:16-alpine), `migrate`, `api` (2 workers), `worker`, `caddy` (HTTPS, HTTP/3). `Caddyfile`, `vps_setup.sh`, `scripts/`. |
| CI | `.github/workflows/test.yml`: backend suite on SQLite and on Postgres 16, plus a Docker build and start-up check. |
| Live server | MilesWeb VPS plan SM-L1, paid until 14 Jan 2027. Domain today: a DuckDNS name (see `DEPLOYMENT_AND_MIGRATION.md`). Repository: `github.com/charan-poddaturi/PrintQ`. |

Data model (`backend/app/models.py`): Shop, PlatformSetting, User, DeliveryPlace, PaperOption, BindingOption, PricingRule, Job, JobFile, ShopTokenCounter, AgentHeartbeat, ShopPrinter, AuditLog, CommissionLedger, Settlement, IdempotencyKey, PairingLockout, UploadUsage. Alembic head: `7b1d4e8a2c60` (22 migration files).

## What is built (verified by the automated tests unless marked)

- Ordering: chunked, resumable uploads with SHA-256; Word/PowerPoint/image/PDF/ZIP handling; page ranges; per-shop pricing; order tracker with queue position; Telugu/Hindi; ID-card tool; push notification when ready.
- Shop side: queue, per-file printer override, closing report (cash, UPI, unpaid, delivery fees), pricing, QR poster, terms, offline action queue.
- Money: orders are unpaid/verifying/paid; cash or counter UPI; optional UPI SMS webhook that marks an order paid when the amount and the order code match; commission is booked only when an order is `collected`.
- Shop PC app: pairing by one-time code, key-free personalised download, start-up entry `VarnaAgent`, printer discovery, multi-printer routing, outbox for results when offline, 24 h local copy of files, `--test-print`, auto-collect of ready orders.
- Multi-printer (Task A of `docs/MULTI_PRINTER_SPEC.md`, merged to main in PR #3/#4): printers appear automatically from heartbeats; owner names/enables them and sets capabilities; routing by colour, paper, duplex and load; a job that cannot start waits with a reason instead of printing wrongly.
- Security and operations: per-IP pairing lockout, hashed shop keys, tenant-isolation test net (every route), rate limits, upload quotas and free-disk floor, request-size caps, security headers, daily encrypted backup + daily check + monthly restore drill, Telegram/webhook alerts, first-run admin bootstrap, production start-up guard.
- Delivery (new, off by default, admin approves per shop): owner toggle, delivery places with fees, pay-first by UPI, 4-digit handover code, "To deliver" board, unpaid delivery orders expire after 120 min, delivery details purged 24 h after the order ends.
- The rename to Varna: see `DECISIONS.md` for what changed and what deliberately did not.

## What is NOT built (do not describe these as working)

- No "nearby shops" discovery for customers. A customer reaches a shop only through its QR/link. Planned as delivery stage 1d (shop list by area).
- No freelance riders (delivery stage 2), no courier API.
- No Windows installer or background service. The "Print Bridge" in the master prompt is today's shop PC app (`Varna.exe`), which the owner double-clicks and which registers a start-up entry. See `TECHNICAL_ARCHITECTURE.md` section 6 for the gap list.
- No in-dashboard "Test print" button (only the command line `--test-print`).
- Code signing is skipped on purpose (cost), so Windows SmartScreen warns; `/run-anyway` explains the clicks.
- Several PCs per shop is not supported.
- Not tested anywhere by me: a real phone, a real printer, real Docker, real Windows. Automated tests and a Chromium run with fake printers only.

## Discrepancies found (documented, not hidden)

1. `AGENTS.md` was out of date (it named branch `multi-printer` and an old migration head). Corrected on 2026-12-29.
2. The master prompt calls for a "Print Bridge": it already exists as the shop PC app; only the installer/service part is missing.
3. The master prompt asks for shop discovery: not built, see above.
4. Earlier summaries said the Postgres database and the cron marker would be renamed: they are not, on purpose (see `DECISIONS.md`).

## Where to read next

`AI_HANDOFF.md` (rules and how to work) · `CURRENT_TASK.md` · `NEXT_STEPS.md` · `TECHNICAL_ARCHITECTURE.md` · `DEPLOYMENT_AND_MIGRATION.md` · `DECISIONS.md` · `DEVELOPMENT_LOG.md` · `docs/RUNBOOK.md` (server operations).
