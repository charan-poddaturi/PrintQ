"""
Varna Shop Agent
=================
Polls the Varna cloud server for queued print jobs, downloads PDFs,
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
- Multi-printer: finds every printer on the PC, routes each file to a capable printer, one printer's
  fault never stops the others (see "Multi-printer" sections below)
"""

import configparser
import ctypes
import hmac
import json
import logging
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import requests

# ── Load config ──────────────────────────────────────────────────────────────

BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
# VARNA_CONFIG points the app at another settings file. PRINTQ_CONFIG is the name from before the rename and still works.
_CONFIG_ENV = os.environ.get("VARNA_CONFIG") or os.environ.get("PRINTQ_CONFIG")
CONFIG_FILE = Path(_CONFIG_ENV) if _CONFIG_ENV else (BASE_DIR / "config.ini")

def _native_message(title: str, text: str) -> None:
    """A Windows pop-up box. It waits until closed, so show_message() runs it on its own thread."""
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40 | 0x10000 | 0x40000)   # info icon, in front
    except Exception:
        pass


def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        cfg.read(CONFIG_FILE)
        return cfg
    if "--setup" in sys.argv or "--list-printers" in sys.argv or "--test-print" in sys.argv:
        cfg["server"] = {"url": "http://localhost:8000", "api_key": "PASTE_YOUR_API_KEY_HERE"}
        cfg["printers"] = {"bw": "Microsoft Print to PDF", "color": "Microsoft Print to PDF", "a3": "Microsoft Print to PDF"}
        cfg["agent"] = {"poll_interval": "3", "max_backoff": "60", "separator_page": "true"}
        return cfg
    logging.critical("config.ini not found next to agent. Run with --setup first. Exiting.")
    if getattr(sys, "frozen", False) and platform.system() == "Windows":      # no black window: say it in a box
        _native_message("Varna has no shop settings",
                        "This copy of Varna does not know which shop it belongs to.\n\n"
                        "Open your Varna page, tap Download for the shop PC, and use that app instead.")
    sys.exit(1)

CFG = load_config()


def _beside_config(p: str) -> Path:
    """A relative path in config.ini means 'next to config.ini'. Windows start-up tasks begin in
    C:\\Windows\\System32, so a plain ./cache or ./agent.log would be written there."""
    path = Path(p)
    return path if path.is_absolute() else CONFIG_FILE.parent / path


SERVER_URL      = CFG["server"]["url"].rstrip("/")
API_KEY         = CFG["server"].get("api_key", "").strip()   # empty in a fresh download: ensure_paired() fills it in
if "--server" in sys.argv:
    _si = sys.argv.index("--server")
    if _si + 1 < len(sys.argv):
        SERVER_URL = sys.argv[_si + 1].rstrip("/")
if "--key" in sys.argv:
    _ki = sys.argv.index("--key")
    if _ki + 1 < len(sys.argv):
        API_KEY = sys.argv[_ki + 1].strip()
PRINTERS            = dict(CFG["printers"]) if CFG.has_section("printers") else {}   # legacy fixed slots: bw, color, a3
POLL_INTERVAL       = max(5, int(CFG["agent"].get("poll_interval", 5)))
IDLE_MAX_POLL       = max(POLL_INTERVAL, int(CFG["agent"].get("idle_max_poll", 30)))
MAX_BACKOFF         = int(CFG["agent"].get("max_backoff", 60))
HTTP_TIMEOUT        = (5, 20)
ENABLE_PREDOWNLOAD  = CFG["agent"].get("predownload", "true").strip().lower() in ("1", "true", "yes", "on")
QUICK_PRINT_PORT    = int(CFG["agent"].get("quick_print_port", 8766))
SEPARATOR_PAGE      = CFG["agent"].get("separator_page", "true").strip().lower() in ("1", "true", "yes", "on")
AUTO_WHATSAPP       = CFG["agent"].get("auto_whatsapp", "false").strip().lower() in ("1", "true", "yes", "on")
AUTO_COLLECT_SECS   = int(CFG["agent"].get("auto_collect_seconds", 1800))
# Customers usually pay after they get the print, so unpaid orders are collected too (they stay under "Unpaid").
AUTO_COLLECT_UNPAID = CFG["agent"].get("auto_collect_unpaid", "true").strip().lower() in ("1", "true", "yes", "on")
SUMATRA_PATH        = CFG["agent"].get("sumatra_path", "SumatraPDF.exe")
CACHE_DIR           = _beside_config(CFG["agent"].get("cache_dir", "./cache"))
# Readable copy of every order file ("Charan_2026-12-11_16-32_H-006.pdf") in cache/orders, deleted after 24 h
NAMED_COPIES        = CFG["agent"].get("named_copies", "true").strip().lower() in ("1", "true", "yes", "on")
DB_PATH             = _beside_config(CFG["agent"].get("db_path", "./agent_state.db"))
LOG_FILE            = str(_beside_config(CFG["agent"].get("log_file", "./agent.log")))
# Several printers print at the same time (one worker per printer). false = one file at a time.
PARALLEL_PRINTERS   = CFG["agent"].get("parallel_printers", "true").strip().lower() in ("1", "true", "yes", "on")
MAX_PENDING_PER_PRINTER = max(1, int(CFG["agent"].get("max_pending_per_printer", 2)))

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
log = logging.getLogger("varna-agent")

# ── Local state DB ────────────────────────────────────────────────────────────

# One SQLite connection is shared by the main loop and the per-printer worker threads. Every helper
# below that touches it takes this lock, so two threads never interleave a write and its commit.
_DB_LOCK = threading.RLock()


