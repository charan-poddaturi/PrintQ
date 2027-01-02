# Varna: current task

Last updated 2026-12-31.

## Task

Finish the pending work (delivery stages 1a to 1c), then rename the product from PrintQ to Varna everywhere before the first real shop goes live, and leave handoff documents so any other agent can continue.

## Status

| Part | State |
|---|---|
| Delivery stage 1a (owner switch, places, admin approval) | Built, tested, delivered as patch 5. |
| Delivery stage 1b (customer orders for delivery, pays by UPI first) | Built, tested, delivered as patch 6. |
| Delivery stage 1c (out for delivery, handover code, safety nets, expiry, privacy) | Built, tested (backend 452 passed at the time, Postgres up/down/up, Chromium run), delivered as patch 7. Patch 7 must be deployed **before** any shop enables delivery, because without it the shop PC app would auto-collect a printed delivery order after 30 minutes. Delivery is off by default, so nothing is exposed until a shop is approved. |
| Rename: what people see (patch 8, part 1 and 2) | Done and tested. |
| Rename: internal names (patch 8, part 3) | Done: backend 467 passed, 21 skipped, 0 failed; agent 106 passed; Chromium run proves that saved logins, drafts, orders and the language carry over. Postgres migrations were not touched by the rename, so no Postgres run was needed. |
| Handoff documents (patch 9) | Written (this set of 8 files). |
| New domain | **Done (owner's step, 2026-12-30):** the owner holds `varnaa.duckdns.org` (two a's); the server `.env` serves it and the old `printq.duckdns.org`, both with HTTPS. Code and documents keep saying `varna.duckdns.org` as the fallback; a paid `.in`/`.com` domain comes after the first real shop (before it installs the shop PC app, if possible). |
| Delete a shop (patch 10) | Built and tested (see `DECISIONS.md` D-10 and `docs/RUNBOOK.md` 5e). Needs the migration `c4d9e2b7a315` on the server (`./scripts/upgrade.sh` does it). |
| Freelance riders, patch A (patch 11) | Built and tested (see `DECISIONS.md` D-11, `docs/RUNBOOK.md` 5f). Needs migration `d5a3f7c19e24` (`./scripts/upgrade.sh` does it). Riders cannot earn from real orders until patch B. |
| Freelance riders, patch B | Not built: claim orders, deliver with the handover code, wallet credit, the shop's bill for the rider share (`NEXT_STEPS.md` P4). |
| Repository rename on GitHub | Owner's step; not done. |

## What the owner has to do now (in this order)

1. Apply patch 5, 6, 7 if not all applied (they are in one branch `delivery`), then patch 8 and patch 9 on a new branch. PR, 3 green checks, merge.
2. GitHub, Actions, **Build shop PC app**, Run workflow (app version 1.4.2).
3. Server: `cd ~/PrintQ && git pull && ./scripts/upgrade.sh`.
4. Register `varna` at duckdns.org (or tell me the name he got) and follow `DEPLOYMENT_AND_MIGRATION.md`.
5. Report the result of the real-printer test at the shop and check the Sunday backup.
6. Decide the MilesWeb renewal (paid until 14 Jan 2027).

## Not verified by anyone yet

A real phone on mobile data, a real printer, real Docker build and start, the Windows app's start-up entry on a real PC after the rename, push notifications under the new origin. Automated tests and a Chromium run with fake printers exist for the rest.

## Next milestone

First real shop runs a full day on Varna (see `NEXT_STEPS.md` M1).
