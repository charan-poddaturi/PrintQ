# Varna: handoff for the next AI agent

Read `PROJECT_CONTEXT.md` first, then this file, then `CURRENT_TASK.md` and `NEXT_STEPS.md`. Also read `AGENTS.md` (rules for coding agents). Keep these documents up to date when you change something: update `CURRENT_TASK.md` at the end of every task, add a line to `DEVELOPMENT_LOG.md`, and record a decision in `DECISIONS.md` when you make one.

## 1. Who you work for and how

- Charan, student developer and sole owner. He wants **short answers, few tokens** ("caveman mode"), one clear next action, and commands he can paste.
- He works on Windows PowerShell in `C:\dev\PrintQ`. He cannot always reach his laptop (college). He applies work as **patch files** because the AI workspace cannot push to his repository: `gh` gets a 403 and you can `git fetch` but never push.
- His routine for a patch: `git checkout main; git pull; git checkout -b <branch>; $p = Get-ChildItem -Path $HOME\Downloads -Filter "<name>*.patch" | Select-Object -First 1; git am -3 $p.FullName; git push -u origin <branch>`; open a PR into `main`; merge when the 3 CI checks are green; on the server `git pull` then `./scripts/upgrade.sh`. If a patch changes the shop PC app he also runs the GitHub workflow **Build shop PC app**.
- Never push to `main` (or `slow-network`). Do not delete the `multi-printer` branch.
- Do not change production DNS, servers or infrastructure, and do not deploy, without his explicit say-so. Do not move to AWS Amplify.
- Never print or store secrets: shop keys, webhook secrets and the backup private key are shown once and stored hashed or not at all; the SSH key stays on his PC.

## 2. Rules that have been stated again and again

1. Simplicity for non-technical shop owners first.
2. Never print twice, never lose an order.
3. Do not weaken security; add tests when touching it.
4. Alembic owns the schema. New migrations chain after the current head (`python -m alembic heads`; today `7b1d4e8a2c60`), must work on SQLite **and** Postgres, and need a unique revision id (a clash made `CycleDetected` once). Test upgrade, downgrade, upgrade.
5. Test first: write the failing test, watch it fail, then fix. For safety nets also do a mutation check (break the code on purpose, see the test fail, restore).
6. One stage at a time. Report honestly what was **not** tested: real phone, real printer, real Docker, real Windows.
7. Never delete or weaken a test. Do not refactor unrelated code. Do not upgrade pinned dependencies except for a `pip-audit` finding.
8. Never claim something is built that is not (see `PROJECT_CONTEXT.md` "NOT built").

## 3. How to run things

```bash
cd backend && python -m pytest tests -q        # about 4 minutes; 467 passed, 21 skipped (Postgres-only) on 2026-12-29
cd agent   && python -m pytest -q              # 106 passed
```
- **Run only one `tests/test_api.py` run at a time.** It starts a live uvicorn on port 8765 and uses one shared SQLite file. After a pause kill a stale `uvicorn` first. Run the long suite in the background and log to a file.
- Postgres check (needed whenever a migration changes): `pg_ctlcluster 16 main start` (user `postgres`), create two empty databases, set `DATABASE_URL` and `TEST_POSTGRES_URL` (see `AGENTS.md`), run `alembic upgrade head`, `alembic check`, downgrade one step, upgrade again, then the tests. Stop Postgres afterwards.
- New API route: register it in the tenant-isolation net in `test_api.py` (`test_t2_every_route_is_part_of_the_isolation_net`), with an attack using another shop's ids.
- New customer-facing text: add Telugu and Hindi to `frontend/i18n.js` (a test enforces it).
- Anything that says the old name: `backend/tests/test_brand.py` fails unless a rule explains it.
- Real-browser checks: Playwright with `/usr/bin/google-chrome`, own server on a spare port and own SQLite file (see scripts used in earlier sessions, not kept in the repo).
- Files are LF. Edit with a tool that keeps line endings (Python with `newline=""`).
- `backend/.coverage` must never be committed.

## 4. Where things are

| Need | File |
|---|---|
| Models | `backend/app/models.py` |
| Customer ordering, my-orders, UPI link | `backend/app/routers/shop_public.py` |
| Owner dashboard API, delivery action, reports | `backend/app/routers/dashboard.py` |
| Shop PC app API | `backend/app/routers/jobs.py` |
| Delivery rules and handover code | `backend/app/delivery.py` |
| Clean-up and expiry | `backend/app/cleanup.py` (scheduler in `main.py`) |
| Printers (server side) | `backend/app/printers.py` |
| Shop PC app | `agent/agent.py` (printing, routing, outbox, setup, start-up entry) |
| Pages | `frontend/*.html`, `frontend/i18n.js` |
| Server operations | `docs/RUNBOOK.md`, `scripts/`, `docker-compose.yml`, `Caddyfile`, `vps_setup.sh` |

## 5. Delivery feature: things that must not be broken

- Delivery orders start `awaiting_payment`, never print before paid, refuse cash, and `amount_due = total_price + delivery_fee`; commission is on `total_price` only.
- The handover code is returned only by `POST /s/{slug}/my-orders` (order code + phone). Check any new endpoint, log line, push text or page for leaks of `delivery_code`.
- The shop PC app must not auto-collect a delivery order (both the server and the agent guard this; a test exists for each).
- `collected` means delivered for a delivery order, which keeps commission and file clean-up unchanged.

## 6. Traps seen so far

- The shop PC app collects `ready` orders by itself after 30 minutes. Any new status that follows `ready` must be considered there.
- The closing report once summed `total_price` only and under-counted delivery orders; use `amount_due`.
- `test_brand.py` once flagged a leftover only after stacking branches; run it after every merge of branches.
- The earlier branch `varna-rename` and the patches "Varna patch 1/2 rebuilt" are obsolete; the rename lives in patch 8.
- `gh` and network access from the workspace are restricted (an allowlist). A refusal is final; do not try to get around it. Say so and ask the owner to attach the file instead.

## 7. Open facts you must not guess

- Whether the real printer test at the shop (checklist item A1) passed: not reported yet.
- Whether the Sunday backup ran: not reported yet (`ls -la ~/PrintQ/backups | tail -4`, `tail -5 ~/PrintQ/backups/cron.log` on the server).
- Whether `varna.duckdns.org` is free: unknown (cannot be checked from the workspace).
- Whether MilesWeb is renewed: not decided (paid until 14 Jan 2027).
