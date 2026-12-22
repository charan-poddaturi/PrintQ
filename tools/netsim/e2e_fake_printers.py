"""
End-to-end check of the multi-printer flow with the REAL server and the REAL agent code.
Only the operating-system parts are faked (printer list, printer health, the actual printing).

    BACKEND_PYTHON=<python with backend deps> python tools/netsim/e2e_fake_printers.py

Scenario: shop PC has "HP Mono" (B&W), "Epson Colour" (colour) and "Microsoft Print to PDF" (virtual).
  1. printers appear in the dashboard API, the virtual one is switched off
  2. B&W order -> HP Mono, colour order -> Epson Colour, both reach "ready"
  3. Epson runs out of paper -> B&W keeps printing, colour order waits with a reason, then prints once refilled
  4. owner sends one file to a chosen printer ("Print on")
Exit code 0 = all passed.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import re
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pypdf
import requests

REPO = Path(__file__).resolve().parent.parent.parent
BACKEND = REPO / "backend"
AGENT_DIR = REPO / "agent"
PY = os.environ.get("BACKEND_PYTHON", sys.executable)
PORT = int(os.environ.get("PQ_TEST_PORT", "8784"))
BASE = f"http://127.0.0.1:{PORT}"
results: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  -> {detail}" if detail and not ok else ""), flush=True)


def wait_for(fn, timeout=90, every=1.0):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception:
            pass
        time.sleep(every)
    return last


def make_order(color_mode: str, name: str, printer_override_id=None) -> int:
    w = pypdf.PdfWriter(); w.add_blank_page(595, 842)
    buf = io.BytesIO(); w.write(buf)
    up = requests.post(f"{BASE}/s/test-shop/upload-file", files={"file": ("doc.pdf", buf.getvalue(), "application/pdf")}, timeout=20)
    up.raise_for_status()
    jf, sec = up.json()["job_file_id"], up.json()["upload_secret"]
    for _ in range(60):
        st = requests.get(f"{BASE}/s/test-shop/files/{jf}", params={"secret": sec}, timeout=10).json()
        if st["upload_status"] == "ready":
            break
        time.sleep(0.1)
    r = requests.post(f"{BASE}/s/test-shop/jobs", timeout=20, json={
        "customer_name": name, "customer_phone": "9876500003",
        "files": [{"job_file_id": jf, "upload_secret": sec, "color_mode": color_mode, "sides": "single", "paper_size": "A4", "copies": 1}]})
    assert r.status_code == 200, r.text
    return r.json()["job_id"]


WRAPPER = textwrap.dedent('''
    import json, os, sys, threading
    from pathlib import Path
    sys.path.insert(0, {agent_dir!r})
    import agent as ag
    STATE = Path({state!r}); LOG = Path({printlog!r}); LOCK = threading.Lock()
    PRINTERS = [
        {{"name": "HP Mono", "color": False, "a3": False, "duplex": False, "virtual": False}},
        {{"name": "Epson Colour", "color": True, "a3": False, "duplex": False, "virtual": False}},
        {{"name": "Microsoft Print to PDF", "color": None, "a3": None, "duplex": None, "virtual": True}},
    ]
    def faults():
        try: return json.loads(STATE.read_text())
        except Exception: return {{}}
    ag.discover_printer_info = lambda force=False: [dict(p) for p in PRINTERS]
    ag.discover_printers = lambda force=False: [p["name"] for p in PRINTERS]
    ag._discovery_real = True        # pretend the OS scan really worked (the real scan sets this itself)
    def health(name):
        f = faults().get(name)
        return {{"ok": not f, "printer": name, "faults": [f] if f else []}}
    ag.get_printer_health = health
    def fake_print(pdf, opts, copies, printer=None):
        if faults().get(printer):
            return False
        with LOCK, open(LOG, "a") as fh:
            fh.write(json.dumps({{"printer": printer, "file": Path(pdf).name, "color": (opts or {{}}).get("color_mode")}}) + "\\n")
        return True
    ag.print_file = fake_print
    ag.print_separator_page = lambda printer: True
    ag.print_job_ticket = lambda job: None
    ag.notify_owner_whatsapp = lambda job: None
    ag.run()
''')


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        t = Path(tmp)
        db = t / "e2e.db"; (t / "uploads").mkdir()
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{db.as_posix()}", UPLOAD_DIR=str(t / "uploads"),
                   SECRET_KEY="a" * 40, ENABLE_SEED="true")
        subprocess.run([PY, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True, capture_output=True)
        subprocess.run([PY, "seed.py"], cwd=BACKEND, env=env, check=True, capture_output=True)
        conn = sqlite3.connect(db)
        api_key = "netsim" + "0" * 58     # shop keys are stored hashed now, so give the seeded shop a key this script knows
        conn.execute("UPDATE shops SET api_key_hash = ?, api_key_prefix = ? WHERE slug='test-shop'",
                     (hashlib.sha256(api_key.encode()).hexdigest(), api_key[:8]))
        conn.commit()
        conn.close()
        slog = open(t / "server.log", "w")
        server = subprocess.Popen([PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--workers", "1"],
                                  cwd=BACKEND, env=env, stdout=slog, stderr=subprocess.STDOUT)
        agent = None
        try:
            wait_for(lambda: requests.get(f"{BASE}/health", timeout=1).status_code == 200, 20, 0.25)
            tok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "staff@test-shop.local", "password": "staff123"}).json()["access_token"]
            H = {"Authorization": f"Bearer {tok}"}

            state = t / "faults.json"; state.write_text("{}")
            printlog = t / "printed.jsonl"
            (t / "config.ini").write_text(textwrap.dedent(f"""
                [server]
                url = {BASE}
                api_key = {api_key}
                [printers]
                bw = Microsoft Print to PDF
                color = Microsoft Print to PDF
                a3 = Microsoft Print to PDF
                [agent]
                poll_interval = 5
                idle_max_poll = 5
                separator_page = false
                auto_whatsapp = false
                auto_collect_seconds = -1
                quick_print_port = 8799
                cache_dir = {(t / 'cache').as_posix()}
                db_path = {(t / 'agent_state.db').as_posix()}
                log_file = {(t / 'agent.log').as_posix()}
            """))
            wrapper = t / "run_agent.py"
            wrapper.write_text(WRAPPER.format(agent_dir=str(AGENT_DIR), state=str(state), printlog=str(printlog)))
            aenv = dict(os.environ, PRINTQ_CONFIG=str(t / "config.ini"))
            alog = open(t / "agent.out", "w")
            agent = subprocess.Popen([PY, str(wrapper)], cwd=t, env=aenv, stdout=alog, stderr=subprocess.STDOUT)

            def printers():
                return {p["os_name"]: p for p in requests.get(f"{BASE}/api/dashboard/printers", headers=H, timeout=10).json()["printers"]}

            got = wait_for(lambda: len(printers()) >= 3 and printers(), 60)
            check("1a dashboard lists all 3 printers found on the shop PC", bool(got) and set(got) == {"HP Mono", "Epson Colour", "Microsoft Print to PDF"}, str(list(got or {})))
            got = got or {}
            check("1b virtual printer (Print to PDF) is switched off", got.get("Microsoft Print to PDF", {}).get("is_enabled") is False)
            check("1c colour printer detected as colour, mono printer as B&W only",
                  got.get("Epson Colour", {}).get("supports_color") is True and got.get("HP Mono", {}).get("supports_color") is False, str(got))
            check("1d exactly one main printer", sum(1 for p in got.values() if p.get("is_default")) == 1)

            def status_of(j):
                return requests.get(f"{BASE}/api/jobs/{j}", headers={"X-API-Key": api_key}, timeout=10).json()["status"]

            def printed():
                return [json.loads(x) for x in printlog.read_text().splitlines()] if printlog.exists() else []

            j_bw = make_order("bw", "BW One"); j_col = make_order("color", "Colour One")
            ok = wait_for(lambda: status_of(j_bw) in ("ready", "printed", "collected") and status_of(j_col) in ("ready", "printed", "collected"), 90)
            check("2a both orders reach Ready on their own", bool(ok), f"bw={status_of(j_bw)} col={status_of(j_col)}")
            by_file = {x["file"]: x["printer"] for x in printed()}
            bw_prn = [p for f, p in by_file.items() if f.startswith(f"job_{j_bw}_")]
            col_prn = [p for f, p in by_file.items() if f.startswith(f"job_{j_col}_")]
            check("2b B&W order printed on HP Mono", bw_prn == ["HP Mono"], str(by_file))
            check("2c colour order printed on Epson Colour", col_prn == ["Epson Colour"], str(by_file))

            # 3. Epson out of paper
            state.write_text(json.dumps({"Epson Colour": "Out of Paper"}))
            wait_for(lambda: printers()["Epson Colour"]["status"] == "problem", 40)
            j_col2 = make_order("color", "Colour Two"); j_bw2 = make_order("bw", "BW Two")
            ok = wait_for(lambda: status_of(j_bw2) in ("ready", "printed", "collected"), 60)
            check("3a B&W order still prints while the colour printer is out of paper", bool(ok), status_of(j_bw2))
            time.sleep(6)
            check("3b colour order waits (not printed, not failed)", status_of(j_col2) == "queued", status_of(j_col2))
            queue = requests.get(f"{BASE}/api/dashboard/queue", headers=H, timeout=10).json()
            row = next((j for j in queue["jobs"] if j["id"] == j_col2), {})
            check("3c dashboard says why it waits", "Epson Colour" in str(row.get("waiting_reason", "")) , str(row.get("waiting_reason")))
            check("3d dashboard names the faulty printer", "Epson Colour" in str(queue.get("printers_summary", queue)), str(queue.get("printers_summary")))
            state.write_text("{}")
            ok = wait_for(lambda: status_of(j_col2) in ("ready", "printed", "collected"), 60)
            check("3e colour order prints by itself after refill", bool(ok), status_of(j_col2))

            # 4. owner overrides one file to a chosen printer
            hp_id = printers()["HP Mono"]["id"]
            state.write_text(json.dumps({"HP Mono": "Paper Jam"}))      # keep it from printing instantly
            wait_for(lambda: printers()["HP Mono"]["status"] == "problem", 40)
            j_ov = make_order("bw", "Override")
            fid = requests.get(f"{BASE}/api/jobs/{j_ov}", headers={"X-API-Key": api_key}).json()["files"][0]["id"]
            r = requests.patch(f"{BASE}/api/dashboard/jobs/{j_ov}/files/{fid}/printer", headers=H, json={"printer_id": printers()["Epson Colour"]["id"]}, timeout=10)
            check("4a owner can pick 'Print on' for a file", r.status_code == 200, r.text[:200])
            ok = wait_for(lambda: status_of(j_ov) in ("ready", "printed", "collected"), 60)
            on = [x["printer"] for x in printed() if x["file"].startswith(f"job_{j_ov}_")]
            check("4b that file printed on the chosen printer", bool(ok) and on == ["Epson Colour"], f"{on} {status_of(j_ov)}")
            state.write_text("{}")

            copies = sorted(x.name for x in (t / "cache" / "orders").glob("*.pdf")) if (t / "cache" / "orders").exists() else []
            check("4c readable copies named after the customer were saved for every printed order",
                  len(copies) >= 4 and all(re.match(r"^.+_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}_[A-Za-z0-9-]+(_\d+)?\.pdf$", c) for c in copies), str(copies))

            check("5a no traceback in server log", "Traceback" not in (t / "server.log").read_text(errors="ignore"), (t / "server.log").read_text(errors="ignore")[-500:])
            agent_text = (t / "agent.log").read_text(errors="ignore") if (t / "agent.log").exists() else ""
            check("5b no traceback in agent log", "Traceback" not in agent_text and "Traceback" not in (t / "agent.out").read_text(errors="ignore"), agent_text[-500:])
        finally:
            for p in (agent, server):
                if p:
                    p.terminate()
                    try:
                        p.wait(timeout=10)
                    except Exception:
                        p.kill()
            slog.close()
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
