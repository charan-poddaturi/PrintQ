# Varna — instructions for AI coding agents

This file is read automatically by coding agents (OpenCode and similar). Follow it for every task in this repo.
The work is going to **real print shops in production**. The owner wants **no errors and nothing complicated for users**.

## Name

The product is called **Varna** (decided 2026-12-25; it was PrintQ). Everything says Varna: pages, alerts, messages, the shop PC app and its files (`Varna.exe`, `Varna-debug.exe`, folder and zip `Varna-ShopPC`, start-up entry `VarnaAgent`), the build workflow, the docs. These names keep the old spelling **on purpose**, because they are invisible and renaming them would lose data or log people out: the database name and user `printq`, docker project, volume and container names, the server folder `~/PrintQ`, the GitHub repository `charan-poddaturi/PrintQ` (rename it on GitHub yourself, then fix `git remote set-url` and the default zip URL in `config.py`; GitHub redirects the old address), the cookie `printq_admin_session`, saved-login and offline-queue keys (`printq_jwt`, `printq_dash_outbox`, `printq_shop_slug`), the `X-Requested-With: PrintQ` header value, and test data such as `printq@okbank`. Old installs are tolerated on purpose: the server accepts a release zip holding `PrintQ.exe` and falls back to the `PrintQ-ShopPC.zip` release asset; the new app deletes the old `PrintQAgent` start-up entry. The web address is only configuration (`SITE_ADDRESS`, `BASE_URL` in `.env`; see docs/RUNBOOK.md 5d). `backend/tests/test_brand.py` checks both sides; run it after touching any text.

## Project

Varna = QR-based print-shop SaaS (called PrintQ until 2026-12-25). Customers scan a QR → open `/s/<shop-slug>` on their **own mobile data**, upload files, choose options, order, pay the shop directly (counter or UPI) — **no Razorpay, no payment gateway**. The shop PC runs a **PrintQ Agent** (`agent/agent.py`, Windows mainly, Linux/CUPS too) on shop Wi-Fi that polls the cloud server and prints. The admin collects commission from shops manually and records it in the app. Backend: FastAPI + SQLAlchemy 2.1 (pinned) + Alembic (Postgres in prod, SQLite in dev/tests), vanilla-HTML frontends in `frontend/`, deployed with Docker + Caddy on one VPS (`vps_setup.sh`, `docs/RUNBOOK.md`).

**Non-negotiables**
1. **Simplicity is priority #1.** Shop owners are non-technical. No config files to edit, no terminal commands for owners, plain words in the UI. A shop with one printer must see **no new steps**.
2. **Never print twice, never lose an order.** Idempotency and crash recovery matter more than speed.
3. **Don't weaken existing security/robustness**: per-IP pairing lockout, one-time pairing codes, Quick Print localhost checks (Host/Origin/per-run token), upload secrets, `safe_equal` constant-time compares (`backend/app/safecmp.py`), idempotency keys, rate limits, request-size caps. If a change touches these, add tests.
4. **Alembic owns the schema.** Never use `create_all` outside tests. New migration must chain after the current head `3c4d5e6f7a8b` (check with `python -m alembic heads`) and work on SQLite **and** Postgres.
5. **Every change comes with a test.** Write the failing test first, then the fix. Commit after each green step with a clear message.
6. Do not refactor unrelated code. Do not upgrade pinned dependencies — except to fix a vulnerability reported by `pip-audit` (run the full test suite after, and say so in the commit).

## State of the project (don't redo or break these)

Already done and verified (regression sweep S1–S7, R1–R10 all passing; 96 backend tests): duplicate-order race under 2 workers (idempotency keys), pairing brute-force protection, Quick Print cross-site protection, upload secrets / file-theft fix, chunked resumable uploads with SHA-256, agent outbox + pre-download, dashboard offline outbox, commission ledger only counts `collected`, structured logs + Telegram/webhook alerts, shop PC update notice, published SHA-256 and the /run-anyway guide (audit H6, the no-database-change part; several PCs per shop is NOT done), daily backup (encrypted with age, only encrypted files go off-server) + daily backup check + monthly restore drill scheduled by `vps_setup.sh` (audit H5), shop PC keys stored only as hashes, resettable, with their own webhook secret and a key-free download that pairs itself (audit H2 and A2), first-run admin bootstrap, demo credentials hidden in production UI, non-ASCII input can no longer cause HTTP 500, page range accepts `all` and typographic dashes.

**Not verifiable by earlier sessions** (keep in mind, flag in your report, don't claim them): real `docker compose build/up`, Caddy HTTP/3, the Windows agent printing to a real printer / autostart, Telegram + rclone delivery (incl. the encrypted off-server copy), a real phone on 4G.

## How to run the tests
```bash
cd backend && python -m pytest tests -q       # needs LibreOffice for docx/pptx conversion tests; SQLite; all must pass (401 at T3; 21 of them run only on PostgreSQL)
cd agent && python -m pytest -q               # uses a temp config, no config.ini needed; expected baseline: 101 passed
```
CI (`.github/workflows/test.yml`) runs the backend suite twice, on SQLite and on PostgreSQL 16 (the production database), plus a Docker build and start-up check. To run it on PostgreSQL yourself, with two empty databases:
```bash
cd backend
DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/printq_test \
TEST_POSTGRES_URL=postgresql+psycopg2://user:pass@localhost:5432/printq_race \
python -m pytest tests -q
```
Adding an API route? `test_t2_every_route_is_part_of_the_isolation_net` (in `backend/tests/test_api.py`) fails until the route is put in one of its lists (attack / list / own action / public) and, if it takes a shop's ids, given an attack with another shop's ids. Tests that need a database of their own (`test_idempotency.py`, `test_worker.py`) use `tests/dbfixture.py`, which gives SQLite always and a fresh PostgreSQL database when `TEST_POSTGRES_URL` is set. The converter tests use a stand-in for LibreOffice, so they need no LibreOffice.
Write new tests so they pass on both: no SQLite-only options or SQL, and `ORDER BY` whenever a test takes "the first" row (PostgreSQL returns rows in no fixed order).
(On Windows, `backend/tests/test_ops_scripts.py` runs bash scripts; if `bash` is missing those can fail for that reason only. Never delete or weaken tests.)

## Working rules
- Work on branch `multi-printer`. Never push to `main`/`slow-network`. Push `multi-printer` and let the owner review.
- Do **one stage at a time** (see `docs/MULTI_PRINTER_SPEC.md` and the owner's stage prompts). Finish, run tests, commit, report, then stop.
- Write the failing test first, then the fix. Commit after each green step with a clear message.
- Read a file before editing it. Do not refactor unrelated code. Do not upgrade pinned dependencies (security fixes from `pip-audit` excepted).
- If a baseline test fails before you change anything, tell the owner first.
- Never claim something works on a real printer / real phone / real Docker unless you actually ran it there.
- If you hit a limit or are unsure, stop and say exactly which stage/step you stopped at and what is left.
