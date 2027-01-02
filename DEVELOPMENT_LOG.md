# Varna: development log

Reconstructed on 2026-12-29 from the git history of `main`, the patch files the owner applied, `docs/PROGRESS.md` and the working sessions. Dates are commit dates (UTC dates of the commits). Entries before 2026-12-11 are not listed individually (126 commits on `main` at `5c927d2`). If this log and the code disagree, the code wins; write the difference down here.

## Earlier (before 2026-12-11)
Foundation: customer page, shop dashboard, shop PC app, idempotent orders, offline queues, slow-network work (`docs/SLOW_NETWORK_DESIGN.md`, `docs/PROGRESS.md`).

## December 2026

| Date | What |
|---|---|
| 12-11 / 12-12 | Shop PC app keeps a readable copy of each order for 24 h; `--test-print`; demo-day setup. |
| 12-14 / 12-15 | Phone buzz when ready; day-end summary; ID-card tool; Telugu and Hindi; owner self-signup with UPI fee and one-tap approval; join page. |
| 12-16 | One download, one double-click shop PC app with the shop's settings inside. |
| 12-17 | Security round: CORS closed, API docs hidden in production, security headers, request-size cap, PyJWT instead of python-jose, upload and token hardening, owner-only controls. |
| 12-19 | Per-shop terms (setup fee, commission), terms page, one black-and-white theme, "Connect your PC" button. |
| 12-20 / 12-21 | Order tracker; files deleted when an order finishes; fee/commission slider; upload quotas and free-disk floor (H3); Postgres in CI and Docker check (H4, T1). |
| 12-22 | Encrypted backups, daily check, monthly restore drill (H5); update notice, published SHA-256, Run-anyway guide (H6 part 1); shop keys stored only as hashes, own webhook secret, key-free download (H2, A2). |
| 12-23 | H2 follow-up; tenant-isolation tests for every route and a fix they found (T2). |
| 12-24 | Tests for clean-up, duplicate-request protection, the worker and the converter timeout (T3). PR #4 merged. |
| 12-25 | Converter: plain message for the customer, stop all of LibreOffice on a timeout, tidy temp folders (PR #5). The product is named Varna (decision). |
| 12-26 | Fix: the backup schedule was never installed on a real server (PR #6, "patch 4"). Around these days the owner raised his worry about the domain name and widened the rename to "even the domain and all"; he also proposed the delivery idea. |
| 12-26 to 12-28 | Delivery stage 1a (patch 5), 1b (patch 6), 1c (patch 7). Gap found and fixed in 1c: the shop PC app auto-collects `ready` orders after 30 minutes and would have mislabelled a delivery order. |
| 12-28 | Remaining-pending list reviewed with the owner; order agreed: finish pending work, then rename everywhere before real shops. |
| 12-30 | Server upgraded and rename live. New address `varnaa.duckdns.org` (DuckDNS name with two a's) works with HTTPS after one Caddy restart (Let's Encrypt order had stuck). Old address kept. Delete-shop feature built (patch 10, see D-10). |
| 12-31 | Freelance riders, patch A (patch 11): `/rider` page, admin approval, wallet ledger, withdraw queue paid by UPI, two settings (see D-11). Backend 527 passed, 21 skipped, 0 failed (rider tests 35, one new isolation test). Patch B not built. |
| 01-02 | Admin page reorganised (patch 13): one menu with six sections instead of one long page of seven cards; the Overview lists what is waiting (signups, rider withdrawals and approvals, unpaid setup fees, commission to collect) and the menu shows badges. Same theme and colours; no server change. New `test_admin_layout.py` (13 tests: every control in its section and used once, shortcuts valid, the list rules run with node). Walked through in Chromium at phone and PC width with seeded data. Not shown on a real phone by an AI session. |
| 01-01 | Bug found by the owner on his own PC: the Windows app flashed black console boxes (it ran PowerShell every 5 minutes to list printers, without hiding the window). Every program the app starts now goes through one helper that hides the window; a test reads the source and fails if anything bypasses it. App version 1.4.2 (patch 12). Agent suite 111 passed. Not run on real Windows by an AI session. |
| 12-29 | Rename rebuilt on top of 5, 6, 7 and finished (patch 8): visible names, shop PC app files and start-up entry, internal names with fallbacks, a reasoned allow-list test for the old name. Handoff documents written (patch 9). Backend 467 passed, 21 skipped; agent 106 passed. |

## Test counts over time (backend suite)
96 (early regression sweep) → 401 (T3) → 452 (delivery 1c) → 467 (rename, with new tests for the old-session fallbacks and the repo-wide name check) → 512 (delete shop: 491 passed + 21 skipped) → 548 (riders patch A: 527 passed + 21 skipped).

## Known gaps carried forward
Real printer, real phone, real Docker, real Windows: never run by an AI session. See `NEXT_STEPS.md` P2.
