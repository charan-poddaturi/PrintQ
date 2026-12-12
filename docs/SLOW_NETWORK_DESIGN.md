# PrintQ Slow-Network Baseline & Design Plan

> **Measurement Environment Note:** Docker Desktop daemon was not running on the Windows measurement host (`docker_compose_postgres: false`). Baseline measurements below were collected using `tools/netsim/measure_baseline.py` against a local seeded Uvicorn backend behind two TCP/HTTP throttling proxies (`tools/netsim/netsim_proxy.py`):
> - **`customer` profile:** 10 Mbps bandwidth cap, 100 ms RTT, 2% packet loss jitter, 10 s drop + mid-stream socket cut at 1.5 MB.
> - **`shop` profile:** 1 Mbps bandwidth cap, 300 ms RTT, 2% packet loss jitter, random 10–30 s drop + mid-stream download cut at 50%.
> - Use `tools/netsim/tc_netem.sh` and `python tools/netsim/measure_baseline.py --base-url http://127.0.0.1:80` on a Linux VPS running `docker compose` + Postgres + Caddy to repeat on production-equivalent containers.

---

## 1. Baseline Measurements (Before Optimizations)

| Metric | Observed Baseline | Target | Root Bottleneck |
|---|---:|---:|---|
| Customer page wire RX (`GET /s/test-shop` + config) | **17,007 B** (69,853 B HTML; 0 external reqs) | <= 150 KB (`~17 KB` wire) | Keep compact; strip/simplify excess form chrome for `<= 5` taps |
| Customer Time to Interactive (`customer` 10 Mbps / 100 ms) | **1,820.1 ms** (1.82 s) | <= 5.0 s | Healthy baseline; maintain zero external CDNs/fonts |
| Upload 5 MB PDF (`5,246,128 B`, clean link) | **4.23 s** upload (`5.50 s` to `ready`) | Resilient across 3 drops | Browser currently sends whole file or fixed chunks without reload resume |
| Drop at 1.5 MB during 5 MB upload | **`ConnectionError` — restarts from byte 0** | Resume without restarting from 0 | `directUpload` has no checkpoints; `startTusUpload` lacks checksum/reload resume/adaptive chunk size |
| `POST /s/{slug}/jobs` retried 2x on timeout | **Creates duplicate orders (`['Y-001', 'Y-002']`)** | Exactly 1 order | No `Idempotency-Key` support on state-changing endpoints |
| Dashboard poll bytes (`1 Mbps / 300 ms`) | First `827 B` (`200`); Idle `421 B` (`304`) | <= 1 KB idle | Good; needs `offline_queue` for mutations & link-status dot |
| Agent idle traffic / minute (20 polls + 3 heartbeats) | **~15,814 B/min** (`387 B` x 20 + `778 B` x 3) | < 6 KB/min (`>= 5 s` adaptive poll + `since`) | `POLL_INTERVAL=3` fixed default; heartbeat every 20 s; `/api/jobs?status=ready` polled uncached |
| Bytes downloaded per 5 MB scanned job | **5,238,786 B** (`5,246,128 B` raw) | ~60–80% smaller (`~1–1.5 MB`) | Server stores & serves raw PDF with unscaled multi-MB images and unselected pages |
| Time from "order created" to "printing starts" | **45.33 s** | Wait reduced via compact PDF + pre-download | Agent downloads 5.2 MB on-demand at print time over `1 Mbps` link |
| Agent PDF download cut at 50% (`shop` link) | **`ChunkedEncodingError`; server returns `200` on `Range`** | `206 Partial Content` resume + SHA-256 verify | Server ignores `Range`; agent writes directly to target file without `.part` + hash check |
| Dashboard status click during 2 s drop | **`ConnectionError` (action lost)** | Queued in `localStorage` & replayed | UI has no offline outbox or idempotency keys |

---

## 2. Design Plan (Priority 0: Dead Simple UX First)

