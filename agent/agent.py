"""
PrintQ Shop Agent
=================
Polls the PrintQ cloud server for queued print jobs, downloads PDFs,
prints them with the correct settings, and reports status back.

Features
--------
- Polls every N seconds (exponential backoff when server unreachable)
- Never double-prints: idempotent via local SQLite record
- Prints job ticket (cover slip) for manual steps (binding, paper type, notes)
- Applies: duplex, colour/mono, copies, page range, pages-per-sheet, orientation
- Windows: SumatraPDF CLI  |  Linux/macOS: lp (CUPS)
- Heartbeat every 30 s so dashboard shows "online"
- Survives restarts, auto-starts with Windows (via startup registry)
"""

import configparser
import ctypes
import hmac
import json
import logging
import os
import platform
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

# ── Load config ──────────────────────────────────────────────────────────────

BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CONFIG_FILE = Path(os.environ["PRINTQ_CONFIG"]) if os.environ.get("PRINTQ_CONFIG") else (BASE_DIR / "config.ini")

def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        cfg.read(CONFIG_FILE)
        return cfg
    if "--setup" in sys.argv or "--list-printers" in sys.argv:
        cfg["server"] = {"url": "http://localhost:8000", "api_key": "PASTE_YOUR_API_KEY_HERE"}
        cfg["printers"] = {"bw": "Microsoft Print to PDF", "color": "Microsoft Print to PDF", "a3": "Microsoft Print to PDF"}
        cfg["agent"] = {"poll_interval": "3", "max_backoff": "60", "separator_page": "true"}
        return cfg
    logging.critical("config.ini not found next to agent. Run with --setup first. Exiting.")
    sys.exit(1)

CFG = load_config()

SERVER_URL      = CFG["server"]["url"].rstrip("/")
API_KEY         = CFG["server"]["api_key"]
if "--server" in sys.argv:
    _si = sys.argv.index("--server")
    if _si + 1 < len(sys.argv):
        SERVER_URL = sys.argv[_si + 1].rstrip("/")
if "--key" in sys.argv:
    _ki = sys.argv.index("--key")
    if _ki + 1 < len(sys.argv):
        API_KEY = sys.argv[_ki + 1].strip()
PRINTERS            = dict(CFG["printers"])          # bw, color, a3
POLL_INTERVAL       = max(5, int(CFG["agent"].get("poll_interval", 5)))
IDLE_MAX_POLL       = max(POLL_INTERVAL, int(CFG["agent"].get("idle_max_poll", 30)))
MAX_BACKOFF         = int(CFG["agent"].get("max_backoff", 60))
HTTP_TIMEOUT        = (5, 20)
ENABLE_PREDOWNLOAD  = CFG["agent"].get("predownload", "true").strip().lower() in ("1", "true", "yes", "on")
QUICK_PRINT_PORT    = int(CFG["agent"].get("quick_print_port", 8766))
SEPARATOR_PAGE      = CFG["agent"].get("separator_page", "true").strip().lower() in ("1", "true", "yes", "on")
AUTO_WHATSAPP       = CFG["agent"].get("auto_whatsapp", "false").strip().lower() in ("1", "true", "yes", "on")
AUTO_COLLECT_SECS   = int(CFG["agent"].get("auto_collect_seconds", 120))
SUMATRA_PATH        = CFG["agent"].get("sumatra_path", "SumatraPDF.exe")
CACHE_DIR           = Path(CFG["agent"].get("cache_dir", "./cache"))
DB_PATH             = Path(CFG["agent"].get("db_path", "./agent_state.db"))
LOG_FILE            = CFG["agent"].get("log_file", "./agent.log")

CACHE_DIR.mkdir(parents=True, exist_ok=True)

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("printq-agent")

# ── Local state DB ────────────────────────────────────────────────────────────

