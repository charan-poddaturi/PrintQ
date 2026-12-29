"""
Agent smoke-test: simulates the agent against a live local server.
Run with:
    python test_agent.py

Requires:
  - Server running on localhost:8000
  - A seeded test shop (run seed.py first)
  - API key in config.ini
"""
import atexit
import configparser
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import requests

AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

CONFIG_FILE = AGENT_DIR / "config.ini"
_TEST_TMP_DIR = None
if "pytest" in sys.modules or not CONFIG_FILE.exists():
    _TEST_TMP_DIR = tempfile.mkdtemp(prefix="varna_agent_test_")
    atexit.register(lambda d=_TEST_TMP_DIR: shutil.rmtree(d, ignore_errors=True))
    _temp_cfg = Path(_TEST_TMP_DIR) / "config.ini"
    _temp_cfg.write_text(
        f"[server]\nurl = http://localhost:8000\napi_key = test-api-key\n\n"
        f"[printers]\nbw = Microsoft Print to PDF\ncolor = Microsoft Print to PDF\na3 = Microsoft Print to PDF\n\n"
        f"[agent]\npoll_interval = 5\nmax_backoff = 60\nseparator_page = true\n"
        f"cache_dir = {Path(_TEST_TMP_DIR) / 'cache'}\n"
        f"db_path = {Path(_TEST_TMP_DIR) / 'agent_state.db'}\n"
        f"log_file = {Path(_TEST_TMP_DIR) / 'agent.log'}\n",
        encoding="utf-8",
    )
    CONFIG_FILE = _temp_cfg
    os.environ["VARNA_CONFIG"] = str(_temp_cfg)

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
    print("\n=== Varna Agent Smoke Test ===\n")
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


