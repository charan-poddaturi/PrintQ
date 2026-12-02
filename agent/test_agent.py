"""
Agent smoke-test: simulates the agent against a live local server.
Run with:
    python test_agent.py

Requires:
  - Server running on localhost:8000
  - A seeded test shop (run seed.py first)
  - API key in config.ini
"""
import configparser
import sys
import time
from pathlib import Path

import requests

CONFIG_FILE = Path(__file__).parent / "config.ini"
cfg = configparser.ConfigParser()
cfg.read(CONFIG_FILE)

SERVER  = cfg["server"]["url"].rstrip("/")
# Allow overriding port for testing
if "--port" in sys.argv:
    idx = sys.argv.index("--port")
    port = sys.argv[idx + 1]
    import re
    SERVER = re.sub(r':\d+$', f':{port}', SERVER)
    if not re.search(r':\d+$', cfg["server"]["url"]):
        SERVER = SERVER.rstrip("/") + f":{port}"
API_KEY = cfg["server"]["api_key"]
HEADERS = {"X-API-Key": API_KEY}

import pypdf
import sqlite3
from agent import (
    ensure_blank_separator_pdf,
    build_whatsapp_url,
    build_sumatra_settings,
    enqueue_sync,
    init_db,
    mark_printed,
    already_printed,
    decode_printer_status_flags,
    get_printer_health,
)

def check(label: str, condition: bool, detail: str = ""):
    icon = "✅" if condition else "❌"
    print(f"  {icon}  {label}" + (f" — {detail}" if detail else ""))
    return condition

def run_tests():
    print("\n=== PrintQ Agent Smoke Test ===\n")
    all_pass = True

    # 1. Heartbeat
    r = requests.post(f"{SERVER}/api/jobs/heartbeat",
                      headers=HEADERS,
                      json={"agent_version": "1.0.0"}, timeout=5)
    all_pass &= check("Heartbeat", r.ok, f"status={r.status_code}")

    # 2. Fetch queued jobs
    r = requests.get(f"{SERVER}/api/jobs", headers=HEADERS,
                     params={"status": "queued"}, timeout=5)
    all_pass &= check("Fetch queued jobs", r.ok, f"status={r.status_code}")
    if r.ok:
        jobs = r.json()
        jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
        check("Jobs list is a list", isinstance(jobs, list), f"count={len(jobs)}")

    # 3. Blank separator PDF valid 1-page A4 with clean xref (0 warnings)
    sep_path = ensure_blank_separator_pdf()
    sep_bytes = sep_path.read_bytes()
    import warnings
    with warnings.catch_warnings(record=True) as w_list:
        warnings.simplefilter("always")
        reader = pypdf.PdfReader(str(sep_path))
        xref_clean = not any("startxref" in str(w.message).lower() for w in w_list)
    all_pass &= check(
        "Blank separator PDF",
        sep_bytes.startswith(b"%PDF") and len(reader.pages) == 1 and xref_clean,
        f"pages={len(reader.pages)}, bytes={len(sep_bytes)}, clean_xref={xref_clean}",
    )

    # 4. Local idempotency & WhatsApp URL helper
    mem = sqlite3.connect(":memory:")
    init_db(mem)
    mark_printed(mem, 999, "ready", 1)
    all_pass &= check("Idempotency skips 'ready' job", already_printed(mem, 999, 1))
    mark_printed(mem, 1000, "collected", 1)
    all_pass &= check("Idempotency skips 'collected' job", already_printed(mem, 1000, 1))
    wa_desktop = build_whatsapp_url(
        {"customer_phone": "9876543210", "customer_name": "Ravi", "token_number": "A-007", "total_price": 24.5},
        use_desktop_scheme=True,
    )
    all_pass &= check(
        "Shop WhatsApp URL builder",
        bool(wa_desktop and "919876543210" in wa_desktop and "A-007" in wa_desktop),
        wa_desktop or "",
    )

    # 5. Hardware fault bitmask decoder & virtual PDF printer health
    faults = decode_printer_status_flags(0x00000010 | 0x00000080)  # PAPER_OUT | OFFLINE
    all_pass &= check(
        "Hardware fault bitmask decoder",
        faults == ["Out of Paper", "Printer Offline"],
        str(faults),
    )
    all_pass &= check(
        "Virtual PDF printer health passes",
        get_printer_health("Microsoft Print to PDF")["ok"] is True,
    )

    # 6. Sumatra settings never emit N-up 'Nx' flag & pending_sync outbox persists cleanly
    s_str = build_sumatra_settings({"sides": "double", "color_mode": "bw", "paper_size": "A4", "pages_per_sheet": 4})
    all_pass &= check(
        "Sumatra settings exclude N-up Nx collision",
        "4x" not in s_str and "duplex" in s_str,
        s_str,
    )
    enqueue_sync(mem, "PATCH", "/api/jobs/999/status", {"status": "ready"})
    queued_sync_cnt = mem.execute("SELECT COUNT(*) FROM pending_sync").fetchone()[0]
    all_pass &= check("pending_sync outbox queues failed PATCH", queued_sync_cnt == 1, f"rows={queued_sync_cnt}")
    try:
        test_r7_sumatra_copies_cli_args()
        all_pass &= check("Windows SumatraPDF copies arg placement", True)
    except Exception as exc:
        all_pass &= check("Windows SumatraPDF copies arg placement", False, str(exc))

    print()
    if all_pass:
        print("All checks passed! Agent can talk to server. ✅")
    else:
        print("Some checks FAILED — fix the issues above. ❌")
        sys.exit(1)


