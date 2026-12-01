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
import json
import logging
import os
import platform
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
CONFIG_FILE = BASE_DIR / "config.ini"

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
PRINTERS        = dict(CFG["printers"])          # bw, color, a3
POLL_INTERVAL   = int(CFG["agent"].get("poll_interval", 3))
MAX_BACKOFF     = int(CFG["agent"].get("max_backoff", 60))
SEPARATOR_PAGE      = CFG["agent"].get("separator_page", "true").strip().lower() in ("1", "true", "yes", "on")
AUTO_WHATSAPP       = CFG["agent"].get("auto_whatsapp", "false").strip().lower() in ("1", "true", "yes", "on")
AUTO_COLLECT_SECS   = int(CFG["agent"].get("auto_collect_seconds", 120))
SUMATRA_PATH        = CFG["agent"].get("sumatra_path", "SumatraPDF.exe")
CACHE_DIR       = Path(CFG["agent"].get("cache_dir", "./cache"))
DB_PATH         = Path(CFG["agent"].get("db_path", "./agent_state.db"))
LOG_FILE        = CFG["agent"].get("log_file", "./agent.log")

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
    conn.commit()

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
        cur_status = (res.json() or {}).get("status")
        if cur_status in ("ready", "printed"):
            if api_patch(f"/api/jobs/{job_id}/status", {
                "status": "collected",
                "agent_note": "Auto-collected by PrintQ Agent",
            }):
                conn.execute("UPDATE ready_queue SET collected = 1 WHERE job_id = ?", (job_id,))
                conn.commit()
                log.info("Job id=%d → auto-collected ✓", job_id)
        elif cur_status in ("collected", "cancelled", "failed"):
            conn.execute("UPDATE ready_queue SET collected = 1 WHERE job_id = ?", (job_id,))
            conn.commit()

# ── API helpers ───────────────────────────────────────────────────────────────

HEADERS = {"X-API-Key": API_KEY}

def api_get(path: str, **kwargs) -> Optional[requests.Response]:
    try:
        r = requests.get(f"{SERVER_URL}{path}", headers=HEADERS, timeout=10, **kwargs)
        return r
    except requests.RequestException as e:
        log.warning("GET %s failed: %s", path, e)
        return None

def api_patch(path: str, data: dict) -> bool:
    try:
        r = requests.patch(
            f"{SERVER_URL}{path}", headers=HEADERS,
            json=data, timeout=10
        )
        return r.ok
    except requests.RequestException as e:
        log.warning("PATCH %s failed: %s", path, e)
        return False

def api_post(path: str, data: dict) -> bool:
    try:
        r = requests.post(
            f"{SERVER_URL}{path}", headers=HEADERS,
            json=data, timeout=10
        )
        return r.ok
    except requests.RequestException as e:
        log.warning("POST %s failed: %s", path, e)
        return False

# ── Printer discovery & Heartbeat ─────────────────────────────────────────────

AGENT_VERSION = "1.1.0"
_last_heartbeat = 0.0
_cached_printers: list[str] = []
_last_printer_scan = 0.0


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


def maybe_heartbeat():
    global _last_heartbeat
    now = time.time()
    if now - _last_heartbeat >= 30:
        ok = api_post("/api/jobs/heartbeat", {
            "version": AGENT_VERSION,
            "printer_names": discover_printers(),
        })
        if ok:
            _last_heartbeat = now
            log.debug("Heartbeat sent")

# ── Fetch queued jobs (ETag / 304 aware) ─────────────────────────────────────

_last_jobs_etag: Optional[str] = None
_cached_queued_jobs: list[dict] = []

