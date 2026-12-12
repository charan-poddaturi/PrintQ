# Multi-printer support + final verification — full spec

Used by the stage prompts. Read only the section your stage names. Project rules are in `AGENTS.md` (read it first).

## TASK A: simple multi-printer support for one shop

### Why
Shops often have 2+ printers (e.g. B&W laser + colour inkjet + sometimes an A3). Today the agent supports only **three fixed slots** (`[printers] bw / color / a3` in `config.ini`, `pick_printer()` in `agent/agent.py`) and the shop owner must edit a text file. Worse, `check_all_printers_health()` **pauses the whole queue if any one configured printer has a fault** — so one printer out of paper stops the other printer too. The server doesn't know which printer prints what (only a raw name list in `AgentHeartbeat.printer_names`).

### Goal (the user experience)
> The agent finds every printer on the shop PC by itself. The owner opens the dashboard, sees "Your printers", ticks which ones to use and what each can do (B&W / Colour / A3 / Double-sided). Orders then go to the right printer **automatically**. If one printer jams, the others keep printing. The owner can still override per order with one dropdown. Customers never see or choose printers.

Zero setup for single-printer shops: auto-detect → it just works exactly as today.

### A1. Backend

**New table `shop_printers`** (migration after `f4a5b6c7d8e9`):
`id`, `shop_id` (FK, indexed), `os_name` (exact OS printer name, not null), `display_name` (nullable, ≤60 chars), `is_enabled` (bool), `supports_color` (bool), `supports_bw` (bool, default true), `paper_sizes` (string, e.g. `"A4,A3"`, default `"A4"`), `supports_duplex` (bool), `is_default` (bool), `is_virtual` (bool), `online` (bool), `faults` (text, JSON list), `last_seen_at`, `created_at`. `UNIQUE(shop_id, os_name)`.
Also add to `JobFile`: `printer_id` (nullable FK → `shop_printers.id`, **owner override**) and `printed_on` (nullable string, which printer actually printed).

**Heartbeat** (`POST /api/jobs/heartbeat`, `backend/app/routers/jobs.py` ~line 300, schema in `backend/app/schemas.py` ~line 188): keep the existing `printer_names` / `printer_health` fields for backward compatibility and add optional
`printers: [{name, ok, faults[], color?, a3?, duplex?, virtual?}]`.
- Cap: ≤ 20 printers, name ≤ 200 chars, ≤ 5 faults each ≤ 100 chars; strip control characters. Treat everything from the agent as untrusted.
- Upsert in the same transaction. **First time a printer is seen:** insert with inferred capabilities; virtual printers (Microsoft Print to PDF, OneNote, XPS, Fax, PDF writers — see `_VIRTUAL_PRINTER_HINTS` in the agent) are inserted **disabled**; if the shop has no default yet, the first enabled real printer becomes default. **Afterwards:** a heartbeat may only update `online`, `faults`, `last_seen_at`. It must **never overwrite the owner's edits** (name, enabled, capabilities, default).
- Never auto-delete printers. A printer not seen for > 10 minutes shows as "not connected".
- Heartbeat response additionally returns `printers_config`: enabled printers with `{id, os_name, display_name, color, bw, paper_sizes, duplex, default}` so the agent can route. (Keep existing `enable_agent_predownload` key.)

**Queue endpoint** (the one `fetch_queued_jobs()` calls): for each file include `printer_override: {id, os_name} | null`.

**Job status PATCH** (`PATCH /api/jobs/{id}/status`): accept optional `files_printed: [{file_id, printer}]`, store in `JobFile.printed_on` (validate file belongs to that job and shop, cap length).

**Dashboard endpoints** (`backend/app/routers/dashboard.py`; reuse the existing shop-scoped auth dependency pattern used there):
- `GET  /api/dashboard/printers` → list with status.
- `PATCH /api/dashboard/printers/{printer_id}` → any of `display_name`, `is_enabled`, `supports_color`, `supports_bw`, `paper_sizes` (subset of `A4,A3,A5,Legal,Letter`), `supports_duplex`, `is_default`. Setting `is_default` clears the others **atomically** (exactly one default per shop); disabling the default promotes another enabled printer.
- `PATCH /api/dashboard/jobs/{job_id}/files/{file_id}/printer` body `{printer_id: int|null}` → set/clear override. Only allowed while that file hasn't printed yet (job still queued, or failed/being reprinted). Write an audit-log row.
- Include per-file `printer` (override) and `printed_on` in the dashboard queue payload; include printers in the ETag source (`etag_src`, dashboard.py ~line 165) so the UI refreshes.
- **Tenant isolation**: shop A must never read or change shop B's printers or files (return 404). Add explicit tests.

