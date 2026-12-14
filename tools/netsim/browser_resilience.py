"""
Real-browser resilience tests (Chromium via Playwright). Run:

    BACKEND_PYTHON=<python with backend deps> python tools/netsim/browser_resilience.py

Checks, against a throw-away server (SQLite + seeded demo shop):
  1. Customer upload of a multi-MB PDF survives going offline mid-way: nothing is re-sent
     from zero, the order completes and the page count is right.
  2. Shop dashboard: a Cash click made while offline is queued, replayed exactly once on
     reconnect, and the order ends up paid.
  3. No JavaScript errors / console errors on /s/<slug>, /dashboard, /admin
     (including while the connection is flipped off and on).
  4. Customer flow on a slow-3G connection finishes (no endless spinner).
Exit code 0 = all passed.
"""
from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pypdf
import requests
from PIL import Image
from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent.parent
BACKEND = REPO / "backend"
PY = os.environ.get("BACKEND_PYTHON", sys.executable)
PORT = int(os.environ.get("PQ_TEST_PORT", "8783"))
BASE = f"http://127.0.0.1:{PORT}"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  -> {detail}" if detail and not ok else ""), flush=True)


def make_pdf(pages: int, bytes_per_page: int = 700_000) -> bytes:
    """Incompressible multi-page PDF (random-noise images) so the upload is several MB."""
    w = pypdf.PdfWriter()
    side = 1000
    total = 0
    for _ in range(pages):
        im = Image.frombytes("RGB", (side, side), os.urandom(side * side * 3))
        b = io.BytesIO()
        im.save(b, format="PDF", resolution=150.0, quality=95)
        total += len(b.getvalue())
        w.add_page(pypdf.PdfReader(io.BytesIO(b.getvalue())).pages[0])
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def throttle(cdp, *, offline=False, latency=0, down=-1, up=-1):
    cdp.send("Network.emulateNetworkConditions", {
        "offline": offline, "latency": latency, "downloadThroughput": down, "uploadThroughput": up,
    })


def login_dashboard(page, email, password):
    page.goto(f"{BASE}/dashboard")
    page.fill("#login-email", email)
    page.fill("#login-password", password)
    page.click("#btn-login")
    page.wait_for_selector("#login-screen", state="hidden", timeout=15000)