def fetch_queued_jobs() -> list[dict]:
    global _last_jobs_etag, _cached_queued_jobs
    extra_headers = dict(HEADERS)
    if _last_jobs_etag:
        extra_headers["If-None-Match"] = _last_jobs_etag
    try:
        r = requests.get(
            f"{SERVER_URL}/api/jobs",
            headers=extra_headers,
            params={"status": "queued", "agent_poll": "true"},
            timeout=10,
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
    _cached_queued_jobs = data if isinstance(data, list) else data.get("jobs", [])
    return list(_cached_queued_jobs)

# ── Download PDF ──────────────────────────────────────────────────────────────

def download_file(job_id: int, file_id: int) -> Optional[Path]:
    out_path = CACHE_DIR / f"job_{job_id}_file_{file_id}.pdf"
    if out_path.exists():
        return out_path  # already cached (e.g. retry after crash)
    r = api_get(f"/api/jobs/{job_id}/files/{file_id}/pdf", stream=True)
    if r is None or not r.ok:
        log.error("Failed to download PDF for job %d file %d: %s",
                  job_id, file_id, r.status_code if r else "no response")
        return None
    with open(out_path, "wb") as f:
        for chunk in r.iter_content(chunk_size=65536):
            f.write(chunk)
    log.info("Downloaded job %d file %d -> %s", job_id, file_id, out_path)
    return out_path

# ── Build print settings string ───────────────────────────────────────────────

def build_sumatra_settings(file_opts: dict) -> str:
    """
    Build -print-settings string for SumatraPDF.
    E.g. "duplex,color,paper=A4,2x,odd"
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

    # Pages per sheet
    pps = int(file_opts.get("pages_per_sheet") or 1)
    if pps > 1:
        parts.append(f"{pps}x")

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
    if pps > 1:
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

# ── Print a single file ───────────────────────────────────────────────────────

IS_WINDOWS = platform.system() == "Windows"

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

    page_range = page_range_for_sumatra(
        file_opts.get("page_range"), file_opts.get("page_count", 9999)
    )
    settings_str = build_sumatra_settings(file_opts)
    if page_range:
        settings_str = f"{settings_str},page={page_range}"

    if IS_WINDOWS:
        # Try SumatraPDF first
        sumatra = SUMATRA_PATH if Path(SUMATRA_PATH).exists() else shutil.which("SumatraPDF")
        if sumatra:
            cmd = [
                sumatra,
                "-print-to", printer,
                "-print-settings", settings_str,
                "-silent",
            ]
            if copies > 1:
                # SumatraPDF doesn't have a -copies flag; use print-settings copies=N
                # (some versions support it; fallback: loop)
                cmd[3] = settings_str + f",{copies}x"  # append copies multiplier
            cmd.append(str(pdf_path))
            log.info("SumatraPDF: %s", " ".join(cmd))
            try:
                result = subprocess.run(cmd, timeout=120, capture_output=True, text=True)
                if result.returncode == 0:
                    return True
                log.warning("SumatraPDF exited %d: %s", result.returncode, result.stderr)
            except subprocess.TimeoutExpired:
                log.error("SumatraPDF timed out for %s", pdf_path)
                return False
            except FileNotFoundError:
                log.warning("SumatraPDF not found at %s", sumatra)

        # Fallback: Windows built-in ShellExecute print verb (no settings control)
        log.warning("Falling back to Windows ShellExecute print (no settings control)")
        try:
            import win32api
            win32api.ShellExecute(0, "print", str(pdf_path), None, ".", 0)
            time.sleep(5)  # give shell time
            return True
        except ImportError:
            log.error("pywin32 not installed; cannot print without SumatraPDF")
            return False

    else:
        # Linux / macOS — CUPS lp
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

_BLANK_A4_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>endobj\n"
    b"xref\n0 4\n"
    b"0000000000 65535 f \n"
    b"0000000009 00000 n \n"
    b"0000000052 00000 n \n"
    b"0000000101 00000 n \n"
    b"trailer<</Size 4/Root 1 0 R>>\n"
    b"startxref\n164\n%%EOF\n"
)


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

    # Mark as printing
    api_patch(f"/api/jobs/{job_id}/status", {"status": "printing"})

    printed_count = 0
    failed_count  = 0
    used_printers: set[str] = set()

    for jf in files:
        file_id   = jf["id"]
        file_opts = jf.get("options", {}) or {}
        copies    = int(file_opts.get("copies", 1))
        page_count = jf.get("page_count", 0)
        file_opts["page_count"] = page_count  # pass through for range calc

        pdf_path = download_file(job_id, file_id)
        if pdf_path is None:
            log.error("Skipping file %d — download failed", file_id)
            failed_count += 1
            continue

        ok = print_file(pdf_path, file_opts, copies)
        if ok:
            printed_count += 1
            p_name = pick_printer(file_opts)
            if p_name:
                used_printers.add(p_name)
            log.info("Printed file %d of job %s ✓", file_id, token)
        else:
            failed_count += 1
            log.error("Print FAILED for file %d of job %s", file_id, token)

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

    ok = api_patch(f"/api/jobs/{job_id}/status", {
        "status": new_status,
        "agent_note": f"Agent: {printed_count}/{len(files)} files printed"
    })
    if not ok:
        log.warning("Could not report status for job %s — will retry next poll", token)
    elif new_status == "ready":
        record_ready_job(conn, job_id)
        notify_owner_whatsapp(job)

    # Clean up cached PDF
    for jf in files:
        cached = CACHE_DIR / f"job_{job_id}_file_{jf['id']}.pdf"
        try:
            cached.unlink(missing_ok=True)
        except OSError:
            pass

# ── Main poll loop ────────────────────────────────────────────────────────────

def run():
    log.info("PrintQ Agent starting — server=%s", SERVER_URL)
    if API_KEY == "PASTE_YOUR_API_KEY_HERE":
        log.critical("API key not configured in config.ini. Exiting.")
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    init_db(conn)

    backoff = POLL_INTERVAL
    consecutive_errors = 0

    while True:
        try:
            maybe_heartbeat()
            process_auto_collect(conn)
            jobs = fetch_queued_jobs()
            consecutive_errors = 0
            backoff = POLL_INTERVAL  # reset on success

            # Pick only the single highest-priority unprinted job so mid-queue
            # priority changes take effect immediately before the next print!
            next_job = None
            for job in jobs:
                attempt = int(job.get("print_attempt") or 1)
                if not already_printed(conn, job["id"], attempt):
                    next_job = job
                    break

            if next_job is not None:
                job_id = next_job["id"]
                attempt = int(next_job.get("print_attempt") or 1)
                try:
                    process_job(next_job, conn)
                except Exception as e:
                    log.exception("Unexpected error processing job %d: %s", job_id, e)
                    api_patch(f"/api/jobs/{job_id}/status", {
                        "status": "failed",
                        "agent_note": f"Agent exception: {e}"
                    })
                    mark_printed(conn, job_id, "failed", attempt)
                continue  # re-fetch live priority queue right away

        except Exception as e:
            consecutive_errors += 1
            backoff = min(backoff * 2, MAX_BACKOFF)
            log.warning("Poll error #%d: %s — sleeping %ds", consecutive_errors, e, backoff)

        time.sleep(backoff)

# ── Windows auto-start ────────────────────────────────────────────────────────

def install_autostart():
    """Add agent to Windows startup registry (run as admin not required for HKCU)."""
    if not IS_WINDOWS:
        print("Auto-start only implemented for Windows.")
        return
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0, winreg.KEY_SET_VALUE
        )
        exe_path = Path(sys.executable).resolve()
        if getattr(sys, "frozen", False):
            cmd = f'"{exe_path}"'
        else:
            script_path = Path(__file__).resolve()
            cmd = f'"{exe_path}" "{script_path}"'
        winreg.SetValueEx(key, "PrintQAgent", 0, winreg.REG_SZ, cmd)
        winreg.CloseKey(key)
        print(f"Auto-start registered: {cmd}")
    except Exception as e:
        print(f"Could not register auto-start: {e}")

def uninstall_autostart():
    if not IS_WINDOWS:
        return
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
        "poll_interval": "3",
        "max_backoff": "60",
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