def init_db(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS printed_jobs (
            job_id      INTEGER PRIMARY KEY,
            printed_at  TEXT NOT NULL,
            status      TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS printed_attempts (
            print_key   TEXT PRIMARY KEY,
            printed_at  TEXT NOT NULL,
            status      TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ready_queue (
            job_id      INTEGER PRIMARY KEY,
            ready_ts    REAL NOT NULL,
            collected   INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_sync (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            method      TEXT NOT NULL,
            path        TEXT NOT NULL,
            payload     TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
    """)
    conn.commit()

def enqueue_sync(conn: sqlite3.Connection, method: str, path: str, payload: dict):
    conn.execute(
        "INSERT INTO pending_sync (method, path, payload, created_at) VALUES (?, ?, ?, ?)",
        (method.upper(), path, json.dumps(payload), datetime.utcnow().isoformat()),
    )
    conn.commit()

def flush_pending_sync(conn: sqlite3.Connection):
    """Retry any status/sync calls queued during temporary Wi-Fi outages."""
    rows = conn.execute(
        "SELECT id, method, path, payload FROM pending_sync ORDER BY id ASC"
    ).fetchall()
    for row_id, method, path, payload_raw in rows:
        try:
            payload = json.loads(payload_raw)
        except Exception:
            conn.execute("DELETE FROM pending_sync WHERE id = ?", (row_id,))
            conn.commit()
            continue
        ok = api_patch(path, payload) if method == "PATCH" else api_post(path, payload)
        if not ok:
            break  # server still unreachable — retry on next cycle
        conn.execute("DELETE FROM pending_sync WHERE id = ?", (row_id,))
        conn.commit()
        log.info("Flushed queued %s %s ✓", method, path)

def mark_printed(conn: sqlite3.Connection, job_id: int, status: str, print_attempt: int = 1):
    now = datetime.utcnow().isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO printed_jobs (job_id, printed_at, status) VALUES (?, ?, ?)",
        (job_id, now, status),
    )
    conn.execute(
        "INSERT OR REPLACE INTO printed_attempts (print_key, printed_at, status) VALUES (?, ?, ?)",
        (f"{job_id}:{print_attempt}", now, status),
    )
    conn.commit()

def already_printed(conn: sqlite3.Connection, job_id: int, print_attempt: int = 1) -> bool:
    row = conn.execute(
        "SELECT 1 FROM printed_attempts WHERE print_key = ? AND status IN ('printed','ready','collected')",
        (f"{job_id}:{print_attempt}",)
    ).fetchone()
    if row is not None:
        return True
    if print_attempt == 1:
        legacy = conn.execute(
            "SELECT 1 FROM printed_jobs WHERE job_id = ? AND status IN ('printed','ready','collected')",
            (job_id,)
        ).fetchone()
        return legacy is not None
    return False

def record_ready_job(conn: sqlite3.Connection, job_id: int):
    conn.execute(
        "INSERT OR REPLACE INTO ready_queue (job_id, ready_ts, collected) VALUES (?, ?, 0)",
        (job_id, time.time()),
    )
    conn.commit()

def process_auto_collect(conn: sqlite3.Connection):
    """Automatically advance ready -> collected after pickup window passes."""
    if AUTO_COLLECT_SECS < 0:
        return
    cutoff = time.time() - AUTO_COLLECT_SECS
    rows = conn.execute(
        "SELECT job_id FROM ready_queue WHERE collected = 0 AND ready_ts <= ?",
        (cutoff,),
    ).fetchall()
    for (job_id,) in rows:
        res = api_get(f"/api/jobs/{job_id}")
        if res is None or not res.ok:
            continue
        job_data = res.json() or {}
        cur_status = job_data.get("status")
        if cur_status in ("collected", "cancelled", "failed"):
            conn.execute("UPDATE ready_queue SET collected = 1 WHERE job_id = ?", (job_id,))
            conn.commit()
            continue
        # Safety: never auto-collect an unpaid order so rush unpaid debt stays pinned
        if (job_data.get("payment_status") or "").lower() != "paid":
            continue
        if cur_status in ("ready", "printed"):
            if api_patch(f"/api/jobs/{job_id}/status", {
                "status": "collected",
                "agent_note": "Auto-collected by PrintQ Agent",
            }):
                conn.execute("UPDATE ready_queue SET collected = 1 WHERE job_id = ?", (job_id,))
                conn.commit()
                log.info("Job id=%d → auto-collected ✓", job_id)

# ── API helpers ───────────────────────────────────────────────────────────────

HEADERS = {"X-API-Key": API_KEY}

def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()

def api_get(path: str, **kwargs) -> Optional[requests.Response]:
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    try:
        r = requests.get(f"{SERVER_URL}{path}", headers=HEADERS, **kwargs)
        return r
    except requests.RequestException as e:
        log.warning("GET %s failed: %s", path, e)
        return None

def api_patch(path: str, data: dict) -> bool:
    try:
        r = requests.patch(
            f"{SERVER_URL}{path}", headers=HEADERS,
            json=data, timeout=HTTP_TIMEOUT
        )
        return r.ok
    except requests.RequestException as e:
        log.warning("PATCH %s failed: %s", path, e)
        return False

def api_post_response(path: str, data: dict) -> Optional[requests.Response]:
    try:
        r = requests.post(
            f"{SERVER_URL}{path}", headers=HEADERS,
            json=data, timeout=HTTP_TIMEOUT
        )
        return r
    except requests.RequestException as e:
        log.warning("POST %s failed: %s", path, e)
        return None

def api_post(path: str, data: dict) -> bool:
    r = api_post_response(path, data)
    return bool(r and r.ok)

def api_patch_or_queue(conn: sqlite3.Connection, path: str, data: dict) -> bool:
    if api_patch(path, data):
        return True
    enqueue_sync(conn, "PATCH", path, data)
    return False

def api_post_or_queue(conn: sqlite3.Connection, path: str, data: dict) -> bool:
    if api_post(path, data):
        return True
    enqueue_sync(conn, "POST", path, data)
    return False

# ── Printer discovery & Heartbeat ─────────────────────────────────────────────

AGENT_VERSION = "1.2.0"
_last_heartbeat = 0.0
_cached_printers: list[str] = []
_last_printer_scan = 0.0
_server_predownload_enabled: bool = True


def discover_printers(force: bool = False) -> list[str]:
    """List installed OS printer names."""
    global _cached_printers, _last_printer_scan
    now = time.time()
    if not force and _cached_printers and (now - _last_printer_scan) < 300:
        return _cached_printers

    printers: list[str] = []
    try:
        if IS_WINDOWS:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Printer | Select-Object -ExpandProperty Name"],
                capture_output=True, text=True, timeout=8
            )
            if res.returncode == 0:
                printers = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        else:
            res = subprocess.run(["lpstat", "-a"], capture_output=True, text=True, timeout=8)
            if res.returncode == 0:
                printers = [line.split()[0] for line in res.stdout.splitlines() if line.strip()]
    except Exception as e:
        log.debug("Printer scan failed: %s", e)

    if not printers:
        printers = [p for p in PRINTERS.values() if p]

    _cached_printers = sorted(set(printers))
    _last_printer_scan = now
    return _cached_printers


def maybe_heartbeat(
    force: bool = False,
    pause_reason: Optional[str] = None,
    health_map: Optional[dict] = None,
    conn: Optional[sqlite3.Connection] = None,
):
    global _last_heartbeat, _server_predownload_enabled
    now = time.time()
    if force or (now - _last_heartbeat >= 30):
        payload = {
            "version": AGENT_VERSION,
            "printer_names": discover_printers(),
            "paused": bool(pause_reason),
            "paused_reason": pause_reason,
        }
        if health_map is not None:
            payload["printer_health"] = health_map
        r = api_post_response("/api/jobs/heartbeat", payload)
        if r is not None and r.ok:
            _last_heartbeat = now
            try:
                hb_data = r.json()
                if "enable_agent_predownload" in hb_data:
                    _server_predownload_enabled = bool(hb_data["enable_agent_predownload"])
            except Exception:
                pass
            log.debug("Heartbeat sent (paused=%s)", bool(pause_reason))
        elif force and conn is not None:
            enqueue_sync(conn, "POST", "/api/jobs/heartbeat", payload)

# ── Fetch queued jobs (ETag / 304 + since cursor aware) ──────────────────────

_last_jobs_etag: Optional[str] = None
_last_jobs_since: Optional[str] = None
_cached_queued_jobs: list[dict] = []

def fetch_queued_jobs() -> list[dict]:
    global _last_jobs_etag, _last_jobs_since, _cached_queued_jobs
    extra_headers = dict(HEADERS)
    if _last_jobs_etag:
        extra_headers["If-None-Match"] = _last_jobs_etag
    params = {"status": "queued", "agent_poll": "true"}
    if _last_jobs_since and _cached_queued_jobs:
        params["since"] = _last_jobs_since
    try:
        r = requests.get(
            f"{SERVER_URL}/api/jobs",
            headers=extra_headers,
            params=params,
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        log.warning("GET /api/jobs failed: %s", e)
        return []
    if r.status_code == 304:
        return list(_cached_queued_jobs)
    if not r.ok:
        return []
    _last_jobs_etag = r.headers.get("ETag") or _last_jobs_etag
    data = r.json()
    incoming = data if isinstance(data, list) else data.get("jobs", [])
    if "since" in params:
        by_id = {j["id"]: j for j in _cached_queued_jobs}
        for j in incoming:
            if j.get("status") == "queued":
                by_id[j["id"]] = j
            else:
                by_id.pop(j["id"], None)
        merged = sorted(
            by_id.values(),
            key=lambda x: (-(int(x.get("priority") or 0)), str(x.get("created_at") or "")),
        )
        _cached_queued_jobs = merged
    else:
        _cached_queued_jobs = incoming
    upd_vals = [j.get("updated_at") for j in _cached_queued_jobs if j.get("updated_at")]
    if upd_vals:
        _last_jobs_since = max(upd_vals)
    return list(_cached_queued_jobs)

# ── Download PDF (HTTP Range resume + SHA-256 verification + pre-download) ───

def download_file(job_id: int, file_id: int, expected_sha256: str = "") -> Optional[Path]:
    out_path = CACHE_DIR / f"job_{job_id}_file_{file_id}.pdf"
    if out_path.exists() and out_path.stat().st_size > 0:
        if not expected_sha256 or _sha256_file(out_path) == expected_sha256:
            return out_path  # cached and verified (fast reprint / pre-downloaded)
        log.warning("Cached PDF checksum mismatch for job %s file %s — re-downloading", job_id, file_id)
        out_path.unlink(missing_ok=True)

    part_path = CACHE_DIR / f"job_{job_id}_file_{file_id}.pdf.part"
    for attempt in range(2):
        offset = part_path.stat().st_size if part_path.exists() else 0
        req_headers = {}
        if offset > 0:
            req_headers["Range"] = f"bytes={offset}-"
        try:
            r = requests.get(
                f"{SERVER_URL}/api/jobs/{job_id}/files/{file_id}/pdf",
                headers={**HEADERS, **req_headers},
                stream=True,
                timeout=HTTP_TIMEOUT,
            )
        except requests.RequestException as e:
            log.warning("Download interrupted for job %s file %s at offset=%d: %s", job_id, file_id, offset, e)
            return None

        if r.status_code == 416:
            part_path.unlink(missing_ok=True)
            continue
        if not r.ok:
            log.error("Failed to download PDF for job %s file %s: %s", job_id, file_id, r.status_code)
            return None

        mode = "ab" if (r.status_code == 206 and offset > 0) else "wb"
        try:
            with open(part_path, mode) as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        except requests.RequestException as e:
            log.warning(
                "Download stream interrupted for job %s file %s at offset=%d: %s",
                job_id, file_id, part_path.stat().st_size if part_path.exists() else offset, e,
            )
            return None
        finally:
            r.close()

        target_sha = (expected_sha256 or r.headers.get("X-File-SHA256") or "").strip().lower()
        actual_sha = _sha256_file(part_path)
        if target_sha and actual_sha != target_sha:
            log.error("SHA-256 mismatch for job %s file %s (attempt %d)", job_id, file_id, attempt + 1)
            part_path.unlink(missing_ok=True)
            continue

        os.replace(part_path, out_path)
        log.info("Downloaded job %s file %s -> %s (sha256 ok)", job_id, file_id, out_path)
        return out_path
    return None

def predownload_queued_jobs(jobs: list[dict], max_prefetch: int = 3) -> int:
    """Pre-download upcoming queued job PDFs while current work or idle link is free."""
    if not (ENABLE_PREDOWNLOAD and _server_predownload_enabled):
        return 0
    prefetched = 0
    for j in jobs[:max_prefetch]:
        jid = j.get("id")
        if not jid:
            continue
        for jf in j.get("files") or []:
            fid = jf.get("id")
            if not fid or jf.get("upload_status") != "ready":
                continue
            target = CACHE_DIR / f"job_{jid}_file_{fid}.pdf"
            if target.exists() and target.stat().st_size > 0:
                continue
            try:
                if download_file(jid, fid, expected_sha256=jf.get("file_sha256") or "") is not None:
                    prefetched += 1
            except Exception as exc:
                log.debug("Pre-download skipped for job %s file %s: %s", jid, fid, exc)
    return prefetched


def cleanup_pdf_cache(cache_dir: Path = CACHE_DIR, max_age_hours: int = 24) -> int:
    """Remove cached job PDFs older than `max_age_hours`, retaining recent files for instant reprints."""
    if not cache_dir.exists():
        return 0
    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    for p in cache_dir.glob("job_*_file_*.pdf"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed

# ── Build print settings string ───────────────────────────────────────────────

def build_sumatra_settings(file_opts: dict) -> str:
    """
    Build -print-settings string for SumatraPDF.
    E.g. "duplex,monochrome,paper=A4,portrait"
    Note: N-up imposition (pages_per_sheet) is imposed server-side into the PDF;
    {N}x in SumatraPDF is reserved exclusively for copy count.
    """
    parts = []

    # Duplex
    sides = (file_opts.get("sides") or "single").lower()
    if sides == "double":
        parts.append("duplexshort" if file_opts.get("binding_edge") == "short" else "duplex")
    else:
        parts.append("simplex")

    # Colour
    color_mode = (file_opts.get("color_mode") or "bw").lower()
    if color_mode == "color":
        parts.append("color")
    else:
        parts.append("monochrome")

    # Paper size
    paper_size = (file_opts.get("paper_size") or "A4").upper()
    parts.append(f"paper={paper_size}")

    # Orientation
    orientation = (file_opts.get("orientation") or "auto").lower()
    if orientation == "landscape":
        parts.append("landscape")
    elif orientation == "portrait":
        parts.append("portrait")

    return ",".join(parts)

def build_lp_args(file_opts: dict, printer: str, pdf_path: Path, copies: int) -> list[str]:
    """Build lp command args for Linux/macOS (CUPS)."""
    sides = (file_opts.get("sides") or "single").lower()
    duplex = "two-sided-long-edge" if sides == "double" else "one-sided"
    color  = "printColorMode=color" if (file_opts.get("color_mode") or "bw") == "color" else "printColorMode=monochrome"
    paper  = (file_opts.get("paper_size") or "A4").lower()
    pps    = int(file_opts.get("pages_per_sheet") or 1)
    args = [
        "lp", str(pdf_path),
        "-d", printer,
        "-n", str(copies),
        "-o", f"sides={duplex}",
        "-o", color,
        "-o", f"media={paper}",
    ]
    if pps > 1 and not file_opts.get("nup_applied"):
        args += ["-o", f"number-up={pps}"]
    return args

# ── Page range → SumatraPDF pages arg ────────────────────────────────────────

def page_range_for_sumatra(page_range: Optional[str], total_pages: int) -> Optional[str]:
    """
    Convert PrintQ page-range string "1-5,8" → SumatraPDF pages=1-5,8
    Returns None if all pages.
    """
    if not page_range or page_range.strip().lower() in ("", "all"):
        return None
    return page_range.strip()

IS_WINDOWS = platform.system() == "Windows"

# ── Hardware Printer Health & OS Spooler Tracking ───────────────────────────

try:
    import win32print  # type: ignore
    HAS_WIN32PRINT = True
except ImportError:
    win32print = None
    HAS_WIN32PRINT = False

_VIRTUAL_PRINTER_HINTS = ("microsoft print to pdf", "onenote", "xps document writer", "fax")

# Bitmask -> human-readable fault label (ordered by shop-floor urgency)
_PRINTER_FAULT_FLAGS = [
    (0x00000008, "Paper Jam"),              # PRINTER_STATUS_PAPER_JAM
    (0x00000010, "Out of Paper"),           # PRINTER_STATUS_PAPER_OUT
    (0x00000040, "Paper Problem"),          # PRINTER_STATUS_PAPER_PROBLEM
    (0x00000020, "Manual Feed Needed"),     # PRINTER_STATUS_MANUAL_FEED
    (0x00400000, "Cover / Door Open"),      # PRINTER_STATUS_DOOR_OPEN
    (0x00040000, "Out of Toner / Ink"),     # PRINTER_STATUS_NO_TONER
    (0x00000800, "Output Tray Full"),       # PRINTER_STATUS_OUTPUT_BIN_FULL
    (0x00000080, "Printer Offline"),        # PRINTER_STATUS_OFFLINE
    (0x00001000, "Printer Unavailable"),    # PRINTER_STATUS_NOT_AVAILABLE
    (0x00100000, "User Intervention"),      # PRINTER_STATUS_USER_INTERVENTION
    (0x00000002, "Printer Error"),          # PRINTER_STATUS_ERROR
    (0x00000001, "Printer Paused"),         # PRINTER_STATUS_PAUSED
]

_JOB_FAULT_FLAGS = [
    (0x00000040, "Out of Paper"),           # JOB_STATUS_PAPEROUT
    (0x00000020, "Printer Offline"),        # JOB_STATUS_OFFLINE
    (0x00000400, "User Intervention"),      # JOB_STATUS_USER_INTERVENTION
    (0x00000200, "Driver / Queue Blocked"), # JOB_STATUS_BLOCKED_DEVQ
    (0x00000002, "Spooler Job Error"),      # JOB_STATUS_ERROR
]


def decode_printer_status_flags(status_code: int) -> list[str]:
    return [label for mask, label in _PRINTER_FAULT_FLAGS if status_code & mask]


def decode_job_status_flags(status_code: int) -> list[str]:
    return [label for mask, label in _JOB_FAULT_FLAGS if status_code & mask]


def is_virtual_printer(printer_name: str) -> bool:
    low = (printer_name or "").strip().lower()
    return any(hint in low for hint in _VIRTUAL_PRINTER_HINTS)


def get_printer_health(printer_name: str) -> dict:
    """Inspect real OS printer status. Returns {'ok': bool, 'printer': str, 'faults': list[str]}."""
    if not printer_name or is_virtual_printer(printer_name):
        return {"ok": True, "printer": printer_name, "faults": []}

    if IS_WINDOWS and HAS_WIN32PRINT:
        handle = None
        try:
            handle = win32print.OpenPrinter(printer_name)
            info = win32print.GetPrinter(handle, 2)
            status_code = int(info.get("Status", 0))
            faults = decode_printer_status_flags(status_code)
            for j in win32print.EnumJobs(handle, 0, -1, 1):
                for jf in decode_job_status_flags(int(j.get("Status", 0))):
                    if jf not in faults:
                        faults.append(jf)
            return {"ok": len(faults) == 0, "printer": printer_name, "faults": faults}
        except Exception as e:
            return {"ok": False, "printer": printer_name, "faults": [f"Unreachable ({e})"]}
        finally:
            if handle:
                try:
                    win32print.ClosePrinter(handle)
                except Exception:
                    pass

    if not IS_WINDOWS:
        try:
            res = subprocess.run(["lpstat", "-p", printer_name], capture_output=True, text=True, timeout=5)
            out = (res.stdout + " " + res.stderr).lower()
            faults = []
            if "disabled" in out or "paused" in out:
                faults.append("Printer Paused / Disabled")
            if "offline" in out or "not connected" in out:
                faults.append("Printer Offline")
            if "media-empty" in out or "paper" in out:
                faults.append("Out of Paper")
            if "jam" in out:
                faults.append("Paper Jam")
            return {"ok": len(faults) == 0, "printer": printer_name, "faults": faults}
        except Exception:
            pass

    return {"ok": True, "printer": printer_name, "faults": []}


def check_all_printers_health() -> tuple[bool, Optional[str], dict]:
    """Check all unique configured printers. Returns (all_ok, pause_reason, health_map)."""
    unique_printers = sorted({p for p in PRINTERS.values() if p})
    health_map: dict[str, dict] = {}
    reasons: list[str] = []
    for p in unique_printers:
        h = get_printer_health(p)
        health_map[p] = h
        if not h["ok"]:
            reasons.append(f"{p}: {', '.join(h['faults'])}")
    return (len(reasons) == 0, "; ".join(reasons) if reasons else None, health_map)


def snapshot_spooler_job_ids(printer_name: str) -> set[int]:
    if not (IS_WINDOWS and HAS_WIN32PRINT) or is_virtual_printer(printer_name):
        return set()
    handle = None
    try:
        handle = win32print.OpenPrinter(printer_name)
        return {int(j["JobId"]) for j in win32print.EnumJobs(handle, 0, -1, 1)}
    except Exception:
        return set()
    finally:
        if handle:
            try:
                win32print.ClosePrinter(handle)
            except Exception:
                pass


def wait_for_spooler_drain(
    printer_name: str,
    prior_job_ids: set[int],
    stall_timeout_sec: int = 90,
) -> tuple[bool, str]:
    """
    Wait until newly spooled job(s) leave the Windows Print Spooler cleanly.
    Resets stall timer whenever PagesPrinted advances so huge PDFs never time out.
    """
    if is_virtual_printer(printer_name):
        return True, "virtual-printer"

    if IS_WINDOWS and HAS_WIN32PRINT:
        handle = None
        try:
            handle = win32print.OpenPrinter(printer_name)
            tracked_ids: set[int] = set()
            last_progress_ts = time.time()
            max_pages_seen = 0
            grace_deadline = time.time() + 4.0

            while True:
                p_info = win32print.GetPrinter(handle, 2)
                p_faults = decode_printer_status_flags(int(p_info.get("Status", 0)))
                if p_faults:
                    return False, f"Hardware fault on {printer_name}: {', '.join(p_faults)}"

                jobs = win32print.EnumJobs(handle, 0, -1, 1)
                current_new = {int(j["JobId"]): j for j in jobs if int(j["JobId"]) not in prior_job_ids}
                tracked_ids.update(current_new.keys())

                active = [current_new[jid] for jid in tracked_ids if jid in current_new]
                if not active:
                    if tracked_ids or time.time() >= grace_deadline:
                        return True, "spooler-drained"
                else:
                    for j in active:
                        j_faults = decode_job_status_flags(int(j.get("Status", 0)))
                        if j_faults:
                            return False, f"Spooler job #{j['JobId']} fault: {', '.join(j_faults)}"
                        printed = int(j.get("PagesPrinted") or 0)
                        if printed > max_pages_seen:
                            max_pages_seen = printed
                            last_progress_ts = time.time()

                if time.time() - last_progress_ts > stall_timeout_sec:
                    return False, f"Printer {printer_name} stalled for {stall_timeout_sec}s with no page progress"

                time.sleep(0.75)
        except Exception as e:
            log.warning("Spooler monitor fallback for %s: %s", printer_name, e)
            return True, "monitor-fallback"
        finally:
            if handle:
                try:
                    win32print.ClosePrinter(handle)
                except Exception:
                    pass

    return True, "no-spooler-hook"


# ── Print a single file ───────────────────────────────────────────────────────

def pick_printer(file_opts: dict) -> str:
    color_mode = (file_opts.get("color_mode") or "bw").lower()
    paper_size = (file_opts.get("paper_size") or "A4").upper()
    if paper_size == "A3":
        return PRINTERS.get("a3") or PRINTERS.get("bw", "")
    if color_mode == "color":
        return PRINTERS.get("color") or PRINTERS.get("bw", "")
    return PRINTERS.get("bw", "")

def print_file(pdf_path: Path, file_opts: dict, copies: int) -> bool:
    printer = pick_printer(file_opts)
    if not printer:
        log.error("No printer configured for these settings")
        return False

    health = get_printer_health(printer)
    if not health["ok"]:
        log.error("Refusing print — %s fault: %s", printer, ", ".join(health["faults"]))
        return False

    page_range = page_range_for_sumatra(
        file_opts.get("page_range"), file_opts.get("page_count", 9999)
    )
    settings_str = build_sumatra_settings(file_opts)
    # SumatraPDF takes bare page ranges (e.g. "1-5,8"), NEVER a "page=" prefix.
    # If N-up was already imposed on the server PDF, page_range was already applied.
    if page_range and not file_opts.get("nup_applied"):
        settings_str = f"{settings_str},{page_range}"

    if IS_WINDOWS:
        sumatra = SUMATRA_PATH if Path(SUMATRA_PATH).exists() else shutil.which("SumatraPDF")
        if sumatra:
            effective_settings = settings_str + (f",{copies}x" if copies > 1 else "")
            cmd = [
                sumatra,
                "-print-to", printer,
                "-print-settings", effective_settings,
                "-silent",
                str(pdf_path),
            ]
            log.info("SumatraPDF: %s", " ".join(cmd))
            prior_ids = snapshot_spooler_job_ids(printer)
            try:
                result = subprocess.run(cmd, timeout=120, capture_output=True, text=True)
                if result.returncode != 0:
                    log.warning("SumatraPDF exited %d: %s", result.returncode, result.stderr)
                    return False
                drained, reason = wait_for_spooler_drain(printer, prior_ids)
                if not drained:
                    log.error("Spooler verification failed: %s", reason)
                    return False
                return True
            except subprocess.TimeoutExpired:
                log.error("SumatraPDF timed out for %s", pdf_path)
                return False
            except FileNotFoundError:
                log.warning("SumatraPDF not found at %s", sumatra)

        log.warning("Falling back to Windows ShellExecute print (no settings control)")
        try:
            import win32api
            prior_ids = snapshot_spooler_job_ids(printer)
            win32api.ShellExecute(0, "print", str(pdf_path), None, ".", 0)
            drained, reason = wait_for_spooler_drain(printer, prior_ids)
            if not drained:
                log.error("ShellExecute spooler failed: %s", reason)
                return False
            return True
        except ImportError:
            log.error("pywin32 not installed; cannot print without SumatraPDF")
            return False

    else:
        args = build_lp_args(file_opts, printer, pdf_path, copies)
        log.info("CUPS: %s", " ".join(args))
        try:
            result = subprocess.run(args, timeout=120, capture_output=True, text=True)
            if result.returncode == 0:
                return True
            log.error("lp exited %d: %s", result.returncode, result.stderr)
            return False
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            log.error("lp error: %s", e)
            return False

# ── Job ticket (cover slip) ───────────────────────────────────────────────────

def print_job_ticket(job: dict):
    """
    Generate and print a plain-text job ticket for manual steps
    (binding, paper type, notes).  Printed to the B&W printer.
    Uses reportlab if available, otherwise prints a plain .txt file.
    """
    token       = job.get("token_number", "???")
    customer    = job.get("customer_name", "")
    phone       = job.get("customer_phone", "")
    files       = job.get("files", [])
    created_at  = job.get("created_at", "")

    # Collect manual steps from each file
    manual_lines = []
    for f in files:
        opts = f.get("options", {}) or {}
        fname = f.get("original_filename", "file")
        binding  = opts.get("binding_type", "") or ""
        paper    = opts.get("paper_type", "") or ""
        notes    = opts.get("notes", "") or ""
        pages    = f.get("page_count", "?")
        copies   = opts.get("copies", 1)
        color    = opts.get("color_mode", "bw")
        sides    = opts.get("sides", "single")
        size     = opts.get("paper_size", "A4")
        pps      = opts.get("pages_per_sheet", 1)

        line = (
            f"  File: {fname}\n"
            f"    Pages: {pages}  Copies: {copies}  "
            f"Mode: {color.upper()}  Sides: {sides}  Size: {size}  PPS: {pps}\n"
        )
        if paper:
            line += f"    ⚠ Paper type: {paper}\n"
        if binding:
            line += f"    ⚠ Binding: {binding}\n"
        if notes:
            line += f"    ✎ Notes: {notes}\n"
        manual_lines.append(line)

    ticket_text = (
        "=" * 48 + "\n"
        f"  PRINTQ JOB TICKET   Token: {token}\n"
        "=" * 48 + "\n"
        f"  Customer : {customer}\n"
        f"  Phone    : {phone}\n"
        f"  Time     : {created_at[:19]}\n"
        "-" * 48 + "\n"
        + "\n".join(manual_lines)
        + "-" * 48 + "\n"
        "  Please complete binding / paper steps above.\n"
        "=" * 48 + "\n"
    )

    # Write to temp .txt file and print
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(ticket_text)
        tmp_path = tmp.name

    log.info("Job ticket:\n%s", ticket_text)

    bw_printer = PRINTERS.get("bw", "")
    if IS_WINDOWS:
        sumatra = SUMATRA_PATH if Path(SUMATRA_PATH).exists() else shutil.which("SumatraPDF")
        if sumatra and bw_printer:
            subprocess.run(
                [sumatra, "-print-to", bw_printer, "-silent", tmp_path],
                timeout=60, capture_output=True
            )
    else:
        if bw_printer:
            subprocess.run(["lp", "-d", bw_printer, tmp_path], timeout=60, capture_output=True)

    try:
        os.unlink(tmp_path)
    except OSError:
        pass

# ── Blank separator page (zero-ink order divider) ─────────────────────────────

def build_blank_a4_pdf() -> bytes:
    """Build a spec-compliant 1-page blank A4 PDF with exact byte xref offsets."""
    objs = [
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n",
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n",
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_offset = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n".encode())
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode())
    buf.extend(
        f"trailer<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(buf)


_BLANK_A4_PDF = build_blank_a4_pdf()


def ensure_blank_separator_pdf() -> Path:
    sep_path = CACHE_DIR / "blank_separator.pdf"
    if not sep_path.exists() or sep_path.read_bytes() != _BLANK_A4_PDF:
        sep_path.write_bytes(_BLANK_A4_PDF)
    return sep_path


def print_separator_page(printer: str) -> bool:
    """Drop 1 completely blank A4 sheet on `printer` to separate stacked orders (zero ink)."""
    if not printer:
        return False
    sep_pdf = ensure_blank_separator_pdf()
    log.info("Printing blank separator page on printer: %s", printer)
    if IS_WINDOWS:
        sumatra = SUMATRA_PATH if Path(SUMATRA_PATH).exists() else shutil.which("SumatraPDF")
        if sumatra:
            res = subprocess.run(
                [sumatra, "-print-to", printer, "-print-settings", "simplex,monochrome,paper=A4", "-silent", str(sep_pdf)],
                timeout=60, capture_output=True, text=True
            )
            return res.returncode == 0
        return False
    res = subprocess.run(
        ["lp", str(sep_pdf), "-d", printer, "-o", "sides=one-sided", "-o", "media=a4"],
        timeout=60, capture_output=True, text=True
    )
    return res.returncode == 0


# ── Direct WhatsApp notification from shop owner's PC ─────────────────────────

def build_whatsapp_url(job: dict, use_desktop_scheme: bool = True) -> Optional[str]:
    """Build WhatsApp pre-filled send link using customer phone & ready notice."""
    raw_digits = "".join(ch for ch in str(job.get("customer_phone") or "") if ch.isdigit())
    if len(raw_digits) < 10:
        return None
    phone = f"91{raw_digits[-10:]}"
    name = job.get("customer_name") or "Customer"
    token = job.get("token_number") or job.get("token") or f"J{job.get('id', '')}"
    amt = float(job.get("total_price") or 0)
    msg = f"Hi {name}, your print order (Token: {token}) is READY for pickup! Total: Rs.{amt:.2f}"
    q_phone = urllib.parse.quote(phone)
    q_msg = urllib.parse.quote(msg)
    if use_desktop_scheme and IS_WINDOWS:
        return f"whatsapp://send?phone={q_phone}&text={q_msg}"
    return f"https://wa.me/{q_phone}?text={q_msg}"


def notify_owner_whatsapp(job: dict):
    """Open shop owner's WhatsApp app/tab with customer's pickup message ready to send."""
    if not AUTO_WHATSAPP:
        return
    wa_url = build_whatsapp_url(job, use_desktop_scheme=True)
    if not wa_url:
        return
    try:
        if IS_WINDOWS and wa_url.startswith("whatsapp://"):
            os.startfile(wa_url)
        else:
            webbrowser.open(wa_url)
        log.info("Opened shop owner WhatsApp for token %s", job.get("token_number") or job.get("id"))
    except Exception as e:
        log.debug("WhatsApp desktop launch skipped (%s); trying wa.me link", e)
        try:
            webbrowser.open(build_whatsapp_url(job, use_desktop_scheme=False))
        except Exception:
            pass


# ── Process a single job ──────────────────────────────────────────────────────

def process_job(job: dict, conn: sqlite3.Connection):
    job_id  = job["id"]
    token   = job.get("token_number", f"J{job_id}")
    files   = job.get("files", [])

    log.info("── Processing job %s (id=%d, files=%d) ──", token, job_id, len(files))

    # Mark as printing (queued in outbox if Wi-Fi drops briefly)
    api_patch_or_queue(conn, f"/api/jobs/{job_id}/status", {"status": "printing"})

    printed_count = 0
    failed_count  = 0
    used_printers: set[str] = set()

    for jf in files:
        file_id   = jf["id"]
        file_opts = jf.get("options", {}) or {}
        copies    = int(file_opts.get("copies", 1))
        page_count = jf.get("page_count", 0)
        file_opts["page_count"] = page_count  # pass through for range calc

        try:
            pdf_path = download_file(job_id, file_id, expected_sha256=jf.get("file_sha256") or "")
        except TypeError:
            pdf_path = download_file(job_id, file_id)
        except Exception as exc:
            log.error("Download error for file %s: %s", file_id, exc)
            pdf_path = None
        if pdf_path is None:
            log.error("Skipping file %s — download failed", file_id)
            failed_count += 1
            continue

        try:
            ok = print_file(pdf_path, file_opts, copies)
        except Exception as exc:
            log.error("Print exception for file %s of job %s: %s", file_id, token, exc)
            ok = False
        if ok:
            printed_count += 1
            p_name = pick_printer(file_opts)
            if p_name:
                used_printers.add(p_name)
            log.info("Printed file %s of job %s ✓", file_id, token)
        else:
            failed_count += 1
            log.error("Print FAILED for file %s of job %s", file_id, token)

    # Print job ticket if any manual steps needed (covers B&W printer);
    # otherwise drop a reusable blank separator sheet on each printer used.
    needs_ticket = any(
        (jf.get("options") or {}).get("binding_type") or
        (jf.get("options") or {}).get("paper_type") or
        (jf.get("options") or {}).get("notes")
        for jf in files
    )
    if needs_ticket:
        print_job_ticket(job)
        bw_p = PRINTERS.get("bw", "")
        if SEPARATOR_PAGE:
            for p_name in used_printers:
                if p_name != bw_p:
                    print_separator_page(p_name)
    elif SEPARATOR_PAGE and printed_count > 0:
        for p_name in used_printers:
            print_separator_page(p_name)

    # Report final status: automatically advance printing → ready
    attempt = int(job.get("print_attempt") or 1)
    if failed_count == 0:
        new_status = "ready"
        mark_printed(conn, job_id, "ready", attempt)
        log.info("Job %s → ready ✓", token)
    elif printed_count == 0:
        new_status = "failed"
        mark_printed(conn, job_id, "failed", attempt)
        log.error("Job %s → ALL files failed", token)
    else:
        new_status = "ready"  # partial print — mark ready; ticket covers manual/retry
        mark_printed(conn, job_id, "ready", attempt)
        log.warning("Job %s → partial ready (%d ok, %d failed)", token, printed_count, failed_count)

    sync_payload = {
        "status": new_status,
        "agent_note": f"Agent: {printed_count}/{len(files)} files printed"
    }
    ok = api_patch(f"/api/jobs/{job_id}/status", sync_payload)
    if not ok:
        enqueue_sync(conn, "PATCH", f"/api/jobs/{job_id}/status", sync_payload)
        log.warning("Could not report status for job %s — queued in pending_sync", token)
    if new_status == "ready":
        record_ready_job(conn, job_id)
        notify_owner_whatsapp(job)
    # Cached PDFs are retained in CACHE_DIR until cleanup_pdf_cache(max_age_hours=24) so reprints skip download.

# ── Main poll loop ────────────────────────────────────────────────────────────

def check_interrupted_printing_jobs():
    """
    On agent startup after a crash/power-cut, warn in logs for any jobs stuck
    in 'printing' >10 minutes instead of blindly auto-reprinting half-done stacks.
    Shop staff get a 1-click Reprint / Mark Ready alert banner in /dashboard.
    """
    r = api_get("/api/jobs", params={"status": "printing"})
    if not r or not r.ok:
        return
    try:
        jobs = r.json() if isinstance(r.json(), list) else r.json().get("jobs", [])
    except Exception:
        return
    now = datetime.utcnow()
    for j in jobs:
        upd = j.get("updated_at")
        try:
            dt = datetime.fromisoformat(upd) if upd else None
        except Exception:
            dt = None
        if dt and (now - dt).total_seconds() > 600:
            log.warning(
                "Interrupted job %s (id=%s) still in 'printing' (>10m) — review in Dashboard to Reprint or Mark Ready.",
                j.get("token_number", j.get("id")),
                j.get("id"),
            )


def _set_windows_keep_awake(active: bool):
    if not IS_WINDOWS:
        return
    try:
        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED = 0x80000001; reset = 0x80000000
        flags = 0x80000001 if active else 0x80000000
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception as e:
        log.debug("SetThreadExecutionState failed: %s", e)


# ── Localhost Quick Print (works 100% offline on shop PC) ───────────────────

QUICK_PRINT_MAX_BODY_BYTES = 50 * 1024 * 1024
QUICK_PRINT_MAX_COPIES = 500

_QUICK_PRINT_HTML = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="qp-token" content="__QP_TOKEN__">
<title>PrintQ Quick Print (Offline)</title>
<style>body{font-family:system-ui,sans-serif;max-width:460px;margin:2rem auto;padding:0 1rem;background:#f8fafc;color:#0f172a}
.card{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:1.25rem;box-shadow:0 1px 3px rgba(0,0,0,.06)}
label{display:block;font-weight:600;margin:.75rem 0 .25rem}select,input,button{width:100%;padding:.65rem;border-radius:8px;border:1px solid #cbd5e1;font-size:1rem}
button{background:#4f46e5;color:#fff;border:none;font-weight:700;margin-top:1rem;cursor:pointer}.msg{margin-top:.75rem;font-weight:600}</style>
<div class="card"><h2>🖨️ Quick Print (No Internet Needed)</h2>
<form id="qp"><label>File (PDF / Photo)</label><input type="file" name="file" accept=".pdf,image/*" required>
<label>Colour</label><select name="color_mode"><option value="bw">Black &amp; White</option><option value="color">Colour</option></select>
<label>Sides</label><select name="sides"><option value="single">Single-sided</option><option value="double">Double-sided</option></select>
<label>Copies</label><input type="number" name="copies" value="1" min="1" max="500">
<button type="submit">Print Now</button></form><div class="msg" id="msg"></div></div>
<script>const _QP_TOK=document.querySelector('meta[name="qp-token"]').content;
document.getElementById('qp').onsubmit=async e=>{e.preventDefault();const m=document.getElementById('msg');m.textContent='Printing...';
try{const r=await fetch('/print',{method:'POST',headers:{'X-QP-Token':_QP_TOK},body:new FormData(e.target)});const d=await r.json();m.textContent=r.ok?'✅ Sent to printer: '+(d.printer||'default'):'❌ '+(d.error||'Failed')}
catch(err){m.textContent='❌ '+err.message}};</script>"""


def handle_quick_print_bytes(filename: str, raw_bytes: bytes, color_mode: str = "bw", sides: str = "single", copies: int = 1) -> tuple[bool, str]:
    """Convert raw PDF/image bytes locally if needed and print directly on local printer without internet."""
    suffix = Path(filename or "doc.pdf").suffix.lower() or ".pdf"
    local_dir = CACHE_DIR / "quick_print"
    local_dir.mkdir(parents=True, exist_ok=True)
    tmp_src = local_dir / f"qp_{int(time.time() * 1000)}{suffix}"
    tmp_src.write_bytes(raw_bytes)
    pdf_path = tmp_src
    if suffix != ".pdf":
        from PIL import Image, ImageOps
        pdf_path = local_dir / f"qp_{int(time.time() * 1000)}.pdf"
        im = ImageOps.exif_transpose(Image.open(tmp_src))
        if im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            if im.mode == "P":
                im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1] if "A" in im.mode else None)
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        im.save(pdf_path, "PDF", resolution=200.0)
    opts = {"color_mode": color_mode, "sides": sides, "paper_size": "A4", "copies": max(1, int(copies or 1))}
    ok = print_file(pdf_path, opts, opts["copies"])
    return ok, pick_printer(opts) or ""


def _parse_multipart(content_type: str, body: bytes) -> dict[str, bytes]:
    from email.parser import BytesParser
    from email.policy import default as email_default

    raw_msg = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    )
    msg = BytesParser(policy=email_default).parsebytes(raw_msg)
    fields: dict[str, bytes] = {}
    if msg.is_multipart():
        for part in msg.iter_parts():
            cd = part.get("Content-Disposition", "")
            name = part.get_param("name", header="Content-Disposition")
            if name:
                payload = part.get_payload(decode=True)
                if payload is not None:
                    fields[str(name)] = payload
    return fields


def start_quick_print_server(port: int = QUICK_PRINT_PORT):
    """Run lightweight offline Quick Print UI on http://127.0.0.1:<port>."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    run_token = secrets.token_urlsafe(24)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, payload: dict) -> None:
            resp = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def _valid_host(self) -> Optional[str]:
            actual_port = self.server.server_address[1]
            host = (self.headers.get("Host") or "").strip().lower()
            if host in {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}:
                return host
            return None

        def do_GET(self):
            if not self._valid_host():
                self._send_json(403, {"ok": False, "error": "Forbidden host"})
                return
            body = _QUICK_PRINT_HTML.replace("__QP_TOKEN__", run_token).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            host = self._valid_host()
            if not host:
                self._send_json(403, {"ok": False, "error": "Forbidden host"})
                return
            if self.path != "/print":
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            origin = self.headers.get("Origin")
            if origin is not None and origin.strip().lower() != f"http://{host}":
                self._send_json(403, {"ok": False, "error": "Cross-origin POST rejected"})
                return
            if origin is None:
                ref = (self.headers.get("Referer") or "").strip().lower()
                if ref and not (ref == f"http://{host}" or ref.startswith(f"http://{host}/")):
                    self._send_json(403, {"ok": False, "error": "Cross-origin referer rejected"})
                    return
            tok = (self.headers.get("X-QP-Token") or "").strip()
            if not tok or not tok.isascii() or not hmac.compare_digest(tok.encode("ascii"), run_token.encode("ascii")):
                self._send_json(403, {"ok": False, "error": "Invalid or missing Quick Print token"})
                return
            try:
                ctype = self.headers.get("Content-Type", "")
                if "multipart/form-data" not in ctype.lower():
                    raise ValueError("Expected multipart/form-data")
                try:
                    clen = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    clen = -1
                if clen < 0:
                    raise ValueError("Invalid Content-Length")
                if clen > QUICK_PRINT_MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "Payload exceeds 50 MB limit"})
                    return
                body = self.rfile.read(clen)
                if len(body) > QUICK_PRINT_MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "Payload exceeds 50 MB limit"})
                    return
                fields = _parse_multipart(ctype, body)
                raw = fields.get("file", b"")
                if not raw:
                    raise ValueError("Empty file")
                cm = fields.get("color_mode", b"bw").decode("utf-8", errors="ignore")
                sd = fields.get("sides", b"single").decode("utf-8", errors="ignore")
                cp = int((fields.get("copies", b"1").decode("utf-8", errors="ignore") or "1"))
                if cp < 1 or cp > QUICK_PRINT_MAX_COPIES:
                    raise ValueError(f"copies must be between 1 and {QUICK_PRINT_MAX_COPIES}")
                ok, pr = handle_quick_print_bytes("quickprint.pdf" if raw.startswith(b"%PDF") else "quickprint.png", raw, cm, sd, cp)
                self._send_json(200 if ok else 500, {"ok": ok, "printer": pr, "error": None if ok else "Printer failed"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        srv.qp_token = run_token
        t = threading.Thread(target=srv.serve_forever, daemon=True, name="quick-print")
        t.start()
        log.info("Quick Print offline UI ready at http://127.0.0.1:%d", port)
        return srv
    except OSError as exc:
        log.warning("Could not bind Quick Print UI on 127.0.0.1:%d: %s", port, exc)
        return None


def pair_with_code(server_url: str, pairing_code: str) -> str:
    """Exchange a one-time pairing code for the shop's API key."""
    r = requests.post(
        f"{server_url.rstrip('/')}/api/jobs/pair",
        json={"pairing_code": pairing_code.strip()},
        timeout=HTTP_TIMEOUT,
    )
    if not r.ok:
        raise RuntimeError(f"Pairing failed ({r.status_code}): {r.text}")
    data = r.json()
    return data["api_key"]


def run():
    log.info("PrintQ Agent starting — server=%s (spooler_monitor=%s)", SERVER_URL, HAS_WIN32PRINT)
    if API_KEY == "PASTE_YOUR_API_KEY_HERE":
        log.critical("API key not configured in config.ini. Exiting.")
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    init_db(conn)
    _set_windows_keep_awake(True)
    start_quick_print_server(QUICK_PRINT_PORT)
    flush_pending_sync(conn)
    check_interrupted_printing_jobs()

    backoff = POLL_INTERVAL
    consecutive_errors = 0
    was_paused = False
    last_cache_gc = 0.0

    try:
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_cache_gc >= 1800:
                    cleanup_pdf_cache()
                    last_cache_gc = now_ts
                flush_pending_sync(conn)
                printers_ok, pause_reason, health_map = check_all_printers_health()
                if not printers_ok:
                    if not was_paused:
                        log.warning("AUTO-PAUSED queue due to hardware fault: %s", pause_reason)
                    maybe_heartbeat(force=not was_paused, pause_reason=pause_reason, health_map=health_map, conn=conn)
                    was_paused = True
                    process_auto_collect(conn)
                    time.sleep(POLL_INTERVAL)
                    continue

                if was_paused:
                    log.info("Printer fault cleared — AUTO-RESUMING print queue ✓")
                    maybe_heartbeat(force=True, pause_reason=None, health_map=health_map, conn=conn)
                    was_paused = False
                else:
                    maybe_heartbeat(health_map=health_map, conn=conn)

                process_auto_collect(conn)
                jobs = fetch_queued_jobs()
                consecutive_errors = 0

                pending_jobs = [
                    j for j in jobs
                    if not already_printed(conn, j["id"], int(j.get("print_attempt") or 1))
                ]
                if len(pending_jobs) > 1:
                    predownload_queued_jobs(pending_jobs[1:])

                if pending_jobs:
                    backoff = POLL_INTERVAL
                    next_job = pending_jobs[0]
                    job_id = next_job["id"]
                    attempt = int(next_job.get("print_attempt") or 1)
                    try:
                        process_job(next_job, conn)
                    except Exception as e:
                        log.exception("Unexpected error processing job %d: %s", job_id, e)
                        err_payload = {
                            "status": "failed",
                            "agent_note": f"Agent exception: {e}"
                        }
                        mark_printed(conn, job_id, "failed", attempt)
                        if not api_patch(f"/api/jobs/{job_id}/status", err_payload):
                            enqueue_sync(conn, "PATCH", f"/api/jobs/{job_id}/status", err_payload)
                    continue
                else:
                    backoff = min(backoff + 5, IDLE_MAX_POLL)

            except Exception as e:
                consecutive_errors += 1
                backoff = min(max(POLL_INTERVAL, backoff * 2), MAX_BACKOFF)
                log.warning("Poll error #%d: %s — sleeping %ds", consecutive_errors, e, backoff)

            time.sleep(backoff)
    finally:
        _set_windows_keep_awake(False)

# ── Windows auto-start ────────────────────────────────────────────────────────

def install_autostart():
    """Register PrintQAgent in Windows Task Scheduler (with HKCU Run fallback)."""
    if not IS_WINDOWS:
        print("Auto-start only implemented for Windows.")
        return
    exe_path = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        cmd = f'"{exe_path}"'
    else:
        script_path = Path(__file__).resolve()
        # Use pythonw.exe if available so closing black cmd windows won't kill agent
        pyw = exe_path.with_name("pythonw.exe")
        runner = pyw if pyw.exists() else exe_path
        cmd = f'"{runner}" "{script_path}"'

    try:
        res = subprocess.run(
            ["schtasks", "/Create", "/F", "/TN", "PrintQAgent", "/SC", "ONLOGON", "/TR", cmd],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            print(f"Task Scheduler auto-start registered: PrintQAgent -> {cmd}")
            return
    except Exception:
        pass

    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0, winreg.KEY_SET_VALUE
        )
        winreg.SetValueEx(key, "PrintQAgent", 0, winreg.REG_SZ, cmd)
        winreg.CloseKey(key)
        print(f"Registry auto-start registered: {cmd}")
    except Exception as e:
        print(f"Could not register auto-start: {e}")

def uninstall_autostart():
    if not IS_WINDOWS:
        return
    try:
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", "PrintQAgent"], capture_output=True, timeout=10)
    except Exception:
        pass
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0, winreg.KEY_SET_VALUE
        )
        winreg.DeleteValue(key, "PrintQAgent")
        winreg.CloseKey(key)
        print("Auto-start removed.")
    except Exception as e:
        print(f"Could not remove auto-start: {e}")

# ── Interactive Shop PC Setup Wizard ──────────────────────────────────────────

def run_setup_wizard():
    print("\n====================================================")
    print("  PrintQ Shop Agent - 2-Minute Printer Setup Wizard")
    print("====================================================\n")

    default_url = SERVER_URL if SERVER_URL else "https://printq.in"
    url = input(f"Cloud Server URL [{default_url}]: ").strip() or default_url
    pair_in = input("Shop Pairing Code (recommended, e.g. PQ-1-A1B2C3 — or press Enter for API Key): ").strip()
    if pair_in:
        key = pair_with_code(url, pair_in)
        print("Paired successfully ✓")
    else:
        key = input(f"Shop API Key [{API_KEY}]: ").strip() or API_KEY

    printers = discover_printers(force=True)
    if printers:
        print("\nDetected Printers on this PC:")
        for i, p in enumerate(printers, 1):
            print(f"  [{i}] {p}")
    else:
        print("\nNo printers auto-detected. You can type exact printer names.")

    def _pick(label: str, default_val: str) -> str:
        raw = input(f"{label} (number or name) [{default_val}]: ").strip()
        if not raw:
            return default_val
        if raw.isdigit() and 1 <= int(raw) <= len(printers):
            return printers[int(raw) - 1]
        return raw

    bw_p    = _pick("\nB&W Printer", PRINTERS.get("bw", printers[0] if printers else "Microsoft Print to PDF"))
    color_p = _pick("Colour Printer", PRINTERS.get("color", bw_p))
    a3_p    = _pick("A3 Printer (Enter = same as B&W)", PRINTERS.get("a3", bw_p))
    sep_ans = input("\nDrop reusable blank separator sheet after each order? [Y/n]: ").strip().lower()
    sep_val = "false" if sep_ans in ("n", "no") else "true"
    wa_ans = input("Auto-open WhatsApp Desktop when an order is ready? (may switch window focus) [y/N]: ").strip().lower()
    wa_val = "true" if wa_ans in ("y", "yes") else "false"
    col_raw = input("Auto-mark Ready orders as Collected after (seconds, -1 to keep manual) [120]: ").strip()
    col_val = col_raw if col_raw.lstrip("-").isdigit() else "120"

    cfg = configparser.ConfigParser()
    cfg["server"] = {"url": url.rstrip("/"), "api_key": key}
    cfg["printers"] = {"bw": bw_p, "color": color_p, "a3": a3_p}
    cfg["agent"] = {
        "poll_interval": "5",
        "idle_max_poll": "30",
        "max_backoff": "60",
        "predownload": "true",
        "quick_print_port": "8766",
        "separator_page": sep_val,
        "auto_whatsapp": wa_val,
        "auto_collect_seconds": col_val,
        "sumatra_path": SUMATRA_PATH,
        "cache_dir": "./cache",
        "db_path": "./agent_state.db",
        "log_file": "./agent.log",
    }
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        cfg.write(f)
    print(f"\nSaved config to {CONFIG_FILE}")

    if IS_WINDOWS:
        auto_ans = input("Start PrintQ Agent automatically when Windows boots? [Y/n]: ").strip().lower()
        if auto_ans not in ("n", "no"):
            install_autostart()
    print("\nSetup complete! Run the agent now (no arguments needed).")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--setup" in sys.argv:
        run_setup_wizard()
        sys.exit(0)
    if "--list-printers" in sys.argv:
        for p in discover_printers(force=True):
            print(p)
        sys.exit(0)
    if "--install-autostart" in sys.argv:
        install_autostart()
        sys.exit(0)
    if "--uninstall-autostart" in sys.argv:
        uninstall_autostart()
        sys.exit(0)
    run()