def test_r7_sumatra_copies_cli_args():
    """R7: copies > 1 on Windows must preserve '-print-settings' at cmd[3] and append ',{copies}x' at cmd[4]."""
    from unittest.mock import patch, MagicMock
    import agent as ag

    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        m = MagicMock()
        m.returncode = 0
        m.stderr = ""
        return m

    with (
        patch.object(ag, "IS_WINDOWS", True),
        patch.object(ag, "pick_printer", return_value="Microsoft Print to PDF"),
        patch.object(ag.shutil, "which", return_value="SumatraPDF.exe"),
        patch.object(ag, "get_printer_health", return_value={"ok": True, "faults": []}),
        patch.object(ag, "snapshot_spooler_job_ids", return_value=set()),
        patch.object(ag, "wait_for_spooler_drain", return_value=(True, "ok")),
        patch.object(ag.subprocess, "run", side_effect=fake_run),
    ):
        ok = ag.print_file(
            Path("doc.pdf"),
            {"sides": "double", "color_mode": "color", "paper_size": "A4", "copies": 3},
            3,
        )
    assert ok is True and len(recorded) == 1
    cmd = recorded[0]
    assert cmd[3] == "-print-settings", f"cmd[3] must be '-print-settings', got {cmd}"
    assert ",3x" in cmd[4] and "duplex" in cmd[4], f"cmd[4] must contain settings + ,3x, got {cmd}"


def test_p4_agent_retains_pdf_cache_for_reprints(tmp_path):
    """P4: Agent keeps cached PDFs after job completion so reprints avoid re-download, and prunes files older than TTL."""
    import os, time
    from unittest.mock import patch
    import agent as ag

    conn = sqlite3.connect(":memory:")
    ag.init_db(conn)
    cached_pdf = tmp_path / "job_501_file_77.pdf"
    cached_pdf.write_bytes(b"%PDF-1.4\n%fake\n")

    old_pdf = tmp_path / "job_100_file_1.pdf"
    old_pdf.write_bytes(b"%PDF-1.4\n%stale\n")
    stale_ts = time.time() - (25 * 3600)
    os.utime(old_pdf, (stale_ts, stale_ts))

    fake_job = {
        "id": 501,
        "token_number": "A-501",
        "print_attempt": 1,
        "customer_name": "Cache Test",
        "files": [{"id": 77, "original_filename": "notes.pdf", "options": {"copies": 1}}],
    }

    with (
        patch.object(ag, "CACHE_DIR", tmp_path),
        patch.object(ag, "download_file", return_value=cached_pdf),
        patch.object(ag, "print_file", return_value=True),
        patch.object(ag, "print_separator_page"),
        patch.object(ag, "print_job_ticket"),
        patch.object(ag, "api_patch", return_value=True),
    ):
        ag.process_job(fake_job, conn)

    assert cached_pdf.exists(), "Cached PDF was deleted immediately instead of retained for fast reprints"
    removed = ag.cleanup_pdf_cache(tmp_path, max_age_hours=24)
    assert removed == 1
    assert not old_pdf.exists()
    assert cached_pdf.exists()


if __name__ == "__main__":
    run_tests()
