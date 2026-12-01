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

    # 3. Blank separator PDF valid 1-page A4
    sep_path = ensure_blank_separator_pdf()
    sep_bytes = sep_path.read_bytes()
    reader = pypdf.PdfReader(str(sep_path))
    all_pass &= check(
        "Blank separator PDF",
        sep_bytes.startswith(b"%PDF") and len(reader.pages) == 1,
        f"pages={len(reader.pages)}, bytes={len(sep_bytes)}",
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

    print()
    if all_pass:
        print("All checks passed! Agent can talk to server. ✅")
    else:
        print("Some checks FAILED — fix the issues above. ❌")
        sys.exit(1)

if __name__ == "__main__":
    run_tests()