### Step 2 — Keep the Shop Link Light
1. **Compact print-ready PDF (`backend/app/file_handler.py` & `routers/jobs.py`):**
   - Add `prepare_compact_pdf(...)`: filter to selected `page_range` only, impose N-up server-side when `pages_per_sheet > 1`, downscale oversized embedded raster images to ~A4 at 200 dpi (JPEG quality ~82 for color, lossless/grayscale for `bw`), and compress streams via `pypdf` `compress_content_streams()` (cached per file+options hash).
   - Expose HTTP `Range` (`206 Partial Content` + `Accept-Ranges: bytes`) and `X-File-SHA256` / `sha256` in `/api/jobs` metadata so agents verify exact integrity.
2. **Resilient Print Agent (`agent/agent.py`):**
   - Pre-download queued/upcoming jobs cleanly as soon as discovered; store `.part` temp files, resume via `Range: bytes=<offset>-`, and verify `SHA-256` before finalizing into cache.
   - Default poll interval `>= 5 s` with adaptive backoff (`5 s -> 30 s` when idle), `If-None-Match` + `since` delta cursor, strict HTTP timeouts (`connect=5s, read=20s`), and extended `pending_sync` SQLite outbox for heartbeats and status/error reports.
   - Isolate bad jobs (`try/except` around download/print): report failure to server via outbox, skip clean, never crash the poll loop.
   - Add **one-code agent pairing** (`POST /api/jobs/pair` or short pairing code) and **Quick Print** (`http://127.0.0.1:8766` served by agent locally for zero-internet shop counter printing).
3. **Caddy (`Caddyfile`):**
   - Enable `encode zstd gzip`, HTTP/3 QUIC (`443/udp` in `docker-compose.yml`), and generous `read_timeout` / `write_timeout` / `dial_timeout` on `reverse_proxy api:8000` for slow mobile uploads.

### Step 3 — Customer on Mobile Data (<= 5 Taps, <= 150 KB)
1. **Idempotency middleware/table:** Accept `Idempotency-Key` header on state-changing routes (`POST /jobs`, `POST /jobs/{token}/pay-intent`, `POST /upload-chunk/...`, `PATCH` dashboard mutations) backed by an `idempotency_keys` DB table (24 h TTL).
2. **Adaptive chunk upload & reload recovery (`frontend/index.html`):**
   - Client downscales oversized camera JPEGs/PNGs onto an offscreen canvas (`max 1654x2339` A4 @ 200 dpi, JPEG 0.85) before upload.
   - Adaptive chunk size (`256 KB` -> `512 KB` -> `1 MB` depending on measured throughput), 1 chunk in flight, exponential backoff retry, SHA-256 / chunk checksum verification, `localStorage` session checkpoint so page reload or network switch resumes remaining chunks, progress bar + live ETA.
3. **Form & token persistence across UPI app switch:** Persist customer form, options, active `upload_id`s, and confirmation `token`+`phone` in `localStorage` so returning from GPay/PhonePe/Paytm restores exact order status polling.
4. **NAT-friendly rate limits & error UX:** Key upload-chunk/status/pay-intent rate limits by `upload_id` / `token` / `phone` first with high shared-IP ceilings (`RATE_LIMIT_*`) and `Retry-After` headers. Render plain-language error banners with one-tap **Retry** buttons.
5. **Kill switches (`config.py`):** `ENABLE_CHUNKED_UPLOAD`, `ENABLE_OFFLINE_QUEUE`, `ENABLE_AGENT_PREDOWNLOAD` returned in shop config / heartbeat so features can be disabled cleanly without code edits.

### Step 4 — Shop Dashboard Offline Queue & Link Dot
- Track real link state (`Internet OK` / `Slow` > 2 s RTT / `Offline, printing continues`).
- Queue `mark paid`, `collect`, `reprint`, and status actions in `localStorage` with `Idempotency-Key` UUIDs when offline, replay sequentially on reconnect, while keeping `ETag` `304` + `visibilitychange` backoff (`<= 1 KB` idle poll).

### Step 5 — Production Safety
- Structured JSON logs with `X-Request-ID`, admin Telegram/email/webhook alerts (`alerts.py`: 5xx bursts, agent offline > 10 min, failed backup, disk > 80%), `scripts/backup.sh` + `scripts/restore_test.sh`, realistic migration rehearsal + rollback SQL notes, `docs/PILOT.md`, and `docs/RUNBOOK.md`.