def test_2c_agent_range_resume_sha256_predownload_quickprint_and_outbox(tmp_path):
    """2c: Agent resumes .part downloads via HTTP Range, validates SHA-256, polls >=5s with ETag+since, queues offline calls, and serves offline Quick Print."""
    import hashlib
    import http.server
    import threading
    from unittest.mock import patch
    import agent as ag

    assert ag.POLL_INTERVAL >= 5

    # Local stub server supporting Range 206 + X-File-SHA256
    payload = b"%PDF-1.4\n" + (b"0123456789ABCDEF" * 4096)
    digest = hashlib.sha256(payload).hexdigest()
    range_headers_seen = []

    class _RangeHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            rng = self.headers.get("Range")
            range_headers_seen.append(rng)
            if "/files/cutstr/" in self.path and not rng:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                half = payload[: len(payload) // 2]
                self.wfile.write(f"{len(half):x}\r\n".encode("ascii") + half + b"\r\n3e8\r\n")
                self.wfile.flush()
                self.close_connection = True
                return
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
                part = payload[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(payload)-1}/{len(payload)}")
                self.send_header("Content-Length", str(len(part)))
                self.send_header("X-File-SHA256", digest)
                self.end_headers()
                self.wfile.write(part)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-File-SHA256", digest)
                self.end_headers()
                self.wfile.write(payload)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Seed a 50% partial file in tmp_path
        cut = len(payload) // 2
        part_file = tmp_path / "job_900_file_12.pdf.part"
        part_file.write_bytes(payload[:cut])

        with patch.object(ag, "CACHE_DIR", tmp_path), patch.object(ag, "SERVER_URL", f"http://127.0.0.1:{port}"):
            # Mid-stream cut on string file_id preserves .part and returns None cleanly
            assert ag.download_file(900, "cutstr", expected_sha256=digest) is None
            assert (tmp_path / "job_900_file_cutstr.pdf.part").exists()
            resumed_str = ag.download_file(900, "cutstr", expected_sha256=digest)
            assert resumed_str is not None and resumed_str.read_bytes() == payload
            range_headers_seen.clear()

            res_path = ag.download_file(900, 12, expected_sha256=digest)
            assert res_path is not None and res_path.read_bytes() == payload
            assert range_headers_seen == [f"bytes={cut}-"]
            assert not part_file.exists()

            # Pre-download skips already-downloaded file cleanly, and downloads unread ready file
            fake_jobs = [
                {"id": 900, "files": [{"id": 12, "upload_status": "ready", "file_sha256": digest}]},
                {"id": 901, "files": [{"id": 13, "upload_status": "ready", "file_sha256": digest}]},
            ]
            fetched = ag.predownload_queued_jobs(fake_jobs)
            assert fetched == 1 and (tmp_path / "job_901_file_13.pdf").read_bytes() == payload

        # pending_sync extends to heartbeat & status PATCH calls
        conn = sqlite3.connect(":memory:")
        ag.init_db(conn)
        with patch.object(ag, "api_post_response", return_value=None):
            ag.maybe_heartbeat(force=True, pause_reason="Out of Paper", conn=conn)
        with patch.object(ag, "api_patch", return_value=False):
            ag.api_patch_or_queue(conn, "/api/jobs/901/status", {"status": "printing"})
        queued_paths = [r[0] for r in conn.execute("SELECT path FROM pending_sync ORDER BY id").fetchall()]
        assert "/api/jobs/heartbeat" in queued_paths
        assert "/api/jobs/901/status" in queued_paths

        # Offline Quick Print works with zero internet connectivity
        with patch.object(ag, "CACHE_DIR", tmp_path), patch.object(ag, "print_file", return_value=True) as mock_pf:
            qp_srv = ag.start_quick_print_server(0)
            assert qp_srv is not None
            qp_port = qp_srv.server_address[1]
            r_ui = requests.get(f"http://127.0.0.1:{qp_port}/", timeout=5)
            assert r_ui.status_code == 200 and "Quick Print" in r_ui.text
            r_pr = requests.post(
                f"http://127.0.0.1:{qp_port}/print",
                headers={"Origin": f"http://127.0.0.1:{qp_port}", "X-QP-Token": qp_srv.qp_token},
                files={"file": ("walkin.pdf", payload, "application/pdf")},
                data={"color_mode": "bw", "sides": "double", "copies": "2"},
                timeout=5,
            )
            assert r_pr.status_code == 200 and r_pr.json()["ok"] is True
            assert mock_pf.called
            qp_srv.shutdown()
    finally:
        srv.shutdown()


if __name__ == "__main__":
    run_tests()


def test_3_quick_print_host_origin_token_and_limits(tmp_path):
    """Item 3: Quick Print enforces Host, Origin, per-run X-QP-Token, copies 1-500, and 50 MB cap."""
    import re
    from unittest.mock import patch
    import requests
    import agent as ag

    sample_pdf = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"
    with patch.object(ag, "CACHE_DIR", tmp_path), patch.object(ag, "print_file", return_value=True):
        srv = ag.start_quick_print_server(0)
        assert srv is not None
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Invalid Host rejected (DNS rebinding guard)
            r_host = requests.get(f"{base}/", headers={"Host": "evil.attacker.local"}, timeout=5)
            assert r_host.status_code == 403, f"Bad Host got {r_host.status_code}"

            # 2. Extract embedded per-run token from page
            r_ui = requests.get(f"{base}/", timeout=5)
            assert r_ui.status_code == 200
            m = re.search(r'name=["\']qp-token["\']\s+content=["\']([^"\']+)["\']', r_ui.text)
            assert m, "Per-run qp-token meta tag missing from Quick Print HTML"
            qp_tok = m.group(1)

            # 3. Cross-origin POST -> 403
            r_xorig = requests.post(
                f"{base}/print",
                headers={"Origin": "https://evil.example", "X-QP-Token": qp_tok},
                files={"file": ("a.pdf", sample_pdf, "application/pdf")},
                data={"copies": "1"},
                timeout=5,
            )
            assert r_xorig.status_code == 403, f"Cross-origin POST got {r_xorig.status_code}"

            # 4. Missing or wrong X-QP-Token -> 403
            r_notok = requests.post(
                f"{base}/print",
                headers={"Origin": base},
                files={"file": ("a.pdf", sample_pdf, "application/pdf")},
                data={"copies": "1"},
                timeout=5,
            )
            assert r_notok.status_code == 403, f"Missing token got {r_notok.status_code}"

            # 5. copies=100000 -> 400 (capped at 1-500)
            r_copies = requests.post(
                f"{base}/print",
                headers={"Origin": base, "X-QP-Token": qp_tok},
                files={"file": ("a.pdf", sample_pdf, "application/pdf")},
                data={"copies": "100000"},
                timeout=5,
            )
            assert r_copies.status_code == 400, f"copies=100000 got {r_copies.status_code}"

            # 6. >50 MB Content-Length rejected cleanly
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/print")
            conn.putheader("Host", f"127.0.0.1:{port}")
            conn.putheader("Origin", base)
            conn.putheader("X-QP-Token", qp_tok)
            conn.putheader("Content-Type", "multipart/form-data; boundary=x")
            conn.putheader("Content-Length", str(51 * 1024 * 1024))
            conn.endheaders()
            big_resp = conn.getresponse()
            assert big_resp.status in (400, 413), f"51MB Content-Length got {big_resp.status}"
            conn.close()

            # 7. Valid same-origin POST with embedded token succeeds
            r_ok = requests.post(
                f"{base}/print",
                headers={"Origin": base, "X-QP-Token": qp_tok},
                files={"file": ("a.pdf", sample_pdf, "application/pdf")},
                data={"copies": "2"},
                timeout=5,
            )
            assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
        finally:
            srv.shutdown()


def test_1_agent_tests_run_without_repo_config_ini(tmp_path):
    """Item 1: agent/test_agent.py passes in a clean copy with zero gitignored config.ini."""
    import subprocess

    shutil.copy2(AGENT_DIR / "agent.py", tmp_path / "agent.py")
    shutil.copy2(Path(__file__).resolve(), tmp_path / "test_agent.py")
    assert not (tmp_path / "config.ini").exists()

    env = dict(os.environ)
    env.pop("VARNA_CONFIG", None)
    env.pop("PRINTQ_CONFIG", None)
    r = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_agent.py"), "-k", "test_r7_sumatra_copies_cli_args", "-q"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, f"pytest without config.ini failed:\n{r.stdout}\n{r.stderr}"



def test_quick_print_page_uses_the_same_black_and_white_look_as_the_website():
    """The page owners open on the shop PC must match the website: no blue-grey or indigo leftovers."""
    import agent as ag
    html = ag._QUICK_PRINT_HTML.lower()
    for old in ("#4f46e5", "#f8fafc", "#0f172a", "#e2e8f0", "#cbd5e1"):
        assert old not in html, old
    assert "#18181b" in html and "#fafafa" in html
    assert "__qp_token__" in html                       # the page still gets its one-time token