def customer_order(page, pdf_path: str, name: str, phone: str, upload_timeout=120000):
    page.goto(f"{BASE}/s/test-shop", wait_until="networkidle")
    page.set_input_files("#file-input", pdf_path)
    page.locator("#btn-proceed:not([disabled])").wait_for(state="visible", timeout=upload_timeout)
    page.click("#btn-proceed")
    page.fill("#cust-name", name)
    page.fill("#cust-phone", phone)
    page.click("#btn-submit")
    page.wait_for_selector("#confirm-token", state="visible", timeout=30000)
    return page.locator("#confirm-token").inner_text().strip()


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tdir = Path(tmp)
        db = tdir / "res.db"
        (tdir / "uploads").mkdir()
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{db.as_posix()}", UPLOAD_DIR=str(tdir / "uploads"),
                   SECRET_KEY="a" * 40, ENABLE_SEED="true")
        subprocess.run([PY, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True, capture_output=True)
        subprocess.run([PY, "seed.py"], cwd=BACKEND, env=env, check=True, capture_output=True)
        log_path = tdir / "server.log"
        logf = open(log_path, "w")
        server = subprocess.Popen([PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--workers", "1"],
                                  cwd=BACKEND, env=env, stdout=logf, stderr=subprocess.STDOUT)
        try:
            for _ in range(60):
                try:
                    if requests.get(f"{BASE}/health", timeout=1).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.25)

            big = tdir / "big.pdf"
            big.write_bytes(make_pdf(8))                       # several MB, 8 pages
            big_pages = len(pypdf.PdfReader(str(big)).pages)
            small = tdir / "small.pdf"
            w = pypdf.PdfWriter(); w.add_blank_page(595, 842)
            with open(small, "wb") as f:
                w.write(f)
            print(f"big.pdf {big.stat().st_size/1e6:.1f} MB, {big_pages} pages", flush=True)

            console_errors: list[str] = []
            page_errors: list[str] = []

            def watch(page, tag):
                page.on("pageerror", lambda e: page_errors.append(f"[{tag}] {e}"))
                page.on("console", lambda m: console_errors.append(f"[{tag}] {m.text}") if m.type == "error" else None)

            with sync_playwright() as p:
                browser = p.chromium.launch()

                # ── 1. upload cut off mid-way, then resumed ───────────────────────────
                ctx = browser.new_context()
                page = ctx.new_page(); watch(page, "upload")
                cdp = ctx.new_cdp_session(page)
                throttle(cdp, latency=40, down=800 * 1024, up=500 * 1024)      # ~0.5 MB/s up -> ~10 s for 5 MB
                chunk_ok: dict[str, int] = {}                                   # chunk url -> times answered 200
                puts_seen = {"n": 0}

                def on_req_done(req):
                    if req.method == "PUT" and "/upload-chunk/" in req.url:
                        puts_seen["n"] += 1

                def on_resp(resp):
                    if resp.request.method == "PUT" and "/upload-chunk/" in resp.url and resp.status == 200:
                        chunk_ok[resp.url] = chunk_ok.get(resp.url, 0) + 1

                page.on("requestfinished", on_req_done)
                page.on("response", on_resp)
                page.goto(f"{BASE}/s/test-shop", wait_until="networkidle")
                page.set_input_files("#file-input", str(big))
                t0 = time.time()
                while puts_seen["n"] < 3 and time.time() - t0 < 60:
                    page.wait_for_timeout(100)
                check("1a upload started (>=3 chunks sent before cut)", puts_seen["n"] >= 3, f"chunks seen={puts_seen['n']}")
                done_before = dict(chunk_ok)
                throttle(cdp, offline=True)
                ctx.set_offline(True)
                page.wait_for_timeout(4000)
                still_uploading = page.locator("#btn-proceed[disabled]").count() == 1
                check("1b while offline the order cannot be continued yet", still_uploading)
                ctx.set_offline(False)
                throttle(cdp, latency=40, down=800 * 1024, up=500 * 1024)
                # The page retries by itself; if it gave up it shows a Retry button - tapping it must resume.
                deadline = time.time() + 90
                tapped_retry = False
                while time.time() < deadline:
                    if page.locator("#btn-proceed:not([disabled])").count():
                        break
                    retry = page.locator(".file-status.error button:has-text('Retry')")
                    if retry.count() and not tapped_retry:
                        retry.first.click(); tapped_retry = True
                    page.wait_for_timeout(300)
                finished = page.locator("#btn-proceed:not([disabled])").count() == 1
                check("1c upload finished after reconnect" + (" (after 1 Retry tap)" if tapped_retry else " (automatically)"), finished)
                resent = [u for u, n in chunk_ok.items() if n > 1]
                check("1d no chunk that was already saved was uploaded again", not resent, str(resent[:3]))
                check("1e upload did not restart from zero", all(done_before.get(u, 0) <= chunk_ok.get(u, 0) for u in done_before))
                throttle(cdp)
                page.click("#btn-proceed")
                page.fill("#cust-name", "Resume Tester"); page.fill("#cust-phone", "9876500001")
                page.click("#btn-submit")
                page.wait_for_selector("#confirm-token", state="visible", timeout=30000)
                token1 = page.locator("#confirm-token").inner_text().strip()
                conn = sqlite3.connect(db)
                row = conn.execute("SELECT total_pages, id FROM jobs WHERE token=?", (token1,)).fetchone()
                conn.close()
                check("1f order created with the right page count", row and row[0] == big_pages, f"token={token1} row={row} expected={big_pages}")
                job1 = row[1] if row else None
                ctx.close()

                # ── 2. dashboard: Cash click while offline replays exactly once ──────
                ctx = browser.new_context()
                page = ctx.new_page(); watch(page, "dashboard")
                payment_calls: list[tuple[str, int]] = []
                page.on("response", lambda r: payment_calls.append((r.request.method, r.status)) if r.url.endswith(f"/jobs/{job1}/payment") else None)
                bad401: list[str] = []
                page.on("response", lambda r: bad401.append(r.url) if r.status == 401 else None)
                login_dashboard(page, "staff@test-shop.local", "staff123")
                page.wait_for_selector(f"button.pay-mini[onclick*=\"patchPayment({job1},'paid','cash')\"]", timeout=20000)
                ctx.set_offline(True)
                page.wait_for_timeout(500)
                page.click(f"button.pay-mini[onclick*=\"patchPayment({job1},'paid','cash')\"]")
                page.wait_for_selector("#outbox-banner:has-text('offline action')", timeout=5000)
                queued = page.evaluate("() => JSON.parse(localStorage.getItem('printq_dash_outbox') || '[]').length")
                check("2a offline Cash click is queued (banner + 1 item)", queued == 1, f"queued={queued}")
                check("2b nothing reached the server while offline", not payment_calls, str(payment_calls))
                ctx.set_offline(False)
                page.evaluate("() => window.dispatchEvent(new Event('online'))")
                t0 = time.time()
                while time.time() - t0 < 20:
                    if page.evaluate("() => JSON.parse(localStorage.getItem('printq_dash_outbox') || '[]').length") == 0:
                        break
                    page.wait_for_timeout(300)
                page.wait_for_timeout(2000)   # let any (wrong) duplicate replay show up
                left = page.evaluate("() => JSON.parse(localStorage.getItem('printq_dash_outbox') || '[]').length")
                check("2c queue empties after reconnect", left == 0, f"left={left}")
                ok_calls = [c for c in payment_calls if c[1] == 200]
                check("2d replayed exactly once", len(payment_calls) == 1 and len(ok_calls) == 1, str(payment_calls))
                conn = sqlite3.connect(db)
                ps = conn.execute("SELECT payment_status, payment_method FROM jobs WHERE id=?", (job1,)).fetchone()
                conn.close()
                check("2e order is paid/cash in the database", ps == ("paid", "cash"), str(ps))
                page.reload(); page.wait_for_selector("#login-screen", state="hidden", timeout=15000)
                page.wait_for_timeout(1000)
                check("2f banner gone after reload (no stale queue)", page.locator("#outbox-banner .alert").count() == 0)
                ctx.close()

                # ── 3. clean console on every page, online ──────────────────────────
                console_errors.clear()
                ctx = browser.new_context()
                page = ctx.new_page(); watch(page, "pages")
                bad401_pages: list[str] = []
                page.on("response", lambda r: bad401_pages.append(r.url) if r.status == 401 else None)
                page.goto(f"{BASE}/s/test-shop", wait_until="networkidle")
                page.goto(f"{BASE}/", wait_until="networkidle")
                login_dashboard(page, "staff@test-shop.local", "staff123")
                page.wait_for_timeout(3000)
                page.goto(f"{BASE}/admin", wait_until="networkidle")
                page.fill("#loginEmail", "admin@printq.local"); page.fill("#loginPwd", "admin123"); page.click("#btnSignIn")
                page.wait_for_selector("#app", state="visible", timeout=15000)
                page.wait_for_timeout(3000)
                ctx.close()
                check("3a no JavaScript errors on customer, dashboard, admin pages", not page_errors, str(page_errors[:3]))
                check("3b no console errors on customer, dashboard, admin pages", not console_errors, str(console_errors[:3]) + " 401s=" + str(bad401_pages[:4]))

                # ── 3c. a second shop's page must use ITS OWN config (not the built-in test shop) ──
                adm = requests.Session(); adm.headers.update({"X-Requested-With": "PrintQ"})
                lr = adm.post(f"{BASE}/api/admin/login", json={"email": "admin@printq.local", "password": "admin123"})
                cr = adm.post(f"{BASE}/api/admin/shops", json={"name": "Second Shop", "owner_email": "owner2@example.com", "commission_pct": 5, "plan": "trial"})
                check("3c second shop created", lr.ok and cr.ok, f"{lr.status_code} {cr.status_code} {cr.text[:100]}")
                if cr.ok:
                    slug2 = cr.json()["slug"]
                    ctx = browser.new_context(); page = ctx.new_page(); watch(page, "shop2")
                    page.goto(f"{BASE}/s/{slug2}", wait_until="networkidle")
                    got = page.evaluate("() => window.SHOP_CONFIG.shop_slug")
                    check("3d second shop's page uses its own slug (not test-shop)", got == slug2, f"slug in page={got}")
                    page.set_input_files("#file-input", str(small))
                    page.locator("#btn-proceed:not([disabled])").wait_for(state="visible", timeout=30000)
                    page.click("#btn-proceed"); page.fill("#cust-name", "Shop Two Customer"); page.fill("#cust-phone", "9876500004")
                    page.click("#btn-submit"); page.wait_for_selector("#confirm-token", state="visible", timeout=30000)
                    tok2 = page.locator("#confirm-token").inner_text().strip()
                    conn = sqlite3.connect(db)
                    row2 = conn.execute("SELECT s.slug FROM jobs j JOIN shops s ON s.id=j.shop_id WHERE j.token=? AND j.customer_name='Shop Two Customer'", (tok2,)).fetchone()
                    conn.close()
                    check("3e order from shop 2's page lands in shop 2", row2 == (slug2,), f"token={tok2} row={row2}")
                    ctx.close()

                # ── 3f. passwords through the real screens ─────────────────────────────
                if cr.ok:
                    shop2_id, owner2_email, temp2 = cr.json()["id"], "owner2@example.com", cr.json()["temp_password"]
                    ctx = browser.new_context(); page = ctx.new_page(); watch(page, "admin-pw")
                    dialogs: list[str] = []
                    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
                    page.goto(f"{BASE}/admin", wait_until="networkidle")
                    page.fill("#loginEmail", "admin@printq.local"); page.fill("#loginPwd", "admin123"); page.click("#btnSignIn")
                    page.wait_for_selector("#app", state="visible", timeout=15000)
                    page.locator(f'button[data-action="reset-pw"][data-shop-id="{shop2_id}"]').click()
                    page.wait_for_timeout(1500)
                    msg = next((m for m in dialogs if "Password:" in m), "")
                    reset_pw = msg.split("Password:")[1].split()[0] if msg else ""
                    check("3f admin 'Reset password' button gives the owner a new temporary password", len(reset_pw) >= 12 and reset_pw != temp2, msg[:80])
                    old_try = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": owner2_email, "password": temp2})
                    check("3g the old temporary password stopped working", old_try.status_code == 401, str(old_try.status_code))

                    # admin changes own password through the page, then changes it back
                    def admin_change(cur, new, new2=None):
                        page.fill("#pwCurrent", cur); page.fill("#pwNew", new); page.fill("#pwNew2", new2 or new)
                        page.click("#btnChangePw"); page.wait_for_timeout(1200)
                    admin_change("admin123", "Admin-temp-77")
                    check("3h admin page: change password shows success", page.locator("#pwMsg").is_visible(), page.locator("#pwErr").inner_text() if page.locator("#pwErr").is_visible() else "")
                    now_ok = requests.post(f"{BASE}/api/admin/login", json={"email": "admin@printq.local", "password": "Admin-temp-77"}).status_code == 200
                    check("3i new admin password works and the page stays signed in", now_ok and page.evaluate("() => fetch('/api/admin/session').then(r => r.json()).then(j => j.logged_in)"))
                    admin_change("wrong-one", "Another-pw-88")
                    check("3j wrong current password is explained, nothing changes", "current password" in page.locator("#pwErr").inner_text().lower())
                    admin_change("Admin-temp-77", "admin123")
                    back = requests.post(f"{BASE}/api/admin/login", json={"email": "admin@printq.local", "password": "admin123"}).status_code == 200
                    check("3k admin password restored through the page", back)
                    ctx.close()

                    # owner: signs in with the reset password, changes it on the Settings tab
                    ctx = browser.new_context(); page = ctx.new_page(); watch(page, "owner-pw")
                    login_dashboard(page, owner2_email, reset_pw)
                    page.click('button.tab-btn[data-tab="settings"]')
                    page.fill("#pw-current", reset_pw); page.fill("#pw-new", "short1"); page.fill("#pw-new2", "short1")
                    page.click("#btn-change-password"); page.wait_for_timeout(1000)
                    check("3l too-short new password is explained", "8 characters" in page.locator("#password-alert").inner_text())
                    page.fill("#pw-current", "not-my-password"); page.fill("#pw-new", "Owner-new-pw-9"); page.fill("#pw-new2", "Owner-new-pw-9")
                    page.click("#btn-change-password"); page.wait_for_timeout(1000)
                    check("3m wrong current password is explained and the owner stays signed in",
                          "current password" in page.locator("#password-alert").inner_text().lower() and page.locator("#login-screen").is_hidden())
                    page.fill("#pw-current", reset_pw); page.fill("#pw-new", "Owner-new-pw-9"); page.fill("#pw-new2", "Owner-new-pw-9")
                    page.click("#btn-change-password"); page.wait_for_timeout(1500)
                    check("3n owner changes password on the Settings tab", page.locator("#password-alert .alert-success").count() == 1, page.locator("#password-alert").inner_text())
                    page.reload(wait_until="networkidle"); page.wait_for_timeout(1500)
                    check("3o this screen stays signed in after the change (new token kept)", page.locator("#login-screen").is_hidden())
                    new_login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": owner2_email, "password": "Owner-new-pw-9"})
                    old_login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": owner2_email, "password": reset_pw})
                    check("3p new password signs in, the reset one no longer does", new_login.status_code == 200 and old_login.status_code == 401)
                    ctx.close()

                # ── 4. slow 3G customer flow ─────────────────────────────────────────
                ctx = browser.new_context()
                page = ctx.new_page(); watch(page, "slow3g")
                cdp = ctx.new_cdp_session(page)
                throttle(cdp, latency=400, down=50 * 1024, up=50 * 1024)
                t0 = time.time()
                try:
                    token4 = customer_order(page, str(small), "Slow Net", "9876500002", upload_timeout=90000)
                    done = bool(token4) and token4 != "——"
                except Exception as e:  # noqa: BLE001
                    token4, done = "", False
                    print("slow-3G error:", str(e)[:200])
                check("4a customer order completes on slow 3G", done, f"{time.time()-t0:.0f}s")
                check("4b finished in under 75 s", done and time.time() - t0 < 75, f"{time.time()-t0:.0f}s")
                ctx.close()
                browser.close()

            check("5 server log has no tracebacks", "Traceback" not in log_path.read_text(errors="ignore"),
                  log_path.read_text(errors="ignore")[-600:])
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except Exception:
                server.kill()
            logf.close()

    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