### A2. Agent (`agent/agent.py`)

**Discovery**: extend `discover_printers()` to return detailed info. Windows: `win32print.DeviceCapabilities` (colour device, A3 in paper list, duplex); Linux: `lpoptions -p NAME -l` / `lpstat`. Best-effort only; fall back to name hints ("colour"/"color", "A3"). Capabilities are just *initial guesses* — the owner confirms them in the dashboard.

**Routing — one pure function** `choose_printer(file_opts, printers_config, health_map, load_map, override)` (unit-testable, no I/O):
1. If the file has an owner **override** and that printer is enabled → use it. If it is faulty, **wait** (do not silently reroute; the dashboard shows why, and the owner can clear the override).
2. Candidates = enabled ∧ matches `color_mode` (colour needs `supports_color`, B&W needs `supports_bw`) ∧ supports `paper_size` ∧ healthy. Prefer duplex-capable when `sides == "double"` (soft preference only — keep today's behaviour if none).
3. Pick the candidate with the **fewest pending files**; tie → the shop default; tie → name order (deterministic).
4. No printer is capable at all (e.g. A3 job, no A3 printer enabled) → **do not print on the wrong paper**; leave the job queued and report a clear reason to the dashboard ("No printer set up for A3 colour").
5. Capable printers exist but all faulty → only **those** jobs wait.
6. **Backward compatibility:** if the server sent no `printers_config` (old server, or heartbeat not yet done) fall back to the legacy `config.ini` `[printers]` + `pick_printer()` exactly as today.

**Security**: use a server-supplied `os_name` **only if it appears in the locally discovered printer list**; never pass server strings to a shell; subprocess calls stay list-form.

**Per-printer fault isolation**: replace the global pause with a per-printer health map. Heartbeat sends `printers[]` with `ok/faults` for each. Global `paused` (AUTO-PAUSED banner) is true only when **all** enabled printers are faulty (or none enabled). Jobs for healthy printers keep flowing. Also fix head-of-line blocking: a job waiting for a faulty printer must not block jobs behind it.

**Per-file idempotency**: today `already_printed(conn, job_id, attempt)` is per job. Add a table (e.g. `printed_files(job_id, file_id, attempt, printer, status, ts)`) so after a crash/restart a file is **never printed twice and never skipped silently**. Read `check_interrupted_printing_jobs()` and keep its current safety semantics, extended to per-file. A job is `printing` when its first file starts, `ready` when all files are done; keep today's rule for partial failure (≥1 printed → ready with agent_note, 0 printed → failed). Send `files_printed` in the status PATCH.

**Phase 1 (ship first, commit, tests green):** sequential processing + routing + fault isolation + per-file idempotency.
**Phase 2:** one worker thread per printer, so two printers print **at the same time** (that's the whole point of owning two printers). Each worker has its own FIFO; an `in_flight` set guarantees a job/file is never dispatched twice; SQLite access via a lock or per-thread connection; job completion is aggregated when its last file finishes. Add `[agent] parallel_printers = true` in `config.example.ini` as a kill switch — `false` must fall back to Phase 1 behaviour. Keep `wait_for_spooler_drain` semantics per printer.

**Setup wizard** (`run_setup_wizard`, ~line 1500): stop asking for the three printer slots. Pairing only; tell the user "your printers will appear in the dashboard". Keep `[printers]` in config as the legacy fallback.

**Quick Print** (localhost page, `start_quick_print_server`): add a "Printer" dropdown ("Auto" + enabled/discovered printers) via a new `GET /printers` on the same server and an optional `printer` form field on `POST /print`. The value must be validated against the locally discovered list. **All existing checks stay** (Host/Origin/token, copies 1–500, body ≤ 50 MB). Extend the existing Quick Print attack tests.

### A3. Dashboard UI (`frontend/dashboard.html`; existing hook near line 937 reads `printer_names`)

- Settings → **"Printers"** card. One row per printer: status dot (green "Ready" / red + fault text / grey "Not connected"), editable name, **Use** switch, chips **B&W / Colour / A3 / Double-sided**, radio **Main printer**. Empty state: "No printers found. Make sure the PrintQ Agent is running on the shop PC."
- One-printer shops: show a single calm line ("1 printer connected: HP LaserJet ✓"), chips tucked under "Advanced". No new decisions.
- Order cards: when ≥ 2 printers are enabled show a small **"Print on: Auto ▾"** dropdown (Auto + enabled printers); after printing show "Printed on: X".
- Top status: "2 printers ready" or "Printer 2: out of paper — Printer 1 still printing".
- Escape all printer names with the existing `esc()` helper. Don't break the offline outbox (`printq_dash_outbox`); if a printer-settings change can't be sent offline, show a friendly "You're offline, try again" message instead of failing silently.

### A4. Tests that must exist

Backend: migration upgrades from scratch **and** from the previous head (SQLite; also run once against Postgres — see TASK C); heartbeat upsert never clobbers owner edits; virtual printers inserted disabled; exactly one default after any sequence of edits; caps/sanitising of agent input; tenant isolation (shop A vs shop B on every new endpoint); override only before printing; old agents (no `printers` field) still work.
Agent (fake printers via monkeypatching `discover_printers` / `get_printer_health` / `print_file`; runs on any OS): `choose_printer` table-driven cases (override, colour, A3, duplex, load balancing, tie-breaks, no capable printer → waits with reason, all faulty → waits); **printer 2 fault doesn't block printer 1**; no head-of-line blocking; crash-restart mid-job → no double print and no lost file; legacy fallback with no server config; server-sent name not in local list is ignored; Quick Print `printer` validation; Phase 2: two files print concurrently, `in_flight` prevents duplicates, `parallel_printers=false` equals sequential.

### A5. Acceptance scenarios (all must pass in tests)
1. Shop with 1 printer: behaves exactly as before, no dashboard action needed.
2. Shop with B&W + colour printers: B&W order → B&W printer, colour order → colour printer, with zero owner setup beyond the "Colour" tick on the colour printer (if auto-detection missed it).
3. Both idle, five B&W orders → spread by load across B&W-capable printers.
4. Colour printer out of paper → B&W orders keep printing; dashboard says which printer and why; colour orders wait; refilling resumes automatically within ~10 s.
5. A3 order with no A3 printer → stays queued with a clear reason; nothing printed on A4.
6. Owner overrides one order to printer 2 → it prints there; if printer 2 is faulty it waits and says so.
7. Kill the agent mid-job and restart → no duplicate, no missing file.
8. Old agent + new server and new agent + old server both work.

### A6. Docs
Add a short "Adding a second printer" (3 steps, plain words) to `docs/PILOT.md` and `docs/PAIRING_CHECKLIST.md`, a troubleshooting line in `docs/RUNBOOK.md` section 1, and one line in `README.md`.

---

## TASK B: browser-level resilience tests

Extend the existing `tools/netsim/` harness / `acceptance_suite.py` (read it first). With Playwright + Chromium (`context.set_offline(True)`, and CDP `Network.emulateNetworkConditions` for slow 3G):
1. **Upload resume:** start a chunked upload of a multi-MB PDF, go offline mid-way, come back online → upload resumes from saved chunks (no restart from 0) and the order completes with correct page count.
2. **Dashboard offline queue:** go offline, mark an order Paid/Cash, come back online → change is replayed exactly once, UI shows synced state, no duplicate rows.
3. **No console errors** on `/s/<slug>`, `/dashboard`, `/admin` during all of the above.
4. Customer flow on a slow connection still completes (no infinite spinner; friendly retry text).
Fix any real bug you find (test first). Report anything you can't fix.

## TASK C: final verification (before you say "done")

1. Full backend suite + agent suite green (counts in your report). If a Postgres is available, run backend tests and one concurrency probe (20 parallel order creations with the same idempotency key → exactly 1 order) against Postgres 16 (`postgresql+psycopg2://`).
2. Run the app locally with `ENABLE_SEED=true` and click through once: customer order → dashboard → agent (fake printers) → ready. Check server logs for tracebacks.
3. Small cleanup: `/api/network-info` (`backend/app/main.py` ~line 226) publicly exposes the server's private LAN IP; in `APP_ENV=production` return only `effective_url` (and make `frontend/portal.html` tolerate `lan_url: null`). Test it.
4. Grep for leftovers: `admin123`, `staff123`, `razorpay`, `change-me` should only appear in dev-only places/docs.
