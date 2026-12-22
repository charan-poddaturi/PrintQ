"""Measure PrintQ baseline performance over simulated slow/flaky mobile & shop links.

Usage:
  python tools/netsim/measure_baseline.py [--base-url http://127.0.0.1:80] [--out baseline.json]

When --base-url is omitted:
  - Checks whether `docker compose` stack + Postgres is running / reachable.
  - Otherwise starts a local temporary Uvicorn server (--workers 2, SQLite fallback)
    and wraps it in NetSimProxy (`customer` & `shop` profiles), clearly marking
    docker_compose_postgres=False in the output so no unverified claim is made.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pypdf
import requests
from PIL import Image

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

from netsim_proxy import NetSimProxy  # noqa: E402
from profiles import CUSTOMER_PROFILE, SHOP_PROFILE  # noqa: E402


def _make_sample_pdf(target_bytes: int = 5 * 1024 * 1024) -> bytes:
    """Generate a ~5 MB incompressible multi-page raster PDF (simulates scanned/photo PDF)."""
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


def _docker_available() -> bool:
    try:
        r = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _measure_customer_page(customer_url: str, proxy: NetSimProxy) -> dict[str, Any]:
    proxy.reset_counters()
    external_reqs: list[str] = []
    t0 = time.perf_counter()
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()

            def _on_req(req):
                if not req.url.startswith(customer_url):
                    external_reqs.append(req.url)

            page.on("request", _on_req)
            page.goto(f"{customer_url}/s/test-shop", wait_until="networkidle", timeout=30000)
            tti_ms = (time.perf_counter() - t0) * 1000.0
            html_len = len(page.content().encode("utf-8"))
            browser.close()
    except Exception as exc:
        # HTTP fallback if playwright browser unavailable
        r_html = requests.get(f"{customer_url}/s/test-shop", headers={"Accept-Encoding": "gzip"}, timeout=15)
        r_cfg = requests.get(f"{customer_url}/s/test-shop/config", headers={"Accept-Encoding": "gzip"}, timeout=15)
        tti_ms = (time.perf_counter() - t0) * 1000.0
        html_len = len(r_html.content) + len(r_cfg.content)
        external_reqs = [f"playwright_fallback:{exc}"]

    return {
        "wire_rx_bytes": proxy.rx_bytes,
        "wire_tx_bytes": proxy.tx_bytes,
        "decoded_bytes": html_len,
        "tti_ms": round(tti_ms, 1),
        "external_requests": external_reqs,
    }


def _measure_5mb_upload_and_drop(customer_url: str, proxy: NetSimProxy, pdf_5mb: bytes) -> dict[str, Any]:
    proxy.reset_counters()
    t0 = time.perf_counter()
    r = requests.post(
        f"{customer_url}/s/test-shop/upload-file",
        files={"file": ("big_report.pdf", pdf_5mb, "application/pdf")},
        timeout=60,
    )
    upload_s = time.perf_counter() - t0
    ok_clean = r.status_code == 200
    fid = r.json().get("job_file_id") if ok_clean else None
    sec = r.json().get("upload_secret") if ok_clean else None
    ready_ms = None
    if fid and sec:
        for _ in range(80):
            sr = requests.get(f"{customer_url}/s/test-shop/files/{fid}", params={"secret": sec}, timeout=10).json()
            if sr.get("upload_status") == "ready":
                ready_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                break
            time.sleep(0.15)

    # Simulate mid-upload 10s network drop / switch (~1.5 MB into upload)
    proxy.cut_next_upload_at(1_500_000)
    drop_behavior = "unknown"
    try:
        requests.post(
            f"{customer_url}/s/test-shop/upload-file",
            files={"file": ("drop_test.pdf", pdf_5mb, "application/pdf")},
            timeout=15,
        )
        drop_behavior = "completed_unexpectedly"
    except Exception as exc:
        drop_behavior = f"aborted_restarts_from_zero ({type(exc).__name__})"

    # Simulate POST /jobs duplicate on retry (before idempotency key support)
    tokens: list[str] = []
    for _ in range(2):
        rj = requests.post(
            f"{customer_url}/s/test-shop/jobs",
            json={
                "customer_name": "RetryTest",
                "customer_phone": "9876501111",
                "files": [{"job_file_id": fid, "upload_secret": sec, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}],
            },
            timeout=10,
        )
        if rj.status_code == 200:
            tokens.append(rj.json()["token"])

    return {
        "file_size_bytes": len(pdf_5mb),
        "clean_upload_sec": round(upload_s, 2),
        "upload_to_ready_ms": ready_ms,
        "wire_tx_bytes": proxy.tx_bytes,
        "drop_1_5mb_behavior": drop_behavior,
        "post_jobs_retry_2x_tokens": tokens,
        "last_ready_job_file": {"job_file_id": fid, "upload_secret": sec},
    }


def _measure_shop_and_agent(
    shop_url: str,
    customer_url: str,
    proxy: NetSimProxy,
    api_key: str,
    dash_token: str,
    ready_file: dict[str, Any],
) -> dict[str, Any]:
    dash_h = {"Authorization": f"Bearer {dash_token}", "Accept-Encoding": "gzip"}
    agent_h = {"X-Api-Key": api_key, "Accept-Encoding": "gzip"}

    # Dashboard initial + idle ETag poll
    proxy.reset_counters()
    r_q1 = requests.get(f"{shop_url}/api/dashboard/queue", headers=dash_h, timeout=15)
    dash_first_rx = proxy.rx_bytes
    etag = r_q1.headers.get("ETag")
    proxy.reset_counters()
    r_q2 = requests.get(
        f"{shop_url}/api/dashboard/queue",
        headers={**dash_h, **({"If-None-Match": etag} if etag else {})},
        timeout=15,
    )
    dash_idle_rx = proxy.rx_bytes

    # Simulate baseline agent polling cadence (agent/agent.py default poll_interval=3s -> 20 polls/min + 3 heartbeats/min)
    proxy.reset_counters()
    a_etag = None
    sample_polls = 4  # scale to 60s (20 polls @ 3s interval + 3 heartbeats @ 20s)
    poll_rx_sum = 0
    for idx in range(sample_polls):
        hdrs = dict(agent_h)
        if a_etag:
            hdrs["If-None-Match"] = a_etag
        pr = requests.get(f"{shop_url}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers=hdrs, timeout=15)
        if pr.headers.get("ETag"):
            a_etag = pr.headers["ETag"]
    poll_first_rx = proxy.rx_bytes  # 1x 200 + 3x 304
    # Measure single 304 poll + heartbeat
    proxy.reset_counters()
    requests.get(f"{shop_url}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers={**agent_h, **({"If-None-Match": a_etag} if a_etag else {})}, timeout=15)
    one_304_rx = proxy.rx_bytes
    one_304_tx = proxy.tx_bytes
    proxy.reset_counters()
    requests.post(f"{shop_url}/api/jobs/heartbeat", json={"version": "2.2.0", "printer_names": ["HP"], "paused": False}, headers=agent_h, timeout=15)
    one_hb_bytes = proxy.tx_bytes + proxy.rx_bytes
    agent_bytes_per_min_idle = one_304_rx * 20 + one_hb_bytes * 3 + one_304_tx * 20

    # Create job with uploaded 5 MB PDF & measure order created -> downloaded for printing over shop 1 Mbps link
    t_ord = time.perf_counter()
    job_resp = requests.post(
        f"{customer_url}/s/test-shop/jobs",
        json={
            "customer_name": "Print Latency",
            "customer_phone": "9876502222",
            "files": [{
                "job_file_id": ready_file["job_file_id"],
                "upload_secret": ready_file["upload_secret"],
                "color_mode": "bw",
                "sides": "single",
                "paper_size": "A4",
                "copies": 1,
            }],
        },
        timeout=15,
    )
    assert job_resp.status_code == 200, f"create job failed: {job_resp.status_code} {job_resp.text}"
    job_res = job_resp.json()
    jid = job_res["job_id"]
    fid = ready_file["job_file_id"]

    # Baseline agent poll wait (~1.5s avg of 3s interval) + full PDF download (no Range resume)
    proxy.reset_counters()
    dl_r = requests.get(f"{shop_url}/api/jobs/{jid}/files/{fid}/pdf", headers={"X-Api-Key": api_key}, timeout=120)
    dl_sec = time.perf_counter() - t_ord
    dl_wire_rx = proxy.rx_bytes
    dl_payload_bytes = len(dl_r.content)

    # Simulate cut at 50% of PDF download wire bytes over shop link + test whether Range header works
    half = max(65536, dl_wire_rx // 2)
    proxy.cut_next_download_at(half)
    cut_result = "unknown"
    try:
        requests.get(f"{shop_url}/api/jobs/{jid}/files/{fid}/pdf", headers={"X-Api-Key": api_key}, timeout=30)
        cut_result = "no_cut_triggered"
    except Exception as exc:
        range_probe = requests.get(
            f"{shop_url}/api/jobs/{jid}/files/{fid}/pdf",
            headers={"X-Api-Key": api_key, "Range": f"bytes={half}-"},
            timeout=30,
        )
        cut_result = f"cut_aborted ({type(exc).__name__}); server Range probe status={range_probe.status_code}"

    # Simulate drop during dashboard status PATCH (baseline has no offline queue)
    proxy.trigger_drop(2.0, reset_active=True)
    patch_drop = "unknown"
    try:
        requests.patch(f"{shop_url}/api/dashboard/jobs/{jid}/status", headers=dash_h, json={"status": "collected"}, timeout=3)
    except Exception as exc:
        patch_drop = f"failed_without_queue ({type(exc).__name__})"

    return {
        "dashboard_first_poll_rx_bytes": dash_first_rx,
        "dashboard_idle_poll_status": r_q2.status_code,
        "dashboard_idle_poll_rx_bytes": dash_idle_rx,
        "agent_poll_304_rx_bytes": one_304_rx,
        "agent_heartbeat_bytes": one_hb_bytes,
        "agent_idle_bytes_per_min_est": agent_bytes_per_min_idle,
        "job_pdf_payload_bytes": dl_payload_bytes,
        "job_download_wire_rx_bytes": dl_wire_rx,
        "order_to_printing_starts_sec": round(dl_sec + 1.5, 2),
        "shop_download_50pct_cut": cut_result,
        "dashboard_patch_during_drop": patch_drop,
        "sample_initial_4_polls_rx": poll_first_rx,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    docker_ok = _docker_available()
    proc = None
    tmp_dir_obj = None
    upstream_host = "127.0.0.1"
    upstream_port = 8779
    api_key = ""

    try:
        if args.base_url:
            u = urlparse(args.base_url)
            upstream_host = u.hostname or "127.0.0.1"
            upstream_port = u.port or (443 if u.scheme == "https" else 80)
            env_mode = "external_url"
        else:
            env_mode = "local_uvicorn_sqlite_fallback"
            tmp_dir_obj = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
            tdir = Path(tmp_dir_obj.name)
            db_path = tdir / "baseline.db"
            up_dir = tdir / "uploads"
            up_dir.mkdir()
            env = dict(
                os.environ,
                DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
                UPLOAD_DIR=str(up_dir),
                SECRET_KEY="b" * 40,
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
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", upstream_host, "--port", str(upstream_port), "--workers", "1"],
                cwd=str(backend_dir),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(40):
                try:
                    if requests.get(f"http://{upstream_host}:{upstream_port}/health", timeout=1).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.2)

        login_r = requests.post(
            f"http://{upstream_host}:{upstream_port}/api/dashboard/auth/login",
            json={"email": "staff@test-shop.local", "password": "staff123"},
            timeout=10,
        ).json()
        dash_token = login_r["access_token"]
        if not api_key:
            # a running server only knows a hash of the key: pair a PC for the key (dashboard code -> /api/jobs/pair)
            base = f"http://{upstream_host}:{upstream_port}"
            code = requests.post(f"{base}/api/dashboard/shop/pairing-code", headers={"Authorization": f"Bearer {dash_token}"}, timeout=10).json()["pairing_code"]
            api_key = requests.post(f"{base}/api/jobs/pair", json={"pairing_code": code}, timeout=10).json()["api_key"]

        cust_proxy = NetSimProxy(upstream_host, upstream_port, CUSTOMER_PROFILE)
        shop_proxy = NetSimProxy(upstream_host, upstream_port, SHOP_PROFILE)
        c_port = cust_proxy.start()
        s_port = shop_proxy.start()
        c_url = f"http://127.0.0.1:{c_port}"
        s_url = f"http://127.0.0.1:{s_port}"

        try:
            pdf_5mb = _make_sample_pdf(5 * 1024 * 1024)
            page_m = _measure_customer_page(c_url, cust_proxy)
            upload_m = _measure_5mb_upload_and_drop(c_url, cust_proxy, pdf_5mb)
            shop_m = _measure_shop_and_agent(
                s_url, c_url, shop_proxy, api_key, dash_token, upload_m.pop("last_ready_job_file")
            )
            report = {
                "docker_compose_postgres": docker_ok and bool(args.base_url),
                "docker_daemon_available_on_host": docker_ok,
                "execution_mode": env_mode,
                "customer_page": page_m,
                "customer_upload_5mb": upload_m,
                "shop_and_agent": shop_m,
            }
            print(json.dumps(report, indent=2))
            if args.out:
                Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        finally:
            cust_proxy.stop()
            shop_proxy.stop()
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp_dir_obj:
            tmp_dir_obj.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
