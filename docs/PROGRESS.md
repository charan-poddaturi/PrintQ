# PrintQ Slow-Network & Production Hardening Progress

Branch: `slow-network` (branched from `hardening` at `ddd1f1f`)

## Done
- **0a** Base check verified on `hardening` (`ddd1f1f`) -> `slow-network`: 73/73 pytest (`backend/tests/` + `agent/test_agent.py`) passing with OOXML/Pillow fallback (LibreOffice not installed on Windows host); `printq-repros/run_all.py` all 8 sections exited `0`.
- **0b** Removed Razorpay routes (`/api/payments/create-order`, `/api/payments/verify`, `/api/payments/webhook` now 404), config keys, and `"razorpay"` payment method while keeping `razorpay_*` DB columns unused; kept & hardened `/api/upi-webhook/{shop_slug}` (actively surfaced in shopkeeper Settings) with `amount <= 0` guard alongside debit/credit/UTR deduplication. Verified 73/73 pytest passing.
- **0c** Enforced collected-only commission accounting (`backend/app/commission.py`, `uq_commission_ledger_job_id` migration `c1d2e3f4a5b6`): pending ledger rows are created idempotently only on `"collected"`, uncollected/cancelled jobs contribute `0.0`, status/payment/settle retries never duplicate or change totals, and settled jobs/periods are immutable (`409` on cancel/reprint). Verified `alembic check` + 74/74 pytest passing (`test_0c_commission_exact_collected_idempotent_and_settled_immutable`).
- **Step 1** Built `tools/netsim/` (`profiles.py`, `netsim_proxy.py`, `tc_netem.sh`, `measure_baseline.py`), measured baseline wire/latency/drop metrics locally via NetSimProxy (Docker daemon not running on host), and wrote `docs/SLOW_NETWORK_DESIGN.md`.
- **Step 2a** Added compact print-ready PDF preparation (`file_handler.prepare_compact_pdf` — A4 @ 200dpi image downscale, page-range pruning, N-up, stream/object compression), HTTP `Range` `206`/`416` + `X-File-SHA256`, `?since=` cursor on `/api/jobs`, `POST /api/jobs/pair` pairing codes, and kill switches (`ENABLE_CHUNKED_UPLOAD`, `ENABLE_OFFLINE_QUEUE`, `ENABLE_AGENT_PREDOWNLOAD`).
- **Step 2b** Configured `Caddyfile` + `docker-compose.yml` for HTTP/3 QUIC (`443/udp`), `encode zstd gzip`, long slow-upload proxy timeouts, and kill-switch env passthrough.
- **Step 2c** Upgraded `agent/agent.py` with queued pre-download, HTTP Range resume + SHA-256 verification, `>= 5s` adaptive conditional polling (`ETag` + `since`), extended `pending_sync` outbox on heartbeat/status writes, bad-job isolation, one-code pairing, and offline localhost Quick Print (`127.0.0.1:8766`).
- **Step 3a** Added DB-backed `Idempotency-Key` support (`idempotency.py`, `d2e3f4a5b6c7_3a_idempotency_keys.py`) across `POST /jobs`, `pay-intent`, `upload-chunk/*`, and dashboard mutations; subject-keyed NAT-safe rate limits (`50` concurrent customers behind 1 IP without 429); `GET /upload-chunk/{id}/status` + SHA-256 chunk/file checksums; and kill switches in `/s/{slug}/config`.
- **Step 3b** Upgraded `frontend/index.html` (79 KB raw, 0 external CDNs/fonts): client-side photo downscaling (`<= 1654x2339`), adaptive 256 KB–1 MB resumable chunks with SHA-256 + reload/network-switch checkpoint + ETA + 1-tap Retry, `Idempotency-Key` submit/pay-intent headers, and persisted form + token across UPI app round-trips.
- **Step 4** Added shop dashboard offline action queue (`printq_dash_outbox`, sequential `Idempotency-Key` replay on reconnect/visibility), live link-status dot (`Internet OK` / `Slow` / `Offline, printing continues`), Quick Print link, and pairing code + printable QR sheet in `/dashboard` & `/admin`.
- **Step 5a** Added structured JSON HTTP/error logs with `X-Request-ID`, deduplicated Telegram/webhook admin alerts (`backend/app/alerts.py`) on 500s, agent offline >10m, and disk >=80%.
- **Step 5b** Added `scripts/backup.sh`, `scripts/restore_test.sh`, `scripts/upgrade.sh`, `scripts/verify_backup_and_migration.py` (tested SQLite backup/restore + realistic `2e0e5609ec27 -> head -> b4c8e21a9f03 -> head` migration & rollback), kill-switch toggle verification (`test_5b_kill_switches_and_backup_migration_roundtrip`), `docs/PILOT.md`, `docs/RUNBOOK.md`, and `docs/PAIRING_CHECKLIST.md`.

## In Progress
- **Step 6** Acceptance tests (Playwright <=5 taps + <=150KB + TTI<=5s, 5MB upload across 3 drops & switch, POST /jobs 3x idempotency, 50 concurrent customers behind 1 IP, agent 50% cut Range+SHA-256 resume, offline Quick Print, idle dashboard <=1KB, 50-client / 3-shop / 200-job load test, before/after table, and final `printq-repros/run_all.py`).

## Next
- Push `slow-network` (not `main`), restart port 8000 daemon on latest code, and compile final report.
- **Step 4** Dashboard offline action queue + link status dot ("Internet OK" / "Slow" / "Offline, printing continues").
- **Step 5** Production observability, alerts, daily backup + restore verification, migration rehearsal + rollback doc, kill switches, `docs/PILOT.md`, `docs/RUNBOOK.md`.
- **Step 6** Full acceptance suite, load test, before/after table, and final `printq-repros/run_all.py`.
