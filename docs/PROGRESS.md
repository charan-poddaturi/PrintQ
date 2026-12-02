# PrintQ Slow-Network & Production Hardening Progress

Branch: `slow-network` (branched from `hardening` at `ddd1f1f`)

## Done
- **0a** Base check verified on `hardening` (`ddd1f1f`) -> `slow-network`: 73/73 pytest (`backend/tests/` + `agent/test_agent.py`) passing with OOXML/Pillow fallback (LibreOffice not installed on Windows host); `printq-repros/run_all.py` all 8 sections exited `0`.
- **0b** Removed Razorpay routes (`/api/payments/create-order`, `/api/payments/verify`, `/api/payments/webhook` now 404), config keys, and `"razorpay"` payment method while keeping `razorpay_*` DB columns unused; kept & hardened `/api/upi-webhook/{shop_slug}` (actively surfaced in shopkeeper Settings) with `amount <= 0` guard alongside debit/credit/UTR deduplication. Verified 73/73 pytest passing.
- **0c** Enforced collected-only commission accounting (`backend/app/commission.py`, `uq_commission_ledger_job_id` migration `c1d2e3f4a5b6`): pending ledger rows are created idempotently only on `"collected"`, uncollected/cancelled jobs contribute `0.0`, status/payment/settle retries never duplicate or change totals, and settled jobs/periods are immutable (`409` on cancel/reprint). Verified `alembic check` + 74/74 pytest passing (`test_0c_commission_exact_collected_idempotent_and_settled_immutable`).
- **Step 1** Built `tools/netsim/` (`profiles.py`, `netsim_proxy.py`, `tc_netem.sh`, `measure_baseline.py`), measured baseline wire/latency/drop metrics locally via NetSimProxy (Docker daemon not running on host), and wrote `docs/SLOW_NETWORK_DESIGN.md`.
- **Step 2a** Added compact print-ready PDF preparation (`file_handler.prepare_compact_pdf` — A4 @ 200dpi image downscale, page-range pruning, N-up, stream/object compression), HTTP `Range` `206`/`416` + `X-File-SHA256`, `?since=` cursor on `/api/jobs`, `POST /api/jobs/pair` pairing codes, and kill switches (`ENABLE_CHUNKED_UPLOAD`, `ENABLE_OFFLINE_QUEUE`, `ENABLE_AGENT_PREDOWNLOAD`).
- **Step 2b** Configured `Caddyfile` + `docker-compose.yml` for HTTP/3 QUIC (`443/udp`), `encode zstd gzip`, long slow-upload proxy timeouts, and kill-switch env passthrough.

## In Progress
- **Step 2c** Upgrade `agent/agent.py` with queued pre-download, HTTP Range resume + SHA-256 verification, `>= 5s` adaptive conditional polling (`ETag` + `since`), full `pending_sync` outbox coverage, bad-job isolation, one-code pairing, and localhost Quick Print offline printing.

## Next
- **Step 1** Build `tools/netsim/` harness (`customer` & `shop` profiles), measure baseline vs Postgres/Caddy/Docker stack (or report env gaps honestly), write `docs/SLOW_NETWORK_DESIGN.md`.
- **Step 2** Compact print-ready server PDF + resilient pre-downloading Range/SHA-256 conditional-polling agent + Caddy HTTP/3 & zstd/gzip.
- **Step 3** Mobile-data customer flow (`<= 150 KB`, `<= 5 taps` after file selection, idempotency keys, adaptive resumable chunks, client photo downscale, persisted UPI return state, NAT-safe rate limits, Retry UX).
- **Step 4** Dashboard offline action queue + Quick Print offline polish + link-status indicator.
- **Step 5** Production observability, alerts, daily backup + restore verification, migration rehearsal + rollback doc, kill switches, `docs/PILOT.md`, `docs/RUNBOOK.md`.
- **Step 6** Full acceptance suite, load test, before/after table, and final `printq-repros/run_all.py`.