def _db_locked(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _DB_LOCK:
            return fn(*args, **kwargs)
    return wrapper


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
        CREATE TABLE IF NOT EXISTS printed_files (
            job_id      INTEGER NOT NULL,
            file_id     INTEGER NOT NULL,
            attempt     INTEGER NOT NULL,
            printer     TEXT,
            status      TEXT NOT NULL,
            ts          TEXT NOT NULL,
            PRIMARY KEY (job_id, file_id, attempt)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_kv (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL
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

@_db_locked
def enqueue_sync(conn: sqlite3.Connection, method: str, path: str, payload: dict):
    conn.execute(
        "INSERT INTO pending_sync (method, path, payload, created_at) VALUES (?, ?, ?, ?)",
        (method.upper(), path, json.dumps(payload), datetime.utcnow().isoformat()),
    )
    conn.commit()

def flush_pending_sync(conn: sqlite3.Connection):
    """Retry any status/sync calls queued during temporary Wi-Fi outages.
    The network calls run WITHOUT the DB lock so printer workers are never held up by a slow server."""
    with _DB_LOCK:
        rows = conn.execute(
            "SELECT id, method, path, payload FROM pending_sync ORDER BY id ASC"
        ).fetchall()
    for row_id, method, path, payload_raw in rows:
        try:
            payload = json.loads(payload_raw)
        except Exception:
            with _DB_LOCK:
                conn.execute("DELETE FROM pending_sync WHERE id = ?", (row_id,))
                conn.commit()
            continue
        ok = api_patch(path, payload) if method == "PATCH" else api_post(path, payload)
        if not ok:
            break  # server still unreachable — retry on next cycle
        with _DB_LOCK:
            conn.execute("DELETE FROM pending_sync WHERE id = ?", (row_id,))
            conn.commit()
        log.info("Flushed queued %s %s ✓", method, path)

@_db_locked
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

@_db_locked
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

@_db_locked
def record_ready_job(conn: sqlite3.Connection, job_id: int):
    conn.execute(
        "INSERT OR REPLACE INTO ready_queue (job_id, ready_ts, collected) VALUES (?, ?, 0)",
        (job_id, time.time()),
    )
    conn.commit()

# ── Per-file print records (never print a file twice, never lose track of one) ──

@_db_locked
def file_state(conn: sqlite3.Connection, job_id: int, file_id: int, attempt: int = 1) -> Optional[str]:
    """'printing' | 'printed' | 'failed' | None (never started) for one file of one print attempt."""
    row = conn.execute(
        "SELECT status FROM printed_files WHERE job_id = ? AND file_id = ? AND attempt = ?",
        (job_id, file_id, attempt),
    ).fetchone()
    return row[0] if row else None


@_db_locked
def file_printer(conn: sqlite3.Connection, job_id: int, file_id: int, attempt: int = 1) -> Optional[str]:
    row = conn.execute(
        "SELECT printer FROM printed_files WHERE job_id = ? AND file_id = ? AND attempt = ?",
        (job_id, file_id, attempt),
    ).fetchone()
    return row[0] if row else None


@_db_locked
def mark_file(conn: sqlite3.Connection, job_id: int, file_id: int, attempt: int, printer: Optional[str], status: str):
    conn.execute(
        "INSERT OR REPLACE INTO printed_files (job_id, file_id, attempt, printer, status, ts) VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, file_id, attempt, printer, status, datetime.utcnow().isoformat()),
    )
    conn.commit()


@_db_locked
def kv_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM agent_kv WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


@_db_locked
def kv_set(conn: sqlite3.Connection, key: str, value: str):
    conn.execute("INSERT OR REPLACE INTO agent_kv (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


def process_auto_collect(conn: sqlite3.Connection):
    """Automatically advance ready -> collected after pickup window passes."""
    if AUTO_COLLECT_SECS < 0:
        return
    cutoff = time.time() - AUTO_COLLECT_SECS
    with _DB_LOCK:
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
        if cur_status in ("collected", "cancelled", "failed") or job_data.get("is_delivery"):
            # A delivery is handed over by the shop owner with the customer's code, never by this app. Stop tracking it.
            with _DB_LOCK:
                conn.execute("UPDATE ready_queue SET collected = 1 WHERE job_id = ?", (job_id,))
                conn.commit()
            continue
        # A shop that takes money first can keep unpaid orders waiting (auto_collect_unpaid = false).
        if not AUTO_COLLECT_UNPAID and (job_data.get("payment_status") or "").lower() != "paid":
            continue
        if cur_status in ("ready", "printed"):
            if api_patch(f"/api/jobs/{job_id}/status", {
                "status": "collected",
                "agent_note": "Auto-collected by Varna Agent",
            }):
                with _DB_LOCK:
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

AGENT_VERSION = "1.4.2"
_last_heartbeat = 0.0
_cached_printer_info: list[dict] = []
_last_printer_scan = 0.0
_discovery_real = False           # True once the OS itself (not config.ini) told us the printer names
_server_predownload_enabled: bool = True

# Windows DeviceCapabilities ids and A3-ish paper codes (DMPAPER_A3, A3_EXTRA, A3_TRANSVERSE, ...)
_DC_PAPERS, _DC_DUPLEX, _DC_COLORDEVICE = 2, 7, 32
_DMPAPER_A3_CODES = {8, 63, 67, 68, 76}
MAX_PRINTERS_REPORTED = 20


def caps_from_name(name: str) -> dict:
    """Weak guesses from the printer's name only. None = no idea (the owner confirms in the dashboard)."""
    low = (name or "").lower()
    return {
        "color": True if ("colour" in low or "color" in low) else None,
        "a3": True if re.search(r"(?<![a-z0-9])a3(?![a-z0-9])", low) else None,
        "duplex": True if "duplex" in low else None,
    }


def parse_lpoptions(text: str) -> dict:
    """Read `lpoptions -p NAME -l` output (CUPS) into {color, a3, duplex}; None when not listed."""
    info: dict[str, Optional[bool]] = {"color": None, "a3": None, "duplex": None}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        k = key.split("/")[0].strip().lower()
        opts = [o.lstrip("*").strip().lower() for o in rest.split()]
        if not opts:
            continue
        if k in ("colormodel", "print-color-mode", "colormode", "color", "ricolormode"):
            info["color"] = any(o in ("rgb", "cmyk", "cmy", "srgb", "color", "colour", "colorrgb") for o in opts)
        elif k in ("pagesize", "media", "pageregion", "papersize"):
            info["a3"] = bool(info["a3"]) or any(o == "a3" or o.startswith("a3.") or o.startswith("a3-") for o in opts)
        elif k in ("duplex", "sides", "twosided", "duplexer"):
            info["duplex"] = any(
                o.startswith("duplex") or "two-sided" in o or o in ("longedge", "shortedge", "true", "installed")
                for o in opts
            )
    return info


def _windows_caps(name: str) -> dict:
    """Ask the Windows print driver what the printer can do. Best effort, never raises."""
    out: dict[str, Optional[bool]] = {}
    if not (IS_WINDOWS and HAS_WIN32PRINT):
        return out
    try:
        handle = win32print.OpenPrinter(name)
        try:
            port = (win32print.GetPrinter(handle, 2) or {}).get("pPortName") or ""
        finally:
            win32print.ClosePrinter(handle)
        c = win32print.DeviceCapabilities(name, port, _DC_COLORDEVICE)
        out["color"] = True if c == 1 else (False if c == 0 else None)
        papers = win32print.DeviceCapabilities(name, port, _DC_PAPERS)
        if isinstance(papers, (list, tuple)) and papers:
            out["a3"] = any(int(x) in _DMPAPER_A3_CODES for x in papers)
        d = win32print.DeviceCapabilities(name, port, _DC_DUPLEX)
        out["duplex"] = True if d == 1 else (False if d == 0 else None)
    except Exception as e:  # driver quirks must never break discovery
        log.debug("Capability probe failed for %s: %s", name, e)
    return out


def _linux_caps(name: str) -> dict:
    try:
        res = _run(["lpoptions", "-p", name, "-l"], capture_output=True, text=True, timeout=5)
        if res.returncode == 0:
            return parse_lpoptions(res.stdout)
    except Exception as e:
        log.debug("lpoptions failed for %s: %s", name, e)
    return {}


def _scan_printer_names() -> list[str]:
    """Printer names as the operating system lists them ([] when the scan fails)."""
    try:
        if IS_WINDOWS:
            res = _run(
                ["powershell", "-NoProfile", "-Command", "Get-Printer | Select-Object -ExpandProperty Name"],
                capture_output=True, text=True, timeout=8
            )
            if res.returncode == 0:
                return [line.strip() for line in res.stdout.splitlines() if line.strip()]
        else:
            res = _run(["lpstat", "-a"], capture_output=True, text=True, timeout=8)
            if res.returncode == 0:
                return [line.split()[0] for line in res.stdout.splitlines() if line.strip()]
    except Exception as e:
        log.debug("Printer scan failed: %s", e)
    return []


def discover_printer_info(force: bool = False) -> list[dict]:
    """Every printer on this PC with best-effort capabilities:
    [{name, color, a3, duplex, virtual}] (color/a3/duplex are True/False/None=unknown).
    The result is cached for 5 minutes; a failed rescan keeps the last good list."""
    global _cached_printer_info, _last_printer_scan, _discovery_real
    now = time.time()
    if not force and _cached_printer_info and (now - _last_printer_scan) < 300:
        return list(_cached_printer_info)

    names = _scan_printer_names()
    if names:
        info = []
        for n in sorted(set(names)):
            guess = caps_from_name(n)
            probed = _windows_caps(n) if IS_WINDOWS else _linux_caps(n)
            merged = {k: (probed.get(k) if probed.get(k) is not None else guess.get(k)) for k in ("color", "a3", "duplex")}
            info.append({"name": n, **merged, "virtual": is_virtual_printer(n)})
        _cached_printer_info = info
        _discovery_real = True
    elif not _cached_printer_info:
        # Nothing discovered yet: fall back to the names written in config.ini (old behaviour).
        fallback = sorted({p for p in PRINTERS.values() if p})
        _cached_printer_info = [
            {"name": n, "color": None, "a3": None, "duplex": None, "virtual": is_virtual_printer(n)} for n in fallback
        ]
    _last_printer_scan = now
    return list(_cached_printer_info)


def discover_printers(force: bool = False) -> list[str]:
    """List installed OS printer names."""
    return [i["name"] for i in discover_printer_info(force)]


# ── Multi-printer routing ─────────────────────────────────────────────────────
# The server sends the shop's enabled printers (printers_config). Routing is a pure function so it can
# be tested without any printer: choose_printer() / plan_jobs(). With no server config the agent keeps
# the old config.ini [printers] slots (pick_printer) - "legacy" mode.

_server_printers: list[dict] = []        # validated enabled printers from the server (empty = legacy mode)


def _paper_key(size: Any) -> str:
    return str(size or "A4").strip().upper()


def _wants_color(file_opts: dict) -> bool:
    return str(file_opts.get("color_mode") or "bw").strip().lower() in ("color", "colour")


def _label(p: dict) -> str:
    return str(p.get("display_name") or p.get("os_name") or "printer")


def _health_of(health: dict, name: str) -> tuple[bool, list[str]]:
    h = (health or {}).get(name)
    if not h:
        return True, []          # not checked = assume fine
    return bool(h.get("ok", True)), list(h.get("faults") or [])


def describe_faults(p: dict, faults: list[str]) -> str:
    return f"{_label(p)}: {', '.join(faults) if faults else 'not ready'}"


def choose_printer(
    file_opts: dict,
    printers: list[dict],
    health: dict,
    load: dict,
    override: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Pick the printer for ONE file. Pure: no I/O.

    printers: enabled printers [{os_name, display_name, color, bw, paper_sizes, duplex, default}]
    health:   {os_name: {"ok": bool, "faults": [..]}}   (missing = healthy)
    load:     {os_name: files already waiting/printing there}
    override: os_name the owner chose for this file (ignored unless that printer is enabled)
    Returns (os_name, None) when the file can print now, or (None, reason) when it must wait.
    A file never goes to a printer that cannot do what it needs (no A3 on an A4-only printer)."""
    by_name = {p["os_name"]: p for p in printers}

    if override and override in by_name:
        p = by_name[override]
        ok, faults = _health_of(health, override)
        if ok:
            return override, None
        return None, f"{describe_faults(p, faults)} (this order was set to print there)"

    wants_color = _wants_color(file_opts)
    size = _paper_key(file_opts.get("paper_size"))
    capable = [
        p for p in printers
        if (p.get("color") if wants_color else p.get("bw", True))
        and size in {_paper_key(x) for x in (p.get("paper_sizes") or ["A4"])}
    ]
    if not capable:
        return None, f"No printer set up for {size} {'colour' if wants_color else 'black & white'}"

    healthy = [p for p in capable if _health_of(health, p["os_name"])[0]]
    if not healthy:
        bad = [describe_faults(p, _health_of(health, p["os_name"])[1]) for p in capable]
        return None, "; ".join(bad[:3])

    pool = healthy
    if not wants_color:
        # Black & white goes to a dedicated B&W printer when one is ready, so a shop's colour printer
        # (expensive ink) is only used for B&W when nothing else can take it.
        plain = [p for p in pool if not p.get("color")]
        if plain:
            pool = plain
    if str(file_opts.get("sides") or "single").lower() == "double":
        duplex = [p for p in pool if p.get("duplex")]
        if duplex:
            pool = duplex          # soft preference: otherwise keep going on the same pool

    best = min(
        pool,
        key=lambda p: (int(load.get(p["os_name"], 0)), 0 if p.get("default") else 1, _label(p).lower(), p["os_name"]),
    )
    return best["os_name"], None


def plan_jobs(
    jobs: list[dict],
    printers: list[dict],
    health: dict,
    load: dict,
    is_done: Callable[[dict, dict], bool],
    max_pending: Optional[int] = None,
) -> tuple[list[tuple[dict, dict]], list[tuple[dict, str]]]:
    """Route every file of every queued job. Pure.

    Returns (ready, waiting):
      ready   = [(job, {file_id: printer_os_name | None})] in queue order; None = file already printed
      waiting = [(job, reason)] jobs that cannot start (no capable printer / printer faulty)
    A job starts only when ALL its files can print now. A waiting job never blocks the ones behind it.
    max_pending: when set, a job whose printer already has that many files waiting is held back for the
    next cycle (neither ready nor waiting) so queues stay short and re-routing stays fresh."""
    load = dict(load)
    ready: list[tuple[dict, dict]] = []
    waiting: list[tuple[dict, str]] = []
    for job in jobs:
        assignments: dict[Any, Optional[str]] = {}
        tentative: dict[str, int] = {}
        reason: Optional[str] = None
        for jf in job.get("files") or []:
            if is_done(job, jf):
                assignments[jf["id"]] = None
                continue
            opts = dict(jf.get("options") or {})
            ov = jf.get("printer_override")
            override = ov.get("os_name") if isinstance(ov, dict) and isinstance(ov.get("os_name"), str) else None
            running = {k: load.get(k, 0) + tentative.get(k, 0) for k in load.keys() | tentative.keys()}
            name, why = choose_printer(opts, printers, health, running, override)
            if name is None:
                reason = why
                break
            assignments[jf["id"]] = name
            tentative[name] = tentative.get(name, 0) + 1
        if reason is not None:
            waiting.append((job, reason))
            continue
        full = max_pending is not None and any(
            load.get(name, 0) >= max_pending for name in tentative
        )
        for name, n in tentative.items():
            load[name] = load.get(name, 0) + n
        if not full:
            ready.append((job, assignments))
    return ready, waiting


def _clean_server_printer(raw: Any, local_names: set) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    name = raw.get("os_name")
    if not isinstance(name, str) or not name or len(name) > 200:
        return None
    if name not in local_names:       # a server string is trusted ONLY if the OS also lists that printer
        return None
    sizes = raw.get("paper_sizes")
    sizes = [str(x) for x in sizes if isinstance(x, str)][:8] if isinstance(sizes, list) else []
    disp = raw.get("display_name")
    return {
        "id": raw.get("id") if isinstance(raw.get("id"), int) else None,
        "os_name": name,
        "display_name": disp.strip()[:60] if isinstance(disp, str) and disp.strip() else None,
        "color": raw.get("color") is True,
        "bw": raw.get("bw") is not False,
        "paper_sizes": sizes or ["A4"],
        "duplex": raw.get("duplex") is True,
        "default": raw.get("default") is True,
    }


def apply_server_printers(raw_list: Any, local_names: Optional[set] = None) -> list[dict]:
    """Install the server's printers_config (validated against the printers this PC really has).
    A list that is not usable never switches the agent back to legacy mode by accident:
    if the OS scan did not really work we keep what we had."""
    global _server_printers
    if not isinstance(raw_list, list):
        return _server_printers
    if local_names is None:
        info = discover_printer_info()
        if not _discovery_real:
            return _server_printers
        local_names = {i["name"] for i in info}
    cleaned = []
    for raw in raw_list[:MAX_PRINTERS_REPORTED]:
        p = _clean_server_printer(raw, local_names)
        if p is not None:
            cleaned.append(p)
        elif isinstance(raw, dict):
            log.warning("Ignoring printer %r from the server: not installed on this PC", str(raw.get("os_name"))[:80])
    _server_printers = cleaned
    return cleaned


def routing_printers() -> list[dict]:
    """Printers used for routing now; [] = legacy mode (config.ini slots)."""
    return list(_server_printers)


def route_one(file_opts: dict, load: Optional[dict] = None, override: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """Route a file with the live printer list + live health (used by Quick Print and compatibility paths)."""
    printers = routing_printers()
    if not printers:
        name = pick_printer(file_opts)
        return (name or None), (None if name else "No printer configured for these settings")
    health = {p["os_name"]: get_printer_health(p["os_name"]) for p in printers}
    return choose_printer(file_opts, printers, health, load or {}, override)


def ticket_printer() -> str:
    """Where cover slips (binding / paper / notes) print: the main printer."""
    printers = routing_printers()
    if printers:
        main = next((p for p in printers if p.get("default")), printers[0])
        return main["os_name"]
    return PRINTERS.get("bw", "")


def collect_health(names: list[str]) -> dict:
    out = {}
    for n in names:
        try:
            out[n] = get_printer_health(n)
        except Exception as e:
            out[n] = {"ok": False, "printer": n, "faults": [f"Unreachable ({e})"]}
    return out


def active_health_names() -> list[str]:
    """Printers that can receive work now: checked often (a fault must be noticed within seconds)."""
    printers = routing_printers()
    if printers:
        return sorted({p["os_name"] for p in printers})
    return sorted({p for p in PRINTERS.values() if p})


def other_health_names() -> list[str]:
    """Other real printers on this PC: only shown on the dashboard, so checked rarely (an unplugged
    network printer can make the status call slow; it must not slow down the ones that are printing)."""
    active = set(active_health_names())
    return sorted({i["name"] for i in discover_printer_info() if not i["virtual"]} - active)


def compute_pause(health: dict) -> tuple[bool, Optional[str]]:
    """The whole queue pauses only when NO printer that could print is healthy."""
    printers = routing_printers()
    names = [p["os_name"] for p in printers] if printers else sorted({p for p in PRINTERS.values() if p})
    if not names:
        return False, None
    bad = []
    for n in names:
        ok, faults = _health_of(health, n)
        if ok:
            return False, None
        bad.append(f"{n}: {', '.join(faults)}")
    return True, "; ".join(bad)


def build_printers_payload(health: dict) -> list[dict]:
    """The printers[] list for the heartbeat (what the dashboard shows and the server stores)."""
    out = []
    for i in discover_printer_info()[:MAX_PRINTERS_REPORTED]:
        h = health.get(i["name"]) or {}
        out.append({
            "name": i["name"],
            "ok": bool(h.get("ok", True)),
            "faults": list(h.get("faults") or [])[:5],
            "color": i.get("color"),
            "a3": i.get("a3"),
            "duplex": i.get("duplex"),
            "virtual": bool(i.get("virtual")),
        })
    return out


def show_message(title: str, text: str) -> None:
    """A plain Windows pop-up (shown on its own thread so printing is never held up). Elsewhere it only goes to the log."""
    log.info("%s - %s", title, text.replace("\n", " "))
    if not IS_WINDOWS:
        return

    threading.Thread(target=_native_message, args=(title, text), daemon=True).start()


_welcome_done = False
_bad_key_warned = False


def on_first_connect() -> None:
    """The first time the downloaded app reaches the server: start with Windows and tell the owner it works.
    Only for the packaged app (a developer running agent.py is not touched), and only once (flag in config.ini)."""
    global _welcome_done
    if _welcome_done or not getattr(sys, "frozen", False):
        return
    _welcome_done = True
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_FILE)
    if cfg.get("agent", "welcomed", fallback="false").strip().lower() == "true":
        return
    install_autostart()
    try:
        if not cfg.has_section("agent"):
            cfg.add_section("agent")
        cfg["agent"]["welcomed"] = "true"
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            cfg.write(f)
    except OSError as e:
        log.warning("Could not save the welcome flag: %s", e)
    show_message("Varna is connected",
                 "Varna is connected to your shop.\n\nOrders will now print by themselves. "
                 "You can close this message.\n\nKeep this PC switched on during shop hours. "
                 "Varna starts by itself whenever Windows starts.")


def on_bad_key() -> None:
    global _bad_key_warned
    if _bad_key_warned:
        return
    _bad_key_warned = True
    show_message("Varna cannot sign in",
                 "This Varna app was disconnected from the shop (its key was reset), is out of date, or the shop has been switched off.\n\n"
                 "Open your Varna page, tap Download for the shop PC again, and use the new app instead of this one.")


def maybe_heartbeat(
    force: bool = False,
    pause_reason: Optional[str] = None,
    health_map: Optional[dict] = None,
    conn: Optional[sqlite3.Connection] = None,
    waiting: Optional[list] = None,
):
    global _last_heartbeat, _server_predownload_enabled
    now = time.time()
    if force or (now - _last_heartbeat >= 30):
        payload = {
            "version": AGENT_VERSION,
            "printer_names": discover_printers(),
            "paused": bool(pause_reason),
            "paused_reason": pause_reason,
            "printers": build_printers_payload(health_map or {}),
        }
        if health_map is not None:
            payload["printer_health"] = health_map
        if waiting is not None:
            payload["waiting"] = waiting[:20]        # [] tells the server nothing is waiting any more
        r = api_post_response("/api/jobs/heartbeat", payload)
        if r is not None and r.ok:
            _last_heartbeat = now
            try:
                hb_data = r.json()
                if "enable_agent_predownload" in hb_data:
                    _server_predownload_enabled = bool(hb_data["enable_agent_predownload"])
                if isinstance(hb_data.get("printers_config"), list):
                    cfg = apply_server_printers(hb_data["printers_config"])
                    if conn is not None:
                        kv_set(conn, "printers_config", json.dumps(cfg))
            except Exception as e:
                log.debug("Heartbeat reply not applied: %s", e)
            log.debug("Heartbeat sent (paused=%s)", bool(pause_reason))
            on_first_connect()
        elif r is not None and r.status_code in (401, 403):
            on_bad_key()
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
                got = download_file(jid, fid, expected_sha256=jf.get("file_sha256") or "")
                if got is not None:
                    prefetched += 1
                    save_named_copy(j, jf, got)
            except Exception as exc:
                log.debug("Pre-download skipped for job %s file %s: %s", jid, fid, exc)
    return prefetched


_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

def _safe_name(text: str, limit: int = 40) -> str:
    """Customer name made safe for a Windows file name (any language kept; no \\ / : * ? \" < > |)."""
    t = _BAD_NAME_CHARS.sub(" ", str(text or ""))
    t = re.sub(r"\s+", "_", t.strip()).strip("._ ")
    return t[:limit].strip("._ ") or "Customer"

def _order_local_time(created_at) -> datetime:
    """The order time on the shop PC's clock. The server sends UTC without a time zone label."""
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except Exception:
        return datetime.now()

def named_copy_path(job: dict, jf: dict) -> Path:
    when = _order_local_time(job.get("created_at")).strftime("%Y-%m-%d_%H-%M")
    base = f"{_safe_name(job.get('customer_name'))}_{when}_{_safe_name(job.get('token_number') or 'J' + str(job.get('id')), 20)}"
    files = job.get("files") or []
    if len(files) > 1:
        ids = [f.get("id") for f in files]
        base += f"_{ids.index(jf.get('id')) + 1 if jf.get('id') in ids else 1}"
    return CACHE_DIR / "orders" / f"{base}.pdf"

def save_named_copy(job: dict, jf: dict, pdf_path) -> Optional[Path]:
    """Keep a readable copy of an order file next to the cache, e.g. cache/orders/Charan_2026-12-11_16-32_H-006.pdf.
    A hard link where possible (no extra disk space). Never raises: printing must never depend on this."""
    if not NAMED_COPIES or not pdf_path:
        return None
    try:
        dest = named_copy_path(job, jf)
        if dest.exists():
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(pdf_path, dest)
        except OSError:
            tmp = dest.with_suffix(".part")
            shutil.copy2(pdf_path, tmp)
            os.replace(tmp, dest)
        log.info("Saved copy: %s", dest)
        return dest
    except Exception as exc:
        log.debug("Named copy skipped: %s", exc)
        return None


def cleanup_pdf_cache(cache_dir: Path = CACHE_DIR, max_age_hours: int = 24) -> int:
    """Remove cached job PDFs older than `max_age_hours`, retaining recent files for instant reprints."""
    if not cache_dir.exists():
        return 0
    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    for pattern in ("job_*_file_*.pdf", "orders/*.pdf", "orders/*.part"):
        for p in cache_dir.glob(pattern):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
    return removed

# ── Build print settings string ───────────────────────────────────────────────

def find_sumatra() -> Optional[str]:
    """Find SumatraPDF.exe: configured path, next to the agent, then the usual install folders, then PATH.
    Its installer does not add itself to PATH, and a per-user install goes to %LOCALAPPDATA%."""
    candidates = [SUMATRA_PATH, str(BASE_DIR / "SumatraPDF.exe")]
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(var)
        if root:
            candidates.append(str(Path(root) / "SumatraPDF" / "SumatraPDF.exe"))
    for c in candidates:
        try:
            if c and Path(c).is_file():
                return str(c)
        except OSError:
            pass
    return shutil.which("SumatraPDF") or shutil.which("SumatraPDF.exe")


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
    Convert Varna page-range string "1-5,8" → SumatraPDF pages=1-5,8
    Returns None if all pages.
    """
    if not page_range or page_range.strip().lower() in ("", "all"):
        return None
    return page_range.strip()

IS_WINDOWS = platform.system() == "Windows"

# Varna.exe has no window of its own, so any program it starts (PowerShell to list the printers, schtasks,
# SumatraPDF) would flash a black console box on the shop PC unless told not to open one. Start every
# program through _run(): a test reads this file and fails if anything bypasses it.
CREATE_NO_WINDOW = 0x08000000


def _run(cmd, **kwargs):
    """subprocess.run that never opens a console window on Windows."""
    if IS_WINDOWS:
        kwargs.setdefault("creationflags", CREATE_NO_WINDOW)
    return subprocess.run(cmd, **kwargs)

# ── Hardware Printer Health & OS Spooler Tracking ───────────────────────────

try:
    import win32print  # type: ignore
    HAS_WIN32PRINT = True
except ImportError:
    win32print = None
    HAS_WIN32PRINT = False

_VIRTUAL_PRINTER_HINTS = (
    "microsoft print to pdf", "print to pdf", "onenote", "xps document writer", "fax",
    "adobe pdf", "cutepdf", "dopdf", "pdf24", "pdfcreator", "bullzip",
)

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
            res = _run(["lpstat", "-p", printer_name], capture_output=True, text=True, timeout=5)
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

def print_file(pdf_path: Path, file_opts: dict, copies: int, printer: Optional[str] = None) -> bool:
    """Print one PDF. `printer` = the printer chosen by routing; None = legacy config.ini slots."""
    if not printer:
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
        sumatra = find_sumatra()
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
                result = _run(cmd, timeout=120, capture_output=True, text=True)
                if result.returncode != 0:
                    log.warning("SumatraPDF exited %d for printer '%s': %s (exit 1 usually means SumatraPDF could not use "
                                "that printer: wrong name, switched off or removed)", result.returncode, printer, result.stderr)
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
            # "print" always goes to the Windows DEFAULT printer, which is the wrong one in a shop with
            # several printers. "printto" names the printer; use plain "print" only when it IS the default.
            try:
                is_default = HAS_WIN32PRINT and win32print.GetDefaultPrinter() == printer
            except Exception:
                is_default = False
            if is_default:
                win32api.ShellExecute(0, "print", str(pdf_path), None, ".", 0)
            else:
                win32api.ShellExecute(0, "printto", str(pdf_path), f'"{printer}"', ".", 0)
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
            result = _run(args, timeout=120, capture_output=True, text=True)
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
        f"  VARNA JOB TICKET    Token: {token}\n"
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

    bw_printer = ticket_printer()
    if IS_WINDOWS:
        sumatra = find_sumatra()
        if sumatra and bw_printer:
            _run(
                [sumatra, "-print-to", bw_printer, "-silent", tmp_path],
                timeout=60, capture_output=True
            )
    else:
        if bw_printer:
            _run(["lp", "-d", bw_printer, tmp_path], timeout=60, capture_output=True)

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
        sumatra = find_sumatra()
        if sumatra:
            res = _run(
                [sumatra, "-print-to", printer, "-print-settings", "simplex,monochrome,paper=A4", "-silent", str(sep_pdf)],
                timeout=60, capture_output=True, text=True
            )
            return res.returncode == 0
        return False
    res = _run(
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

# ── Print engine: files go to their printers; a job finishes when its last file is done ──────────

class _FileTask:
    __slots__ = ("jf", "printer", "opts", "copies")

    def __init__(self, jf: dict, printer: Optional[str]):
        self.jf = jf
        self.printer = printer
        self.opts = dict(jf.get("options") or {})
        self.opts["page_count"] = jf.get("page_count", 0)   # pass through for range calc
        try:
            self.copies = max(1, int(self.opts.get("copies", 1)))
        except (TypeError, ValueError):
            self.copies = 1


class _JobRun:
    """Book-keeping for one job being printed (possibly on several printers at once)."""

    def __init__(self, job: dict, attempt: int, tasks: list, skipped: dict):
        self.job = job
        self.attempt = attempt
        self.tasks = tasks
        self.lock = threading.Lock()
        self.results: dict[Any, tuple] = {fid: (True, prn, True) for fid, prn in skipped.items()}  # (ok, printer, skipped)
        self.total = len(tasks) + len(skipped)
        self.remaining = len(tasks)
        self.left_on: dict[Any, int] = {}
        for t in tasks:
            self.left_on[t.printer] = self.left_on.get(t.printer, 0) + 1
        self.printed_on: dict[Any, int] = {}
        self.needs_ticket = any(
            (jf.get("options") or {}).get("binding_type")
            or (jf.get("options") or {}).get("paper_type")
            or (jf.get("options") or {}).get("notes")
            for jf in (job.get("files") or [])
        )


class _PrinterWorker(threading.Thread):
    """One thread per printer: files for the same printer print in order, different printers in parallel."""

    def __init__(self, engine: "PrintEngine", printer: str):
        super().__init__(daemon=True, name=f"printer-{printer}"[:60])
        import queue
        self.engine = engine
        self.printer = printer
        self.q: "queue.Queue" = queue.Queue()

    def run(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            run, task = item
            self.engine._execute(run, task)


class PrintEngine:
    COOLDOWN_SECS = 60

    def __init__(self, conn: sqlite3.Connection, parallel: bool = False):
        self.conn = conn
        self.parallel = parallel
        self.lock = threading.RLock()
        self.in_flight: set = set()        # (job_id, attempt) being printed right now - never dispatched twice
        self.pending: dict = {}            # printer -> files queued or printing there
        self.workers: dict = {}
        self.cooldown: dict = {}           # (job_id, attempt) -> monotonic time before it may be retried

    # -- state seen by the planner ------------------------------------------------------------
    def busy(self) -> bool:
        with self.lock:
            return bool(self.in_flight)

    def load(self) -> dict:
        with self.lock:
            return {k: v for k, v in self.pending.items() if v > 0}

    def blocked(self, job: dict) -> bool:
        key = (job["id"], int(job.get("print_attempt") or 1))
        with self.lock:
            if key in self.in_flight:
                return True
            until = self.cooldown.get(key)
            if until is not None and until > time.monotonic():
                return True
            self.cooldown.pop(key, None)
            return False

    def is_done(self, job: dict, jf: dict) -> bool:
        return file_state(self.conn, job["id"], jf["id"], int(job.get("print_attempt") or 1)) == "printed"

    # -- starting a job -----------------------------------------------------------------------
    def start(self, job: dict, assignments: dict) -> None:
        """Begin printing `job`. Sequential engine: returns when the job is finished.
        Parallel engine: returns as soon as the files are queued on their printers."""
        job_id = job["id"]
        attempt = int(job.get("print_attempt") or 1)
        token = job.get("token_number", f"J{job_id}")
        tasks, skipped = [], {}
        for jf in job.get("files", []) or []:
            if file_state(self.conn, job_id, jf["id"], attempt) == "printed":
                skipped[jf["id"]] = file_printer(self.conn, job_id, jf["id"], attempt)
                log.info("File %s of job %s was already printed - not printing it again", jf["id"], token)
            else:
                tasks.append(_FileTask(jf, assignments.get(jf["id"])))
        run = _JobRun(job, attempt, tasks, skipped)
        with self.lock:
            self.in_flight.add((job_id, attempt))
            for t in tasks:
                self.pending[t.printer] = self.pending.get(t.printer, 0) + 1

        log.info("── Processing job %s (id=%d, files=%d) ──", token, job_id, len(job.get("files") or []))
        # Mark as printing (queued in outbox if Wi-Fi drops briefly)
        api_patch_or_queue(self.conn, f"/api/jobs/{job_id}/status", {"status": "printing"})

        if not tasks:
            self._finalize(run)
        elif self.parallel:
            for t in tasks:
                self._worker(t.printer).q.put((run, t))
        else:
            for t in tasks:
                self._execute(run, t)

    def _worker(self, printer: Optional[str]) -> "_PrinterWorker":
        with self.lock:
            w = self.workers.get(printer)
            if w is None or not w.is_alive():
                w = _PrinterWorker(self, printer or "")
                self.workers[printer] = w
                w.start()
            return w

    def stop(self, timeout: float = 5.0) -> None:
        with self.lock:
            workers = list(self.workers.values())
        for w in workers:
            w.q.put(None)
        for w in workers:
            w.join(timeout)

    # -- printing one file --------------------------------------------------------------------
    def _print_task(self, run: _JobRun, task: _FileTask) -> bool:
        job = run.job
        job_id, file_id = job["id"], task.jf["id"]
        token = job.get("token_number", f"J{job_id}")
        mark_file(self.conn, job_id, file_id, run.attempt, task.printer, "printing")
        try:
            pdf_path = download_file(job_id, file_id, expected_sha256=task.jf.get("file_sha256") or "")
        except TypeError:
            pdf_path = download_file(job_id, file_id)
        except Exception as exc:
            log.error("Download error for file %s: %s", file_id, exc)
            pdf_path = None
        if pdf_path is None:
            log.error("Skipping file %s - download failed", file_id)
            ok = False
        else:
            save_named_copy(job, task.jf, pdf_path)
            try:
                ok = bool(print_file(pdf_path, task.opts, task.copies, printer=task.printer))
            except Exception as exc:
                log.error("Print exception for file %s of job %s: %s", file_id, token, exc)
                ok = False
        mark_file(self.conn, job_id, file_id, run.attempt, task.printer, "printed" if ok else "failed")
        if ok:
            log.info("Printed file %s of job %s on %s ✓", file_id, token, task.printer or "default printer")
        else:
            log.error("Print FAILED for file %s of job %s", file_id, token)
        return ok

    def _execute(self, run: _JobRun, task: _FileTask) -> None:
        ok = False
        try:
            ok = self._print_task(run, task)
        except Exception as exc:  # whatever happens, the job's book-keeping below must still run
            log.exception("Unexpected error printing file %s of job %s: %s", task.jf.get("id"), run.job.get("id"), exc)
        with run.lock:
            run.results[task.jf["id"]] = (ok, task.printer, False)
            run.left_on[task.printer] -= 1
            run.remaining -= 1
            if ok:
                run.printed_on[task.printer] = run.printed_on.get(task.printer, 0) + 1
            last_on_printer = run.left_on[task.printer] == 0
            job_done = run.remaining == 0
            printed_here = run.printed_on.get(task.printer, 0) > 0
        with self.lock:
            self.pending[task.printer] = max(0, self.pending.get(task.printer, 1) - 1)
        if last_on_printer and printed_here and SEPARATOR_PAGE and task.printer:
            # Blank sheet after this order's last file on that printer (not on the cover-slip printer).
            try:
                if not (run.needs_ticket and task.printer == ticket_printer()):
                    print_separator_page(task.printer)
            except Exception as exc:
                log.warning("Separator page failed on %s: %s", task.printer, exc)
        if job_done:
            self._finalize(run)

    # -- finishing a job ----------------------------------------------------------------------
    def _finalize(self, run: _JobRun) -> None:
        job, attempt, conn = run.job, run.attempt, self.conn
        job_id = job["id"]
        token = job.get("token_number", f"J{job_id}")
        key = (job_id, attempt)
        failed_count = 0
        try:
            if run.needs_ticket:
                try:
                    print_job_ticket(job)
                except Exception as exc:
                    log.warning("Job ticket failed for %s: %s", token, exc)
            printed_count = sum(1 for ok, _, _ in run.results.values() if ok)
            skipped_count = sum(1 for _, _, sk in run.results.values() if sk)
            failed_count = run.total - printed_count
            if failed_count == 0:
                new_status = "ready"
                mark_printed(conn, job_id, "ready", attempt)
                log.info("Job %s → ready ✓", token)
            elif printed_count == 0:
                new_status = "failed"
                mark_printed(conn, job_id, "failed", attempt)
                log.error("Job %s → ALL files failed", token)
            else:
                new_status = "ready"  # partial print - mark ready; ticket covers manual/retry
                mark_printed(conn, job_id, "ready", attempt)
                log.warning("Job %s → partial ready (%d ok, %d failed)", token, printed_count, failed_count)

            note = f"Agent: {printed_count}/{len(job.get('files') or [])} files printed"
            if skipped_count:
                note += f" ({skipped_count} had already been printed earlier and were not printed again)"
            sync_payload = {
                "status": new_status,
                "agent_note": note,
                "files_printed": [
                    {"file_id": fid, "printer": prn}
                    for fid, (ok, prn, _) in list(run.results.items())[:50] if ok and prn
                ],
            }
            if new_status == "ready" and failed_count:
                sync_payload["partial"] = True      # some files missing: no "ready" buzz to the customer
            if not api_patch(f"/api/jobs/{job_id}/status", sync_payload):
                enqueue_sync(conn, "PATCH", f"/api/jobs/{job_id}/status", sync_payload)
                log.warning("Could not report status for job %s - queued in pending_sync", token)
            if new_status == "ready":
                if not failed_count:
                    record_ready_job(conn, job_id)      # half-printed orders wait for the owner
                try:
                    notify_owner_whatsapp(job)
                except Exception as exc:
                    log.warning("WhatsApp notice failed for %s: %s", token, exc)
            # Cached PDFs are retained in CACHE_DIR until cleanup_pdf_cache(max_age_hours=24) so reprints skip download.
        finally:
            with self.lock:
                self.in_flight.discard(key)
                if failed_count:
                    self.cooldown[key] = time.monotonic() + self.COOLDOWN_SECS   # no hot retry loop


def process_job(job: dict, conn: sqlite3.Connection):
    """Print one whole job, one file after another (compatibility entry point; the main loop uses PrintEngine)."""
    eng = PrintEngine(conn, parallel=False)
    assignments = {}
    for jf in job.get("files", []) or []:
        ov = jf.get("printer_override")
        override = ov.get("os_name") if isinstance(ov, dict) and isinstance(ov.get("os_name"), str) else None
        name, _why = route_one(dict(jf.get("options") or {}), override=override)
        assignments[jf["id"]] = name
    eng.start(job, assignments)

# ── Main poll loop ────────────────────────────────────────────────────────────

def check_interrupted_printing_jobs(conn: Optional[sqlite3.Connection] = None):
    """
    On agent startup after a crash/power-cut, warn in logs for any jobs stuck
    in 'printing' >10 minutes instead of blindly auto-reprinting half-done stacks.
    Shop staff get a 1-click Reprint / Mark Ready alert banner in /dashboard.
    One safe exception: if our own records show EVERY file of such a job was printed (we only crashed
    before telling the server), report it ready - nothing needs printing.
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
        if conn is not None:
            files = j.get("files") or []
            attempt = int(j.get("print_attempt") or 1)
            if files and all(file_state(conn, j["id"], f["id"], attempt) == "printed" for f in files):
                payload = {
                    "status": "ready",
                    "agent_note": "Agent restarted after printing - all files were already printed",
                    "files_printed": [
                        {"file_id": f["id"], "printer": file_printer(conn, j["id"], f["id"], attempt)}
                        for f in files[:50] if file_printer(conn, j["id"], f["id"], attempt)
                    ],
                }
                mark_printed(conn, j["id"], "ready", attempt)
                api_patch_or_queue(conn, f"/api/jobs/{j['id']}/status", payload)
                record_ready_job(conn, j["id"])
                log.info("Recovered job id=%s after restart: every file was already printed -> ready", j["id"])
                continue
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
<title>Varna Quick Print</title>
<style>body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;max-width:460px;margin:2rem auto;padding:0 1rem;background:#FAFAFA;color:#18181B;-webkit-font-smoothing:antialiased}
.card{background:#fff;border:1px solid #E4E4E7;border-radius:14px;padding:1.5rem;box-shadow:0 1px 2px rgba(24,24,27,.04)}
h2{margin:0 0 .15rem;font-size:1.3rem;letter-spacing:-.02em}.sub{margin:0 0 .5rem;color:#52525B;font-size:.9rem}
label{display:block;font-weight:600;margin:.85rem 0 .3rem;font-size:.85rem;color:#52525B}select,input,button{width:100%;padding:.7rem;border-radius:10px;border:1px solid #D4D4D8;font-size:1rem;font-family:inherit;background:#fff;color:#18181B}
button{background:#18181B;color:#fff;border:none;font-weight:700;margin-top:1.1rem;cursor:pointer}button:hover{background:#27272A}.msg{margin-top:.75rem;font-weight:600}</style>
<div class="card"><h2>Quick Print</h2><p class="sub">Works without internet. Use it on this shop PC.</p>
<form id="qp"><label>File (PDF / Photo)</label><input type="file" name="file" accept=".pdf,image/*" required>
<label>Colour</label><select name="color_mode"><option value="bw">Black &amp; White</option><option value="color">Colour</option></select>
<label>Sides</label><select name="sides"><option value="single">Single-sided</option><option value="double">Double-sided</option></select>
<label>Printer</label><select name="printer" id="printer"><option value="">Auto (best printer)</option></select>
<label>Copies</label><input type="number" name="copies" value="1" min="1" max="500">
<button type="submit">Print Now</button></form><div class="msg" id="msg"></div></div>
<script>const _QP_TOK=document.querySelector('meta[name="qp-token"]').content;
fetch('/printers',{headers:{'X-QP-Token':_QP_TOK}}).then(r=>r.json()).then(d=>{const sel=document.getElementById('printer');
(d.printers||[]).forEach(p=>{const o=document.createElement('option');o.value=p.value;o.textContent=p.name;sel.appendChild(o)})}).catch(()=>{});
document.getElementById('qp').onsubmit=async e=>{e.preventDefault();const m=document.getElementById('msg');m.textContent='Printing...';
try{const r=await fetch('/print',{method:'POST',headers:{'X-QP-Token':_QP_TOK},body:new FormData(e.target)});const d=await r.json();m.textContent=r.ok?'✅ Sent to printer: '+(d.printer||'default'):'❌ '+(d.error||'Failed')}
catch(err){m.textContent='❌ '+err.message}};</script>"""


def quick_print_printers() -> list[dict]:
    """Choices for the Quick Print dropdown: the shop's enabled printers (or every real printer on this PC)."""
    enabled = routing_printers()
    if enabled:
        return [{"value": p["os_name"], "name": _label(p)} for p in enabled]
    return [{"value": i["name"], "name": i["name"]} for i in discover_printer_info() if not i["virtual"]]


def resolve_quick_print_printer(value: Any) -> Optional[str]:
    """'' / 'auto' -> None (let the agent choose). Anything else must be a printer this PC really has."""
    v = str(value or "").strip()
    if v == "" or v.lower() == "auto":
        return None
    if len(v) <= 200 and v in {i["name"] for i in discover_printer_info()}:
        return v
    raise ValueError("Unknown printer")


def handle_quick_print_bytes(filename: str, raw_bytes: bytes, color_mode: str = "bw", sides: str = "single", copies: int = 1, printer: Optional[str] = None) -> tuple[bool, str]:
    """Convert raw PDF/image bytes locally if needed and print directly on local printer without internet.
    `printer` (already validated) = a printer picked by hand; None = the agent chooses."""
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
    if printer is None:
        printer, why = route_one(opts)
        if printer is None:
            raise ValueError(why or "No printer available for these settings")
    ok = print_file(pdf_path, opts, opts["copies"], printer=printer)
    return ok, printer or ""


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
            if self.path.split("?", 1)[0] == "/printers":
                tok = (self.headers.get("X-QP-Token") or "").strip()
                if not tok or not tok.isascii() or not hmac.compare_digest(tok.encode("ascii"), run_token.encode("ascii")):
                    self._send_json(403, {"ok": False, "error": "Invalid or missing Quick Print token"})
                    return
                self._send_json(200, {"ok": True, "printers": quick_print_printers()})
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
                chosen = resolve_quick_print_printer(fields.get("printer", b"").decode("utf-8", errors="ignore"))
                ok, pr = handle_quick_print_bytes("quickprint.pdf" if raw.startswith(b"%PDF") else "quickprint.png", raw, cm, sd, cp, chosen)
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


class PairingRefused(RuntimeError):
    """The server answered, and said no to the pairing code. `status` is its HTTP status."""

    def __init__(self, status: int, text: str):
        super().__init__(f"Pairing failed ({status}): {text}")
        self.status = status


def pair_with_code(server_url: str, pairing_code: str) -> str:
    """Exchange a one-time pairing code for a new API key (the server keeps only a hash of it)."""
    r = requests.post(
        f"{server_url.rstrip('/')}/api/jobs/pair",
        json={"pairing_code": pairing_code.strip()},
        timeout=HTTP_TIMEOUT,
    )
    if not r.ok:
        raise PairingRefused(r.status_code, r.text)
    data = r.json()
    return data["api_key"]


PAIR_TRIES = 4          # a PC that has just been switched on may not have its internet yet
PAIR_WAIT_SECONDS = 3


def _stop_with_message(title: str, text: str) -> bool:
    """The app is about to close, so the box must wait to be read (show_message would be cut off). Returns False."""
    log.critical("%s - %s", title, text.replace("\n", " "))
    if getattr(sys, "frozen", False) and IS_WINDOWS:
        _native_message(title, text)
    return False


def _save_key_to_config(key: str) -> None:
    """Put the key in config.ini in place of the pairing code. Written to a side file first, so a power cut cannot leave
    a half-written config.ini."""
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_FILE, encoding="utf-8")
    if not cfg.has_section("server"):
        cfg.add_section("server")
    cfg["server"]["api_key"] = key
    cfg.remove_option("server", "pairing_code")
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        cfg.write(f)
    os.replace(tmp, CONFIG_FILE)


def ensure_paired() -> bool:
    """A downloaded app carries a one-time pairing code, not a key. Trade the code for this PC's own key on the first
    start, keep the key in config.ini and drop the code. Returns True when the app has a key and may start."""
    global API_KEY
    if API_KEY:
        return True
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_FILE, encoding="utf-8")
    code = cfg.get("server", "pairing_code", fallback="").strip()
    if not code:
        return _stop_with_message(
            "Varna is not linked to a shop",
            "This copy of Varna does not know which shop it belongs to.\n\n"
            "Open your Varna page, tap Download for the shop PC, and use that app instead.")
    probe = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    try:                                    # check first: the code works once, so it must not be spent if the key cannot be kept
        with open(probe, "w", encoding="utf-8") as f:
            f.write("")
        probe.unlink()
    except OSError:
        return _stop_with_message(
            "Varna cannot save its settings",
            "Varna cannot save its settings in this folder.\n\n"
            "If you opened Varna from inside the zip file, right-click the zip, choose Extract All, "
            "and open Varna from the new folder. Or move the Varna-ShopPC folder to your Desktop.")
    server = SERVER_URL
    for attempt in range(1, PAIR_TRIES + 1):
        try:
            key = pair_with_code(server, code)
            break
        except PairingRefused as e:
            if e.status == 401:
                return _stop_with_message(
                    "Varna needs a fresh download",
                    "This copy of Varna was set up more than a day ago, or it was already used.\n\n"
                    "Open your Varna page, tap Download for the shop PC again, and use the new app.")
            if e.status == 429:
                return _stop_with_message(
                    "Varna is waiting",
                    "There were too many tries. Please wait 15 minutes, then open Varna again.")
            err = e
        except requests.RequestException as e:
            err = e
        log.warning("Pairing try %d of %d failed: %s", attempt, PAIR_TRIES, err)
        if attempt < PAIR_TRIES:
            time.sleep(PAIR_WAIT_SECONDS)
    else:
        if isinstance(err, PairingRefused):
            return _stop_with_message(
                "Varna could not finish setting up",
                "The Varna server did not answer properly. Please try again in a few minutes.")
        return _stop_with_message(
            "Varna could not finish setting up",
            "Varna could not reach the internet to finish setting up.\n\n"
            "Check this PC's internet connection, then open Varna again.")
    API_KEY = key
    HEADERS["X-API-Key"] = key
    try:
        _save_key_to_config(key)
    except OSError as e:                    # cannot happen after the check above, but never lose the key quietly
        log.error("Could not save the key to config.ini: %s", e)
    log.info("Paired with the server; the key is saved in config.ini")
    return True


def plan_jobs_legacy(jobs: list[dict], health: dict, is_done: Callable[[dict, dict], bool]) -> tuple[list, list]:
    """No printers from the server: route with the config.ini slots exactly as before (pick_printer),
    but a job whose printer is faulty only waits itself instead of stopping everything."""
    ready, waiting = [], []
    for job in jobs:
        assignments: dict = {}
        reason = None
        for jf in job.get("files") or []:
            if is_done(job, jf):
                assignments[jf["id"]] = None
                continue
            name = pick_printer(dict(jf.get("options") or {}))
            if not name:
                reason = "No printer configured for these settings"
                break
            ok, faults = _health_of(health, name)
            if not ok:
                reason = f"{name}: {', '.join(faults) or 'not ready'}"
                break
            assignments[jf["id"]] = name
        if reason:
            waiting.append((job, reason))
        else:
            ready.append((job, assignments))
    return ready, waiting


def restore_printer_config(conn: sqlite3.Connection) -> None:
    """After a restart, use the last printers_config the server sent (until the next heartbeat refreshes it)."""
    raw = kv_get(conn, "printers_config")
    if not raw:
        return
    try:
        apply_server_printers(json.loads(raw))
    except Exception as e:
        log.debug("Stored printer config not restored: %s", e)


class _LoopState:
    def __init__(self):
        self.backoff = POLL_INTERVAL
        self.consecutive_errors = 0
        self.was_paused = False
        self.last_cache_gc = 0.0
        self.last_collect = 0.0
        self.last_fetch = 0.0
        self.health: dict = {}
        self.health_ts: dict = {}          # printer -> when its health was last read
        self.health_sig = ""
        self.waiting: list = []
        self.waiting_sig: tuple = ()       # what the server was last told is waiting
        self.waiting_hb_at = 0.0


def _health_signature(health: dict) -> str:
    return "|".join(f"{n}:{int(bool(h.get('ok', True)))}:{','.join(h.get('faults') or [])}" for n, h in sorted(health.items()))


def run_cycle(conn: sqlite3.Connection, engine: PrintEngine, st: _LoopState) -> float:
    """One pass of the main loop. Returns how many seconds to sleep before the next pass."""
    now_ts = time.time()
    if now_ts - st.last_cache_gc >= 1800:
        cleanup_pdf_cache()
        st.last_cache_gc = now_ts
    flush_pending_sync(conn)

    for names, every in ((active_health_names(), 3.0), (other_health_names(), 60.0)):
        stale = [n for n in names if now_ts - st.health_ts.get(n, 0.0) >= every]
        if stale:
            st.health.update(collect_health(stale))
            for n in stale:
                st.health_ts[n] = now_ts
    health = st.health
    paused, pause_reason = compute_pause(health)
    sig = _health_signature(health)
    changed = sig != st.health_sig
    st.health_sig = sig

    if paused:
        if not st.was_paused:
            log.warning("AUTO-PAUSED queue due to hardware fault: %s", pause_reason)
        maybe_heartbeat(force=changed or not st.was_paused, pause_reason=pause_reason, health_map=health, conn=conn)
        st.was_paused = True
        if now_ts - st.last_collect >= POLL_INTERVAL:
            process_auto_collect(conn)
            st.last_collect = now_ts
        return POLL_INTERVAL

    if st.was_paused:
        log.info("Printer fault cleared — AUTO-RESUMING print queue ✓")
        maybe_heartbeat(force=True, pause_reason=None, health_map=health, conn=conn, waiting=st.waiting)
        st.was_paused = False
    else:
        maybe_heartbeat(force=changed, health_map=health, conn=conn, waiting=st.waiting)

    if now_ts - st.last_collect >= POLL_INTERVAL:
        process_auto_collect(conn)
        st.last_collect = now_ts

    if engine.busy() and now_ts - st.last_fetch < POLL_INTERVAL:
        jobs = list(_cached_queued_jobs)       # re-plan from what we already know; no extra server call
    else:
        jobs = fetch_queued_jobs()
        st.last_fetch = now_ts
    st.consecutive_errors = 0

    candidates = [
        j for j in jobs
        if not engine.blocked(j) and not already_printed(conn, j["id"], int(j.get("print_attempt") or 1))
    ]
    printers = routing_printers()
    if printers:
        ready, waiting = plan_jobs(
            candidates, printers, health, engine.load(), engine.is_done,
            max_pending=MAX_PENDING_PER_PRINTER if engine.parallel else None,
        )
    else:
        ready, waiting = plan_jobs_legacy(candidates, health, engine.is_done)
    st.waiting = [{"job_id": j["id"], "reason": str(why)[:120]} for j, why in waiting]
    wsig = tuple(sorted((w["job_id"], w["reason"]) for w in st.waiting))
    if wsig != st.waiting_sig and now_ts - st.waiting_hb_at >= 5:
        # tell the dashboard right away why an order is waiting (or that it no longer is)
        st.waiting_sig, st.waiting_hb_at = wsig, now_ts
        maybe_heartbeat(force=True, health_map=health, conn=conn, waiting=st.waiting)
    for j, why in waiting:
        log.info("Job %s waits: %s", j.get("token_number", j.get("id")), why)

    to_start = ready if engine.parallel else ready[:1]
    started = set()
    for job, assignments in to_start:
        attempt = int(job.get("print_attempt") or 1)
        try:
            engine.start(job, assignments)
            started.add(job["id"])
        except Exception as e:
            log.exception("Unexpected error processing job %d: %s", job["id"], e)
            err_payload = {"status": "failed", "agent_note": f"Agent exception: {e}"}
            mark_printed(conn, job["id"], "failed", attempt)
            with engine.lock:
                engine.in_flight.discard((job["id"], attempt))
                engine.cooldown[(job["id"], attempt)] = time.monotonic() + engine.COOLDOWN_SECS
            if not api_patch(f"/api/jobs/{job['id']}/status", err_payload):
                enqueue_sync(conn, "PATCH", f"/api/jobs/{job['id']}/status", err_payload)

    waiting_ids = {j["id"] for j, _ in waiting}
    rest = [j for j in candidates if j["id"] not in started and j["id"] not in waiting_ids]
    if rest:
        predownload_queued_jobs(rest)

    if started:
        st.backoff = POLL_INTERVAL
        return 1.0 if engine.parallel else 0.0
    if engine.busy():
        return 1.0
    if waiting:
        st.backoff = POLL_INTERVAL
        return POLL_INTERVAL                    # a printer may be fixed any moment: keep checking
    st.backoff = min(st.backoff + 5, IDLE_MAX_POLL)
    return st.backoff


def run():
    log.info("Varna Agent starting — server=%s (spooler_monitor=%s, parallel_printers=%s)",
             SERVER_URL, HAS_WIN32PRINT, PARALLEL_PRINTERS)
    if not ensure_paired():
        sys.exit(1)
    if API_KEY == "PASTE_YOUR_API_KEY_HERE":
        log.critical("API key not configured in config.ini. Exiting.")
        sys.exit(1)
    if IS_WINDOWS:
        _sumatra = find_sumatra()
        if _sumatra:
            log.info("SumatraPDF found: %s", _sumatra)
        else:
            log.error("SumatraPDF NOT FOUND - install it from https://www.sumatrapdfreader.org/ "
                      "(copies, page ranges and B&W/colour settings need it)")

    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    init_db(conn)
    _set_windows_keep_awake(True)
    start_quick_print_server(QUICK_PRINT_PORT)
    restore_printer_config(conn)
    flush_pending_sync(conn)
    check_interrupted_printing_jobs(conn)

    engine = PrintEngine(conn, parallel=PARALLEL_PRINTERS)
    st = _LoopState()
    try:
        while True:
            try:
                delay = run_cycle(conn, engine, st)
            except Exception as e:
                st.consecutive_errors += 1
                st.backoff = min(max(POLL_INTERVAL, st.backoff * 2), MAX_BACKOFF)
                log.warning("Poll error #%d: %s — sleeping %ds", st.consecutive_errors, e, st.backoff)
                delay = st.backoff
            if delay > 0:
                time.sleep(delay)
    finally:
        engine.stop()
        _set_windows_keep_awake(False)

# ── Windows auto-start ────────────────────────────────────────────────────────

AUTOSTART_NAME = "VarnaAgent"
# The names the app was registered under before the rename to Varna. A PC that had it must not start two copies at log-on.
LEGACY_AUTOSTART_NAMES = ("PrintQAgent",)
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _forget_autostart(name: str):
    """Remove one start-up entry (Task Scheduler and the registry Run list). Best effort: a PC that never had it is fine."""
    try:
        _run(["schtasks", "/Delete", "/F", "/TN", name], capture_output=True, timeout=10)
    except Exception:
        pass
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE)
        try:
            winreg.DeleteValue(key, name)
        finally:
            winreg.CloseKey(key)
    except Exception:
        pass


def _forget_old_autostart():
    for old in LEGACY_AUTOSTART_NAMES:
        _forget_autostart(old)


def install_autostart():
    """Register VarnaAgent in Windows Task Scheduler (with HKCU Run fallback)."""
    if not IS_WINDOWS:
        print("Auto-start only implemented for Windows.")
        return
    exe_path = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        windowless = exe_path.with_name("Varna.exe")     # the one without a black window to close by mistake
        cmd = f'"{windowless if windowless.exists() else exe_path}"'
    else:
        script_path = Path(__file__).resolve()
        # Use pythonw.exe if available so closing black cmd windows won't kill agent
        pyw = exe_path.with_name("pythonw.exe")
        runner = pyw if pyw.exists() else exe_path
        cmd = f'"{runner}" "{script_path}"'

    try:
        res = _run(
            ["schtasks", "/Create", "/F", "/TN", AUTOSTART_NAME, "/SC", "ONLOGON", "/TR", cmd],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            print(f"Task Scheduler auto-start registered: {AUTOSTART_NAME} -> {cmd}")
            _forget_old_autostart()
            return
    except Exception:
        pass

    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
        winreg.CloseKey(key)
        print(f"Registry auto-start registered: {cmd}")
        _forget_old_autostart()
    except Exception as e:
        print(f"Could not register auto-start: {e}")

def uninstall_autostart():
    if not IS_WINDOWS:
        return
    for name in (AUTOSTART_NAME, *LEGACY_AUTOSTART_NAMES):
        _forget_autostart(name)
    print("Auto-start removed.")

# ── Interactive Shop PC Setup Wizard ──────────────────────────────────────────

def _argv_value(flag: str) -> Optional[str]:
    """The word after `flag` on the command line, or None."""
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("--"):
            return sys.argv[i + 1].strip()
    return None


def run_setup_wizard() -> int:
    """Interactive setup. With `--server URL --code CODE` it asks nothing (the dashboard shows that line to copy).
    Returns 0 when the config was saved, 1 when it could not be."""
    print("\n====================================================")
    print("  Varna Shop Agent - 2-Minute Printer Setup Wizard")
    print("====================================================\n")

    quick_code = _argv_value("--code")
    quick = bool(quick_code)

    def ask(prompt: str) -> str:
        return "" if quick else input(prompt).strip()

    if quick and not _argv_value("--server"):
        print("Add the shop address too, for example:  --server https://your-site.example.com --code " + quick_code)
        return 1
    default_url = (_argv_value("--server") or SERVER_URL or "https://varna.duckdns.org").rstrip("/")
    url = (ask(f"Cloud Server URL [{default_url}]: ") or default_url).rstrip("/")
    pair_in = quick_code or ask("Shop Pairing Code (recommended, e.g. PQ-1-A1B2C3 — or press Enter for API Key): ")
    if pair_in:
        try:
            key = pair_with_code(url, pair_in)
        except requests.RequestException:
            print(f"\nCould not reach {url}. Check this PC's internet connection and the web address, then try again.")
            return 1
        except RuntimeError as e:
            print(f"\nThe code was not accepted ({e}).")
            print("Codes work once and expire after 15 minutes. Get a new code from your Varna dashboard and try again.")
            return 1
        print("Paired successfully ✓")
    else:
        key = ask(f"Shop API Key [{API_KEY}]: ") or API_KEY

    info = discover_printer_info(force=True)
    if info:
        print(f"\nFound {len(info)} printer(s) on this PC:")
        for i in info:
            print(f"  - {i['name']}" + ("  (virtual / PDF - will be switched off)" if i["virtual"] else ""))
        print("\nNothing to choose here. Varna shows these printers in your dashboard")
        print("(Settings > Printers) - tick which ones to use and what each can print.")
    else:
        print("\nNo printers found on this PC. Install your printer, then run the agent again.")
    # Old-style slots stay in config.ini only as a safety net for servers that do not send printers yet.
    real = [i["name"] for i in info if not i["virtual"]] or [i["name"] for i in info]
    main = PRINTERS.get("bw") if PRINTERS.get("bw") in real else (real[0] if real else "Microsoft Print to PDF")
    bw_p = main
    color_p = PRINTERS.get("color") if PRINTERS.get("color") in real else main
    a3_p = PRINTERS.get("a3") if PRINTERS.get("a3") in real else main
    sep_ans = ask("\nDrop reusable blank separator sheet after each order? [Y/n]: ").lower()
    sep_val = "false" if sep_ans in ("n", "no") else "true"
    wa_ans = ask("Auto-open WhatsApp Desktop when an order is ready? (may switch window focus) [y/N]: ").lower()
    wa_val = "true" if wa_ans in ("y", "yes") else "false"
    col_raw = ask("Auto-mark Ready orders as Collected after (seconds, -1 to keep manual) [1800 = 30 min]: ")
    col_val = col_raw if col_raw.lstrip("-").isdigit() else "1800"

    sumatra_found = find_sumatra() if IS_WINDOWS else None
    if IS_WINDOWS:
        if sumatra_found:
            print(f"\nSumatraPDF found: {sumatra_found}")
        else:
            print("\n*** SumatraPDF NOT FOUND. Install it from https://www.sumatrapdfreader.org/ , "
                  "otherwise copies, page ranges and B&W/colour settings are ignored. ***")

    cfg = configparser.ConfigParser()
    cfg["server"] = {"url": url.rstrip("/"), "api_key": key}
    cfg["printers"] = {"bw": bw_p, "color": color_p, "a3": a3_p}
    cfg["agent"] = {
        "poll_interval": "5",
        "idle_max_poll": "30",
        "max_backoff": "60",
        "predownload": "true",
        "parallel_printers": "true",
        "quick_print_port": "8766",
        "separator_page": sep_val,
        "auto_whatsapp": wa_val,
        "auto_collect_seconds": col_val,
        "sumatra_path": sumatra_found or SUMATRA_PATH,
        "cache_dir": "./cache",
        "db_path": "./agent_state.db",
        "log_file": "./agent.log",
    }
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        cfg.write(f)
    print(f"\nSaved config to {CONFIG_FILE}")

    if IS_WINDOWS:
        auto_ans = ask("Start Varna Agent automatically when Windows boots? [Y/n]: ").lower()
        if auto_ans not in ("n", "no"):
            install_autostart()
    print("\nSetup complete! Run the agent now (no arguments needed).")
    return 0


# ── Test print: python agent.py --test-print ["Printer name"] [--color] ─────────────────────

def make_test_pdf(printer: str, when: Optional[datetime] = None) -> bytes:
    """One A4 page, built by hand (no extra libraries): says which printer it went to, with colour blocks."""
    when = when or datetime.now()

    def esc(t) -> str:
        t = str(t).encode("latin-1", "replace").decode("latin-1")
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    lines = [("Varna test page", 28), (f"Printer: {printer}", 14), (f"Sent: {when:%Y-%m-%d %H:%M:%S}", 14),
             ("If you can read this, the printer works with Varna.", 12)]
    ops = ["BT"]
    y = 770
    for text, size in lines:
        ops.append(f"/F1 {size} Tf 1 0 0 1 56 {y} Tm ({esc(text)}) Tj")
        y -= size + 14
    ops.append("ET")
    for i, rgb in enumerate(("0.9 0.1 0.1", "0.1 0.7 0.2", "0.1 0.3 0.9")):   # red, green, blue (grey in B&W mode)
        ops.append(f"{rgb} rg {56 + i * 120} 640 100 60 re f")
    content = "\n".join(ops).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def run_test_print(printer: Optional[str] = None, color: bool = False) -> int:
    """Send one test page through the same code real orders use. Returns 0 = printed, 1 = failed, 2 = bad input."""
    names = discover_printers(force=True)

    def show_list() -> None:
        print("Printers on this PC:")
        for n in names:
            print("  -", n + ("   (virtual: cannot be tested here)" if is_virtual_printer(n) else ""))

    if not printer:
        real = [n for n in names if not is_virtual_printer(n)]
        if len(real) != 1:
            print('Which printer? Run again with its exact name, for example:\n  python agent.py --test-print "HP LaserJet M1136"')
            show_list()
            return 2
        printer = real[0]
    match = next((n for n in names if n.lower() == printer.lower()), None)
    if match is None:
        print(f'There is no printer called "{printer}" on this PC.')
        show_list()
        return 2
    printer = match
    path = CACHE_DIR / "test_page.pdf"
    path.write_bytes(make_test_pdf(printer))
    print(f'Sending a {"colour" if color else "black and white"} test page to "{printer}" ...')
    try:
        ok = bool(print_file(path, {"color_mode": "color" if color else "bw", "sides": "single",
                                    "paper_size": "A4", "page_count": 1}, 1, printer=printer))
    except Exception as exc:
        log.error("Test print failed: %s", exc)
        ok = False
    if ok:
        print("OK. The printer accepted the page. Take it from the tray: it should say the printer name.")
        return 0
    print("FAILED. Common causes: printer switched off or offline, out of paper or cover open, the name above is not exactly "
          "the Windows name, or SumatraPDF is not installed.")
    print(f"Details: {LOG_FILE if 'LOG_FILE' in globals() else 'agent.log'} (last lines).")
    return 1


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--setup" in sys.argv:
        sys.exit(run_setup_wizard())
    if "--list-printers" in sys.argv:
        for p in discover_printers(force=True):
            print(p)
        if IS_WINDOWS:
            print("SumatraPDF:", find_sumatra() or "NOT FOUND (install it from https://www.sumatrapdfreader.org/)")
        sys.exit(0)
    if "--test-print" in sys.argv:
        _i = sys.argv.index("--test-print")
        _name = sys.argv[_i + 1] if _i + 1 < len(sys.argv) and not sys.argv[_i + 1].startswith("--") else None
        sys.exit(run_test_print(_name, color="--color" in sys.argv))
    if "--install-autostart" in sys.argv:
        install_autostart()
        sys.exit(0)
    if "--uninstall-autostart" in sys.argv:
        uninstall_autostart()
        sys.exit(0)
    run()
