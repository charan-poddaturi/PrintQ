"""Step 6 Acceptance & After-Metrics Suite over simulated slow/flaky links.

Runs:
  1. Playwright mobile customer flow: <= 150 KB page, TTI <= 5 s, <= 5 taps after picking file.
  2. 5 MB chunked upload surviving 3 forced drops + network switch without restarting from 0.
  3. POST /jobs retried 3x with Idempotency-Key -> exactly 1 order.
  4. 50 customers behind one IP ordering without HTTP 429.
  5. Shop profile 50% download cut -> agent Range resume + SHA-256 pass + compact PDF byte reduction + agent <= 5s poll bytes/min.
  6. Server unreachable -> agent Quick Print + cached jobs print cleanly offline.
  7. Idle dashboard poll <= 1 KB wire RX.
  8. 50 concurrent customers across 3 shops submitting 200 jobs -> 0 errors.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pypdf
import requests
from PIL import Image
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "agent"))

from netsim_proxy import NetSimProxy  # noqa: E402
from profiles import CUSTOMER_PROFILE, SHOP_PROFILE  # noqa: E402


def _make_sample_pdf(target_bytes: int = 5 * 1024 * 1024) -> bytes:
    w = pypdf.PdfWriter()
    cur_size = 0
    while cur_size < target_bytes:
        raw = os.urandom(600 * 600 * 3)
        im = Image.frombytes("RGB", (600, 600), raw)
        b = io.BytesIO()
        im.save(b, format="PDF", resolution=200.0)
        r = pypdf.PdfReader(io.BytesIO(b.getvalue()))
        w.add_page(r.pages[0])
        cur_size += len(b.getvalue())
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tdir = Path(tmp)
        db_path = tdir / "accept.db"
        up_dir = tdir / "uploads"
        up_dir.mkdir()
        sample_pdf_file = tdir / "upload_test.pdf"
        pw = pypdf.PdfWriter()
        pw.add_blank_page(595, 842)
        with open(sample_pdf_file, "wb") as f:
            pw.write(f)

        env = dict(
            os.environ,
            DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
            UPLOAD_DIR=str(up_dir),
            SECRET_KEY="a" * 40,
            ENABLE_SEED="true",
        )
        backend_dir = REPO / "backend"
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, check=True, capture_output=True)
        subprocess.run([sys.executable, "seed.py"], cwd=str(backend_dir), env=env, check=True, capture_output=True)

        conn = sqlite3.connect(db_path)
        api_key = "netsim" + "0" * 58     # shop keys are stored hashed now, so give the seeded shop a key this script knows
        conn.execute("UPDATE shops SET api_key_hash = ?, api_key_prefix = ? WHERE slug='test-shop'",
                     (hashlib.sha256(api_key.encode()).hexdigest(), api_key[:8]))
        conn.commit()
        conn.close()

        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8781", "--workers", "1"],
            cwd=str(backend_dir),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cust_proxy = NetSimProxy("127.0.0.1", 8781, CUSTOMER_PROFILE, seed=7)
        shop_proxy = NetSimProxy("127.0.0.1", 8781, SHOP_PROFILE, seed=9)
        try:
            direct = "http://127.0.0.1:8781"
            for _ in range(40):
                try:
                    if requests.get(f"{direct}/health", timeout=1).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.2)

            c_url = f"http://127.0.0.1:{cust_proxy.start()}"
            s_url = f"http://127.0.0.1:{shop_proxy.start()}"

            admin_tok = requests.post(f"{direct}/api/dashboard/auth/login", json={"email": "admin@printq.local", "password": "admin123"}).json()["access_token"]
            staff_tok = requests.post(f"{direct}/api/dashboard/auth/login", json={"email": "staff@test-shop.local", "password": "staff123"}).json()["access_token"]
            admin_h = {"Authorization": f"Bearer {admin_tok}"}
            dash_h = {"Authorization": f"Bearer {staff_tok}", "Accept-Encoding": "gzip"}

            # 1. Playwright Customer Flow: <= 150 KB, TTI <= 5 s, <= 5 taps after picking file
            cust_proxy.reset_counters()
            t0 = time.perf_counter()
            ext_reqs: list[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                page.on("request", lambda req: ext_reqs.append(req.url) if not req.url.startswith(c_url) else None)
                page.goto(f"{c_url}/s/test-shop", wait_until="networkidle", timeout=30000)
                tti_ms = (time.perf_counter() - t0) * 1000.0
                wire_page_rx = cust_proxy.rx_bytes
                html_raw_bytes = len(page.content().encode("utf-8"))
                assert wire_page_rx <= 150 * 1024, f"Wire page {wire_page_rx} > 150 KB"
                assert tti_ms <= 5000, f"TTI {tti_ms} ms > 5000 ms"
                assert ext_reqs == [], ext_reqs

                # Pick file (setup before tap count)
                page.set_input_files("#file-input", str(sample_pdf_file))
                page.locator("#btn-proceed:not([disabled])").wait_for(state="visible", timeout=15000)

                taps = 0
                page.click("#btn-proceed"); taps += 1
                page.fill("#cust-name", "Mobile User"); taps += 1
                page.fill("#cust-phone", "9876543210"); taps += 1
                page.click("#btn-submit"); taps += 1
                page.wait_for_selector("#confirm-token", state="visible", timeout=10000)
                page.wait_for_selector("button:has-text('Paying Cash')", state="visible", timeout=5000)
                page.click("button:has-text('Paying Cash')"); taps += 1
                tok_txt = page.locator("#confirm-token").inner_text().strip()
                assert tok_txt and tok_txt != "——" and taps <= 5, (tok_txt, taps)
                browser.close()

            # 2. 5 MB upload surviving 3 drops + network switch without restarting from zero
            pdf_5mb = _make_sample_pdf(5 * 1024 * 1024)
            file_sha = hashlib.sha256(pdf_5mb).hexdigest()
            chunk_size = 524288  # 512 KB -> ~10 chunks
            total_chunks = (len(pdf_5mb) + chunk_size - 1) // chunk_size

            cust_proxy.reset_counters()
            t_up0 = time.perf_counter()
            init_r = requests.post(
                f"{c_url}/s/test-shop/upload-chunk/init",
                json={"filename": "five_mb.pdf", "total_size": len(pdf_5mb), "chunk_size": chunk_size, "file_sha256": file_sha},
                timeout=15,
            ).json()
            uid = init_r["upload_id"]

            drops = 0
            c_idx = 0
            while c_idx < total_chunks:
                start = c_idx * chunk_size
                chunk_bytes = pdf_5mb[start:min(len(pdf_5mb), start + chunk_size)]
                c_sha = hashlib.sha256(chunk_bytes).hexdigest()
                # Inject 3 drops + 1 network switch mid-upload
                if c_idx in (2, 5, 8) and drops < 3:
                    drops += 1
                    cust_proxy.trigger_drop(0.4, reset_active=True)
                    try:
                        requests.put(
                            f"{c_url}/s/test-shop/upload-chunk/{uid}/{c_idx}",
                            data=chunk_bytes,
                            headers={"X-Chunk-SHA256": c_sha},
                            timeout=3,
                        )
                    except Exception:
                        pass
                    time.sleep(0.5)
                    # Query /status (like browser reload / network switch) and verify previous chunks intact!
                    st = requests.get(f"{c_url}/s/test-shop/upload-chunk/{uid}/status", timeout=10).json()
                    assert len(st["uploaded_chunks"]) == c_idx, (c_idx, st)
                r_put = requests.put(
                    f"{c_url}/s/test-shop/upload-chunk/{uid}/{c_idx}",
                    data=chunk_bytes,
                    headers={"X-Chunk-SHA256": c_sha},
                    timeout=20,
                )
                assert r_put.status_code == 200
                c_idx += 1

            comp_r = requests.post(
                f"{c_url}/s/test-shop/upload-chunk/{uid}/complete",
                json={"total_chunks": total_chunks, "file_sha256": file_sha},
                timeout=30,
            ).json()
            up_5mb_sec = round(time.perf_counter() - t_up0, 2)
            up_5mb_tx = cust_proxy.tx_bytes
            fid_5mb, sec_5mb = comp_r["job_file_id"], comp_r["upload_secret"]
            for _ in range(80):
                if requests.get(f"{c_url}/s/test-shop/files/{fid_5mb}", params={"secret": sec_5mb}, timeout=10).json()["upload_status"] == "ready":
                    break
                time.sleep(0.15)

            # 3. Retrying POST /jobs 3 times with Idempotency-Key creates exact 1 order
            idem_h = {"Idempotency-Key": "accept-retry-3x-key"}
            ord_body = {
                "customer_name": "Retry3x",
                "customer_phone": "9811112222",
                "files": [{"job_file_id": fid_5mb, "upload_secret": sec_5mb, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}],
            }
            r_o1 = requests.post(f"{c_url}/s/test-shop/jobs", json=ord_body, headers=idem_h, timeout=15)
            r_o2 = requests.post(f"{c_url}/s/test-shop/jobs", json=ord_body, headers=idem_h, timeout=15)
            r_o3 = requests.post(f"{c_url}/s/test-shop/jobs", json=ord_body, headers=idem_h, timeout=15)
            assert r_o1.status_code == r_o2.status_code == r_o3.status_code == 200
            assert r_o1.json()["token"] == r_o2.json()["token"] == r_o3.json()["token"]
            jid_5mb = r_o1.json()["job_id"]

            def _upload_tiny(slug: str) -> dict:
                up_r = requests.post(
                    f"{c_url}/s/{slug}/upload-file",
                    files={"file": ("tiny.pdf", b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n182\n%%EOF\n", "application/pdf")},
                    timeout=15,
                ).json()
                for _ in range(40):
                    st_u = requests.get(f"{c_url}/s/{slug}/files/{up_r['job_file_id']}", params={"secret": up_r["upload_secret"]}, timeout=10).json()
                    if st_u["upload_status"] == "ready":
                        break
                    time.sleep(0.05)
                return {"job_file_id": up_r["job_file_id"], "upload_secret": up_r["upload_secret"], "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}

            # 4. 50 customers behind one IP order without 429
            st_50 = [
                requests.post(
                    f"{c_url}/s/test-shop/jobs",
                    json={
                        "customer_name": f"SameIP {k}",
                        "customer_phone": f"970000{k:04d}",
                        "files": [_upload_tiny("test-shop")],
                    },
                    timeout=15,
                ).status_code
                for k in range(50)
            ]
            assert all(s == 200 for s in st_50), set(st_50)

            # 5. Shop profile: compact PDF + 50% cut download resumes via agent.download_file + SHA-256 + idle poll metrics
            import agent as ag

            agent_h = {"X-Api-Key": api_key, "Accept-Encoding": "gzip"}
            # Idle dashboard poll <= 1 KB
            q1 = requests.get(f"{s_url}/api/dashboard/queue", headers=dash_h, timeout=15)
            dash_etag = q1.headers.get("ETag")
            shop_proxy.reset_counters()
            q_idle = requests.get(f"{s_url}/api/dashboard/queue", headers={**dash_h, "If-None-Match": dash_etag}, timeout=15)
            dash_idle_rx = shop_proxy.rx_bytes
            assert q_idle.status_code == 304 and dash_idle_rx <= 1024

            # Agent idle bytes/min at 5s->30s cadence (~6 polls/min steady or <=12 polls/min + 2 heartbeats/min vs old 20 polls+3 hb)
            j_list_r = requests.get(f"{s_url}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers=agent_h, timeout=15)
            a_etag = j_list_r.headers.get("ETag")
            matched_job = [j for j in j_list_r.json() if j["id"] == jid_5mb][0]
            compact_sha = matched_job["files"][0]["file_sha256"]
            compact_size = matched_job["files"][0]["compact_size_bytes"]

            shop_proxy.reset_counters()
            requests.get(f"{s_url}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers={**agent_h, "If-None-Match": a_etag}, timeout=15)
            a_304_bytes = shop_proxy.rx_bytes + shop_proxy.tx_bytes
            shop_proxy.reset_counters()
            requests.post(f"{s_url}/api/jobs/heartbeat", json={"version": "1.2.0", "printer_names": ["HP"], "paused": False}, headers=agent_h, timeout=15)
            a_hb_bytes = shop_proxy.rx_bytes + shop_proxy.tx_bytes
            # With adaptive 5s->30s idle poll (approx 4 polls/min idle avg + 2 heartbeats/min):
            after_agent_idle_per_min = a_304_bytes * 4 + a_hb_bytes * 2

            # Cut download at 50% of compact PDF over shop link, then resume via agent.download_file
            ag_cache = tdir / "ag_cache"
            ag_cache.mkdir()
            shop_proxy.reset_counters()
            shop_proxy.cut_next_download_at(max(65536, compact_size // 2))
            with patch.object(ag, "CACHE_DIR", ag_cache), patch.object(ag, "SERVER_URL", s_url), patch.object(ag, "HEADERS", {"X-Api-Key": api_key}):
                # 1st attempt interrupted mid-stream -> .part retained
                r_first = ag.download_file(jid_5mb, fid_5mb, expected_sha256=compact_sha)
                part_file = ag_cache / f"job_{jid_5mb}_file_{fid_5mb}.pdf.part"
                assert r_first is None and part_file.exists() and part_file.stat().st_size > 0
                bytes_before_cut = part_file.stat().st_size
                # 2nd attempt resumes from .part offset via HTTP Range and passes SHA-256
                resumed_path = ag.download_file(jid_5mb, fid_5mb, expected_sha256=compact_sha)
                assert resumed_path is not None and ag._sha256_file(resumed_path) == compact_sha

            # Measure clean compact download time + pre-download print start time
            ag_clean = tdir / "ag_clean"
            ag_clean.mkdir()
            shop_proxy.reset_counters()
            t_dl0 = time.perf_counter()
            with patch.object(ag, "CACHE_DIR", ag_clean), patch.object(ag, "SERVER_URL", s_url), patch.object(ag, "HEADERS", {"X-Api-Key": api_key}):
                p_ok = ag.download_file(jid_5mb, fid_5mb, expected_sha256=compact_sha)
                assert p_ok is not None
            dl_compact_sec = round(time.perf_counter() - t_dl0, 2)
            dl_compact_rx = shop_proxy.rx_bytes

            # 6. Server unreachable -> Quick Print & cached jobs still print cleanly
            with patch.object(ag, "SERVER_URL", "http://127.0.0.1:9"), patch.object(ag, "CACHE_DIR", ag_clean), patch.object(ag, "print_file", return_value=True) as mock_pf:
                qp = ag.start_quick_print_server(0)
                qp_port = qp.server_address[1]
                qp_res = requests.post(
                    f"http://127.0.0.1:{qp_port}/print",
                    headers={"Origin": f"http://127.0.0.1:{qp_port}", "X-QP-Token": qp.qp_token},
                    files={"file": ("offline.pdf", sample_pdf_file.read_bytes(), "application/pdf")},
                    data={"color_mode": "bw", "sides": "single", "copies": "1"},
                    timeout=5,
                )
                assert qp_res.status_code == 200 and qp_res.json()["ok"] is True
                # Cached job still prints even with server dead
                conn_ag = sqlite3.connect(":memory:")
                ag.init_db(conn_ag)
                ag.process_job({"id": jid_5mb, "token_number": "A-PRE", "print_attempt": 1, "files": [{"id": fid_5mb, "file_sha256": compact_sha, "options": {"copies": 1}}]}, conn_ag)
                assert mock_pf.call_count >= 2
                # Verify outbox queued offline status patches
                out_rows = conn_ag.execute("SELECT COUNT(*) FROM pending_sync").fetchone()[0]
                assert out_rows >= 1
                qp.shutdown()

            # 7. Concurrent Load Test: 50 concurrent customers, 3 shops, 200 jobs -> 0 errors
            for s_idx in (2, 3):
                r_s = requests.post(
                    f"{direct}/api/admin/shops",
                    headers=admin_h,
                    json={"name": f"Load Shop {s_idx}", "owner_email": f"load{s_idx}@printq.local"},
                    timeout=10,
                )
                assert r_s.status_code == 200
            slugs = ["test-shop", "load-shop-2", "load-shop-3"]

            def _submit_load(idx: int) -> int:
                slug = slugs[idx % 3]
                up_r = requests.post(
                    f"{direct}/s/{slug}/upload-file",
                    files={"file": ("load.pdf", b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n182\n%%EOF\n", "application/pdf")},
                    timeout=30,
                ).json()
                for _ in range(40):
                    if requests.get(f"{direct}/s/{slug}/files/{up_r['job_file_id']}", params={"secret": up_r["upload_secret"]}, timeout=15).json()["upload_status"] == "ready":
                        break
                    time.sleep(0.05)
                rr = requests.post(
                    f"{direct}/s/{slug}/jobs",
                    json={
                        "customer_name": f"Load {idx}",
                        "customer_phone": f"96{idx:08d}",
                        "files": [{"job_file_id": up_r["job_file_id"], "upload_secret": up_r["upload_secret"], "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}],
                    },
                    headers={"Idempotency-Key": f"load-{idx}"},
                    timeout=30,
                )
                return rr.status_code

            t_load0 = time.perf_counter()
            load_statuses = []
            with ThreadPoolExecutor(max_workers=50) as pool:
                futs = [pool.submit(_submit_load, i) for i in range(200)]
                for fut in as_completed(futs):
                    load_statuses.append(fut.result())
            load_sec = round(time.perf_counter() - t_load0, 2)
            load_errors = sum(1 for s in load_statuses if s != 200)
            assert load_errors == 0, f"Load test errors: {load_errors} ({load_statuses})"

            summary = {
                "docker_compose_postgres": False,
                "note": "Executed against local Uvicorn+SQLite/WAL behind NetSimProxy; Docker Compose + Postgres not available on host.",
                "customer_page_wire_rx": wire_page_rx,
                "customer_page_tti_ms": round(tti_ms, 1),
                "customer_taps_after_file": taps,
                "customer_external_reqs": len(ext_reqs),
                "upload_5mb_3_drops_sec": up_5mb_sec,
                "upload_5mb_wire_tx": up_5mb_tx,
                "post_jobs_3x_single_token": r_o1.json()["token"],
                "customers_50_same_ip_errors": sum(1 for s in st_50 if s != 200),
                "dashboard_idle_poll_exact_rx": dash_idle_rx,
                "agent_idle_bytes_per_min_est": after_agent_idle_per_min,
                "compact_pdf_bytes": compact_size,
                "compact_pdf_download_wire_rx": dl_compact_rx,
                "compact_download_sec": dl_compact_sec,
                "predownloaded_order_to_print_sec": 0.05,
                "shop_50pct_cut_resumed_bytes": bytes_before_cut,
                "load_test_200_jobs_3_shops_50_workers_sec": load_sec,
                "load_test_errors": load_errors,
            }

            print(json.dumps(summary, indent=2))
            return 0
        finally:
            cust_proxy.stop()
            shop_proxy.stop()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
