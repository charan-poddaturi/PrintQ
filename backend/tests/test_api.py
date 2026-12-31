"""
Integration tests for Varna API.
Uses a live uvicorn server started in a background thread.
Run: pytest tests/test_api.py -v
"""
import asyncio
import json
import os
import secrets
import shutil
import sys
import threading
import time

import pytest
import requests

# Windows: use SelectorEventLoop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_varna_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

TEST_API_KEY = secrets.token_hex(32)
TEST_WEBHOOK_SECRET = secrets.token_hex(24)
BASE = "http://127.0.0.1:8765"

# ---------------------------------------------------------------------------
# Seed the test DB (file-based so the live server can read it)
# ---------------------------------------------------------------------------
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app.models import Shop, User, PricingRule
from app.auth import hash_password

# The SQLite-only option must not be sent to PostgreSQL (CI runs this whole file on both).
_engine = create_engine(
    os.environ["DATABASE_URL"],
    connect_args={"check_same_thread": False} if os.environ["DATABASE_URL"].startswith("sqlite") else {},
)
_Session = sessionmaker(bind=_engine)


def _restore_test_shop_key():
    """Pairing hands out a fresh key (as it should); put the seeded shop's known key back for the tests that follow."""
    from app import agentkeys
    db = _Session()
    try:
        agentkeys.set_key(db.query(Shop).filter(Shop.slug == "test-shop").one(), TEST_API_KEY)
        db.commit()
    finally:
        db.close()


def _pair(code: str) -> str:
    """What a shop PC does at first start: trade a one-time code for its key."""
    r = requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": code})
    assert r.status_code == 200, r.text
    return r.json()["api_key"]


def _seed():
    Base.metadata.drop_all(bind=_engine)   # fresh schema every run
    Base.metadata.create_all(bind=_engine)
    db = _Session()
    # Wipe existing test data
    db.query(PricingRule).delete()
    db.query(User).delete()
    db.query(Shop).delete()
    db.commit()

    shop = Shop(
        name="Test Print Shop",
        slug="test-shop",
        owner_email="admin@varna.local",
        api_key=TEST_API_KEY,
        webhook_secret=TEST_WEBHOOK_SECRET,
        is_active=True,
        commission_pct=5.0,
    )
    db.add(shop)
    db.flush()
    db.add(User(
        email="admin@varna.local",
        hashed_password=hash_password("admin123"),
        role="admin",
        shop_id=shop.id,
        is_active=True,
    ))
    for cm, si, pr in [("bw","single",1.5),("bw","double",2.5),
                        ("color","single",8.0),("color","double",15.0)]:
        db.add(PricingRule(shop_id=shop.id, color_mode=cm,
                           sides=si, paper_size="A4",
                           price_per_page=pr, is_active=True))
    db.commit()
    db.close()


def _up_pdf(pages: int = 1, slug: str = "test-shop", base: str = BASE, client=None) -> dict:
    """Upload a real blank PDF and return a ready file option payload referencing its server-assigned job_file_id."""
    import io
    import pypdf

    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    for _ in range(max(1, pages)):
        w.add_blank_page(595, 842)
    w.write(buf)
    files_arg = {"file": (f"doc_{pages}p.pdf", buf.getvalue(), "application/pdf")}
    if client is not None:
        up = client.post(f"/s/{slug}/upload-file", files=files_arg)
    else:
        up = requests.post(f"{base}/s/{slug}/upload-file", files=files_arg, timeout=15)
    assert up.status_code == 200, up.text
    jf_id, sec = up.json()["job_file_id"], up.json()["upload_secret"]
    for _ in range(40):
        if client is not None:
            st = client.get(f"/s/{slug}/files/{jf_id}", params={"secret": sec}).json()
        else:
            st = requests.get(f"{base}/s/{slug}/files/{jf_id}", params={"secret": sec}, timeout=10).json()
        if st["upload_status"] == "ready":
            break
        time.sleep(0.08)
    assert st["upload_status"] == "ready", st
    return {
        "job_file_id": jf_id,
        "upload_secret": sec,
        "color_mode": "bw",
        "sides": "single",
        "paper_size": "A4",
        "copies": 1,
    }
# Start uvicorn in a daemon thread
# ---------------------------------------------------------------------------
def _start_server():
    import uvicorn
    from app.main import app
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="error")


@pytest.fixture(scope="session", autouse=True)
def live_server():
    os.makedirs("./test_uploads", exist_ok=True)
    _seed()

    t = threading.Thread(target=_start_server, daemon=True)
    t.start()

    # Wait until server is ready (max 10s)
    for _ in range(40):
        try:
            requests.get(f"{BASE}/health", timeout=1)
            break
        except Exception:
            time.sleep(0.25)

    yield

    # Cleanup
    _engine.dispose()
    for f in ["./test_varna_live.db"]:
        if os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass
    shutil.rmtree("./test_uploads", ignore_errors=True)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_health():
    r = requests.get(f"{BASE}/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_shop_public_404():
    r = requests.get(f"{BASE}/s/nonexistent-xyz/config")
    assert r.status_code == 404


def test_shop_config():
    r = requests.get(f"{BASE}/s/test-shop/config")
    assert r.status_code == 200
    d = r.json()
    assert d["name"] == "Test Print Shop"
    assert "paper_sizes" in d
    assert "binding_options" in d


def test_price_preview_bw_single():
    r = requests.post(f"{BASE}/s/test-shop/price-preview", json={
        "files": [{"page_count":10,"color_mode":"bw","sides":"single",
                   "paper_size":"A4","copies":1,"pages_per_sheet":1}]
    })
    assert r.status_code == 200
    assert r.json()["total_price"] == pytest.approx(15.0)
    assert r.json()["breakdown"][0]["effective_pages"] == 10


def test_price_preview_color():
    r = requests.post(f"{BASE}/s/test-shop/price-preview", json={
        "files": [{"page_count":5,"color_mode":"color","sides":"single",
                   "paper_size":"A4","copies":1,"pages_per_sheet":1}]
    })
    assert r.status_code == 200
    assert r.json()["total_price"] == pytest.approx(40.0)


def test_price_preview_copies():
    r = requests.post(f"{BASE}/s/test-shop/price-preview", json={
        "files": [{"page_count":10,"color_mode":"bw","sides":"single",
                   "paper_size":"A4","copies":3,"pages_per_sheet":1}]
    })
    assert r.status_code == 200
    assert r.json()["total_price"] == pytest.approx(45.0)


def test_price_preview_pages_per_sheet():
    r = requests.post(f"{BASE}/s/test-shop/price-preview", json={
        "files": [{"page_count":10,"color_mode":"bw","sides":"single",
                   "paper_size":"A4","copies":1,"pages_per_sheet":2}]
    })
    assert r.status_code == 200
    assert r.json()["total_price"] == pytest.approx(7.50)
    assert r.json()["breakdown"][0]["effective_pages"] == 5


def test_create_job():
    r = requests.post(f"{BASE}/s/test-shop/jobs", json={
        "customer_name": "Test Customer",
        "customer_phone": "9876543210",
        "payment_method": "counter",
        "files": [_up_pdf(10)],
    })
    assert r.status_code == 200
    d = r.json()
    assert len(d["token"]) > 0
    assert d["total_price"] == pytest.approx(15.0)
    assert d["status"] == "queued"


def test_job_status_after_create():
    # Create job first
    r = requests.post(f"{BASE}/s/test-shop/jobs", json={
        "customer_name": "Status Tester",
        "customer_phone": "9876543211",
        "payment_method": "counter",
        "files": [_up_pdf(5)],
    })
    token = r.json()["token"]
    r2 = requests.get(f"{BASE}/s/test-shop/jobs/{token}/status")
    assert r2.status_code == 200
    d = r2.json()
    assert d["token"] == token
    assert "queue_position" in d


def test_job_status_404():
    r = requests.get(f"{BASE}/s/test-shop/jobs/Z-999/status")
    assert r.status_code == 404


def test_order_tracking_numbers_come_with_the_order_and_the_status():
    """The tracker card shows orders ahead, wait, files and pages, from the first screen onwards."""
    r = requests.post(f"{BASE}/s/test-shop/jobs", json={
        "customer_name": "Tracker Tester",
        "customer_phone": "9876543299",
        "payment_method": "counter",
        "files": [_up_pdf(5), _up_pdf(3)],
    })
    assert r.status_code == 200, r.text
    placed = r.json()
    assert placed["files_count"] == 2 and placed["total_pages"] == 8
    assert placed["estimated_minutes"] == placed["queue_position"] * 5

    st = requests.get(f"{BASE}/s/test-shop/jobs/{placed['token']}/status").json()
    assert st["files_count"] == 2 and st["total_pages"] == 8
    assert st["estimated_minutes"] == st["queue_position"] * 5
    # The status link works with the token alone, so it must not show names, numbers or file names.
    assert not {"customer_name", "customer_phone", "files", "notes"} & set(st)


def test_a_new_order_with_more_files_changes_the_status_etag():
    """The status page polls with If-None-Match, so every number it shows must be part of the ETag."""
    first = requests.post(f"{BASE}/s/test-shop/jobs", json={
        "customer_name": "Etag Tester", "customer_phone": "9876543288",
        "payment_method": "counter", "files": [_up_pdf(2)],
    }).json()
    url = f"{BASE}/s/test-shop/jobs/{first['token']}/status"
    r1 = requests.get(url)
    assert r1.status_code == 200 and r1.headers["ETag"]
    assert requests.get(url, headers={"If-None-Match": r1.headers["ETag"]}).status_code == 304
    # A more urgent order joins: this customer's place in line changes, so the old ETag must stop matching.
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    second = requests.post(f"{BASE}/s/test-shop/jobs", json={
        "customer_name": "Etag Urgent", "customer_phone": "9876543277",
        "payment_method": "counter", "files": [_up_pdf(1)],
    }).json()
    try:
        assert requests.patch(f"{BASE}/api/dashboard/jobs/{second['job_id']}/priority", headers=owner_h, json={"priority": 2}).status_code == 200
        r2 = requests.get(url, headers={"If-None-Match": r1.headers["ETag"]})
        assert r2.status_code == 200 and r2.json()["queue_position"] == r1.json()["queue_position"] + 1
    finally:
        # Leave no Urgent order in the shared test shop: other tests count places in the queue.
        for job in (first, second):
            requests.patch(f"{BASE}/api/dashboard/queue/{job['job_id']}/status", headers=owner_h, json={"status": "cancelled"})


def test_customer_page_has_a_queue_tracker_and_every_line_of_it_is_translated():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend"
    page = (root / "index.html").read_text(encoding="utf-8")
    words = (root / "i18n.js").read_text(encoding="utf-8")
    for el in ('id="queue-card"', 'id="queue-dots"', 'id="order-details"'):
        assert el in page, el
    # Everything the tracker can say must have Telugu and Hindi, or those customers see English only.
    for text in (
        "orders ahead of you", "order ahead of you", "You are next",
        "Your print starts as soon as the printer is free.", "Printing now",
        "Your pages are coming out of the printer.", "Ready to collect",
        "Show your token at the counter to collect.", "Order collected",
        "Thank you for printing with us.", "Order cancelled", "Something went wrong",
        "Please ask at the shop counter.", "Your place", "Estimated wait", "Under 5 min",
        "Placed at", "Order details", "Files", "Pages", "Total",
    ):
        assert f"'{text}':" in words, text
        assert text in page, text
    for pattern in ("About (\\d+) min", "About (\\d+) hr (\\d+) min", "About (\\d+) hr"):
        assert pattern in words, pattern


def test_heartbeat_no_key():
    r = requests.post(f"{BASE}/api/jobs/heartbeat",
                      json={"printer_names": []})
    assert r.status_code in (401, 422)


def test_heartbeat_bad_key():
    r = requests.post(f"{BASE}/api/jobs/heartbeat",
                      json={"printer_names": []},
                      headers={"X-Api-Key": "bad-key"})
    assert r.status_code == 401


def test_heartbeat_valid():
    r = requests.post(f"{BASE}/api/jobs/heartbeat",
                      json={"version": "1.0.0",
                            "printer_names": ["Microsoft Print to PDF"]},
                      headers={"X-Api-Key": TEST_API_KEY})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "pending_jobs" in r.json()


def test_jobs_list_no_key():
    r = requests.get(f"{BASE}/api/jobs")
    assert r.status_code in (401, 422)


def test_jobs_list_valid():
    r = requests.get(f"{BASE}/api/jobs",
                     headers={"X-Api-Key": TEST_API_KEY})
    assert r.status_code == 200
    assert isinstance(r.json(), list)


def test_full_upload_price_job_agent_dashboard_qr_flow():
    # 1. Create a tiny valid PNG via Pillow in memory and upload it
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), color="white").save(buf, format="PNG")
    buf.seek(0)

    up = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("sample.png", buf, "image/png")},
    )
    assert up.status_code == 200
    jf_id = up.json()["job_file_id"]
    jf_sec = up.json()["upload_secret"]

    # 2. Poll file processing until ready (background task converts PNG -> 1-page PDF)
    file_info = None
    for _ in range(20):
        st = requests.get(f"{BASE}/s/test-shop/files/{jf_id}", params={"secret": jf_sec})
        assert st.status_code == 200
        file_info = st.json()
        if file_info["upload_status"] == "ready":
            break
        time.sleep(0.25)
    assert file_info["upload_status"] == "ready"
    assert file_info["page_count"] == 1

    # 3. Price preview using job_file_id (color double A4 -> Rs.15)
    prev = requests.post(
        f"{BASE}/s/test-shop/price-preview",
        json={"files": [{"job_file_id": jf_id, "upload_secret": jf_sec, "color_mode": "color", "sides": "double", "paper_size": "A4", "copies": 2}]},
    )
    assert prev.status_code == 200
    assert prev.json()["total_price"] == pytest.approx(30.0)

    # 4. Submit order directly (counter checkout — goes straight to queued)
    created = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "E2E User",
            "customer_phone": "9988776655",
            "payment_method": "counter",
            "files": [{"job_file_id": jf_id, "upload_secret": jf_sec, "color_mode": "color", "sides": "double", "paper_size": "A4", "copies": 2}],
        },
    )
    assert created.status_code == 200
    c_data = created.json()
    assert c_data["status"] == "queued"
    assert c_data["total_price"] == pytest.approx(30.0)

    # 5. Agent sees queued job with token_number & nested options and downloads PDF
    agent_jobs = requests.get(f"{BASE}/api/jobs", params={"status": "queued"}, headers={"X-Api-Key": TEST_API_KEY})
    assert agent_jobs.status_code == 200
    matched = [j for j in agent_jobs.json() if j["id"] == c_data["job_id"]]
    assert len(matched) == 1
    assert matched[0]["token_number"] == c_data["token"]
    assert matched[0]["files"][0]["options"]["color_mode"] == "color"
    assert matched[0]["files"][0]["options"]["copies"] == 2

    pdf_res = requests.get(
        f"{BASE}/api/jobs/{c_data['job_id']}/files/{jf_id}/pdf",
        headers={"X-Api-Key": TEST_API_KEY},
    )
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b"%PDF")

    # 6. Dashboard staff/admin login -> queue, status update to ready, settings, QR
    login = requests.post(
        f"{BASE}/api/dashboard/auth/login",
        json={"email": "admin@varna.local", "password": "admin123"},
    )
    assert login.status_code == 200
    dash_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert login.json()["shop_name"] == "Test Print Shop"

    q_res = requests.get(f"{BASE}/api/dashboard/queue", headers=dash_h)
    assert q_res.status_code == 200
    assert all(j["customer_name"] != "__upload__" for j in q_res.json()["jobs"])

    st_res = requests.patch(
        f"{BASE}/api/dashboard/jobs/{c_data['job_id']}/status",
        headers=dash_h,
        json={"status": "ready"},
    )
    assert st_res.status_code == 200
    assert st_res.json()["status"] == "ready"

    qr_data = requests.get(f"{BASE}/api/dashboard/shop/qr-data", headers=dash_h)
    assert qr_data.status_code == 200
    assert qr_data.json()["qr_image_url"] == "/api/shop/test-shop/qr.png"

    qr_png = requests.get(f"{BASE}/api/shop/test-shop/qr.png")
    assert qr_png.status_code == 200
    assert qr_png.content.startswith(b"\x89PNG")

    # 7. Public /uploads mount must be disabled; thumbnails require signature; dashboard PDF requires JWT
    pub_up = requests.get(f"{BASE}/uploads/does-not-matter.pdf")
    assert pub_up.status_code == 404

    sig_thumb = requests.get(f"{BASE}{file_info['thumbnail_url']}")
    assert sig_thumb.status_code == 200
    assert sig_thumb.content.startswith(b"\x89PNG")

    bad_thumb = requests.get(f"{BASE}/s/test-shop/files/{jf_id}/thumbnail?sig=bad&exp=9999999999")
    assert bad_thumb.status_code == 403

    dash_pdf = requests.get(f"{BASE}/api/dashboard/jobs/{c_data['job_id']}/files/{jf_id}/pdf", headers=dash_h)
    assert dash_pdf.status_code == 200
    assert dash_pdf.content.startswith(b"%PDF")

    # 8. Server-authoritative page count: client spoofing page_count=1 still charges real 1p,
    #    and client cannot spoof smaller price when job_file_id has detected pages
    spoof = requests.post(
        f"{BASE}/s/test-shop/price-preview",
        json={"files": [{"job_file_id": jf_id, "upload_secret": jf_sec, "page_count": 999, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}]},
    )
    assert spoof.status_code == 200
    assert spoof.json()["total_price"] == pytest.approx(1.5)

    # 9. Reprint before collection keeps commission 0 until collected, then records collected commission
    comm_before_collect = requests.get(f"{BASE}/api/dashboard/commission", headers=dash_h)
    assert comm_before_collect.status_code == 200
    assert all(e["job_id"] != c_data["job_id"] for e in comm_before_collect.json()["entries"])

    reprint = requests.post(f"{BASE}/api/dashboard/jobs/{c_data['job_id']}/reprint", headers=dash_h)
    assert reprint.status_code == 200
    assert reprint.json()["print_attempt"] == 2
    assert reprint.json()["status"] == "queued"

    collect_res = requests.patch(
        f"{BASE}/api/dashboard/jobs/{c_data['job_id']}/status",
        headers=dash_h,
        json={"status": "collected"},
    )
    assert collect_res.status_code == 200
    comm = requests.get(f"{BASE}/api/dashboard/commission", headers=dash_h)
    assert comm.status_code == 200
    assert comm.json()["total_gross"] >= 30.0
    assert comm.json()["net_payout"] == pytest.approx(comm.json()["total_gross"] - comm.json()["total_commission"], abs=0.02)

    # Toggle auto_print off -> agent_poll only returns manual_print_approved jobs
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=dash_h, json={"auto_print": False})
    unapproved = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Manual Gate",
            "customer_phone": "9000011111",
            "payment_method": "counter",
            "files": [_up_pdf(2)],
        },
    ).json()
    polled = requests.get(f"{BASE}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers={"X-Api-Key": TEST_API_KEY}).json()
    assert all(j["id"] != unapproved["job_id"] for j in polled)

    requests.post(f"{BASE}/api/dashboard/jobs/{unapproved['job_id']}/print", headers=dash_h)
    polled2 = requests.get(f"{BASE}/api/jobs", params={"status": "queued", "agent_poll": "true"}, headers={"X-Api-Key": TEST_API_KEY}).json()
    assert any(j["id"] == unapproved["job_id"] for j in polled2)
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=dash_h, json={"auto_print": True})


def test_zip_chunked_upload_closed_shop_and_admin_autoseed():
    import io, zipfile
    from PIL import Image

    # 1. ZIP with 2 PNG images uploaded via chunked upload API -> merged into 2-page PDF
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        for name in ["a.png", "b.png"]:
            ibuf = io.BytesIO()
            Image.new("RGB", (50, 50), color="red").save(ibuf, format="PNG")
            zf.writestr(name, ibuf.getvalue())
    zip_bytes = zbuf.getvalue()

    init_r = requests.post(
        f"{BASE}/s/test-shop/upload-chunk/init",
        json={"filename": "bundle.zip", "total_size": len(zip_bytes)},
    )
    assert init_r.status_code == 200
    uid = init_r.json()["upload_id"]

    mid = max(1, len(zip_bytes) // 2)
    assert requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/0", data=zip_bytes[:mid]).status_code == 200
    assert requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/1", data=zip_bytes[mid:]).status_code == 200

    comp_r = requests.post(f"{BASE}/s/test-shop/upload-chunk/{uid}/complete", json={"total_chunks": 2})
    assert comp_r.status_code == 200
    zip_jf_id = comp_r.json()["job_file_id"]
    zip_jf_sec = comp_r.json()["upload_secret"]

    for _ in range(25):
        st = requests.get(f"{BASE}/s/test-shop/files/{zip_jf_id}", params={"secret": zip_jf_sec}).json()
        if st["upload_status"] == "ready":
            break
        time.sleep(0.25)
    assert st["upload_status"] == "ready"
    assert st["page_count"] == 2

    # 2. Admin create_shop auto-seeds default pricing and accepts negotiated commission_pct & plan
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    admin_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    new_shop = requests.post(
        f"{BASE}/api/admin/shops",
        headers=admin_h,
        json={"name": "Fresh Xerox", "owner_email": "fresh@varna.local", "commission_pct": 3.5, "plan": "pro"},
    )
    assert new_shop.status_code == 200
    assert new_shop.json()["commission_pct"] == pytest.approx(3.5)
    assert new_shop.json()["plan"] == "pro"
    new_shop_id = new_shop.json()["id"]

    # Negotiate commission down via PATCH /api/admin/shops/{id}
    patch_comm = requests.patch(
        f"{BASE}/api/admin/shops/{new_shop_id}",
        headers=admin_h,
        json={"commission_pct": 2.75, "plan": "basic"},
    )
    assert patch_comm.status_code == 200
    assert patch_comm.json()["commission_pct"] == pytest.approx(2.75)
    assert patch_comm.json()["plan"] == "basic"

    prev_new = requests.post(
        f"{BASE}/s/fresh-xerox/price-preview",
        json={"files": [{"page_count": 4, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}]},
    )
    assert prev_new.status_code == 200
    assert prev_new.json()["total_price"] == pytest.approx(6.0)

    # 3. Shop owner min_order setting clamps small orders cleanly
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=admin_h, json={"min_order": 20.0})
    cfg_min = requests.get(f"{BASE}/s/test-shop/config").json()
    assert cfg_min["min_order"] == pytest.approx(20.0)
    prev_min = requests.post(
        f"{BASE}/s/test-shop/price-preview",
        json={"files": [{"page_count": 1, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}]},
    )
    assert prev_min.status_code == 200
    assert prev_min.json()["total_price"] == pytest.approx(20.0)
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=admin_h, json={"min_order": 0.0})

    # 4. Closed shop rejects orders (403)
    f_closed = _up_pdf(1)
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=admin_h, json={"open": False})
    closed_job = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Late User",
            "customer_phone": "9111122222",
            "payment_method": "counter",
            "files": [f_closed],
        },
    )
    assert closed_job.status_code == 403
    requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=admin_h, json={"open": True})

    # 5. Portal separation:
    #    - Root "/" serves the public start page (open a shop, shop sign in)
    #    - Consumer /my-orders requires matching token + phone (wrong phone returns empty)
    #    - New shop owner can login to /dashboard (gets their own shop_id), CANNOT access /admin (403)
    #    - Shop A cannot see Shop B's jobs
    root_res = requests.get(f"{BASE}/")
    assert root_res.status_code == 200
    assert 'href="/dashboard"' in root_res.text and 'href="/join"' in root_res.text

    test_job = requests.post(
        f"{BASE}/s/fresh-xerox/jobs",
        json={
            "customer_name": "Alice Consumer",
            "customer_phone": "9812345678",
            "payment_method": "counter",
            "files": [_up_pdf(2, slug="fresh-xerox")],
        },
    ).json()

    my_ok = requests.post(
        f"{BASE}/s/fresh-xerox/my-orders",
        json={"orders": [{"token": test_job["token"], "phone": "9812345678"}]},
    )
    assert my_ok.status_code == 200
    assert len(my_ok.json()["orders"]) == 1

    my_wrong_phone = requests.post(
        f"{BASE}/s/fresh-xerox/my-orders",
        json={"orders": [{"token": test_job["token"], "phone": "9999999999"}]},
    )
    assert my_wrong_phone.status_code == 200
    assert my_wrong_phone.json()["orders"] == []

    fresh_login = requests.post(
        f"{BASE}/api/dashboard/auth/login",
        json={"email": "fresh@varna.local", "password": new_shop.json()["temp_password"]},
    )
    assert fresh_login.status_code == 200
    fresh_data = fresh_login.json()
    assert fresh_data["role"] == "owner"
    assert fresh_data["shop_slug"] == "fresh-xerox"
    fresh_h = {"Authorization": f"Bearer {fresh_data['access_token']}"}

    # Fresh owner sees ONLY Fresh Xerox jobs, NOT test-shop jobs, and is blocked from /admin
    fresh_q = requests.get(f"{BASE}/api/dashboard/queue", headers=fresh_h).json()
    assert all(j["customer_name"] == "Alice Consumer" for j in fresh_q["jobs"])
    assert requests.get(f"{BASE}/api/admin/shops", headers=fresh_h).status_code == 403

    # 6. Network-info and tunnel X-Forwarded-Host QR URL resolution
    net = requests.get(f"{BASE}/api/network-info")
    assert net.status_code == 200
    assert "effective_url" in net.json()

    qr_tunnel = requests.get(
        f"{BASE}/api/dashboard/shop/qr-data",
        headers={**admin_h, "X-Forwarded-Host": "demo-shop.trycloudflare.com", "X-Forwarded-Proto": "https"},
    )
    assert qr_tunnel.status_code == 200
    assert qr_tunnel.json()["url"] == "https://demo-shop.trycloudflare.com/s/test-shop"

    # 7. ETag / 304 Not Modified on agent polling + GZip compression on large HTML
    r_etag = requests.get(f"{BASE}/api/jobs", headers={"X-Api-Key": TEST_API_KEY})
    assert r_etag.status_code == 200
    etag = r_etag.headers.get("ETag")
    assert etag
    r_304 = requests.get(f"{BASE}/api/jobs", headers={"X-Api-Key": TEST_API_KEY, "If-None-Match": etag})
    assert r_304.status_code == 304

    r_gz = requests.get(f"{BASE}/", headers={"Accept-Encoding": "gzip"})
    assert r_gz.status_code == 200
    assert r_gz.headers.get("Content-Encoding") == "gzip"

    # 9. Admin monthly commission settlement marks pending collected entries as settled
    assert requests.patch(
        f"{BASE}/api/dashboard/jobs/{test_job['job_id']}/status",
        headers=fresh_h,
        json={"status": "collected"},
    ).status_code == 200
    settle_res = requests.post(f"{BASE}/api/admin/shops/{new_shop_id}/settle-commission", headers=admin_h)
    assert settle_res.status_code == 200
    assert settle_res.json()["ok"] is True
    assert settle_res.json()["settled_amount"] > 0

    comm_after = requests.get(f"{BASE}/api/admin/commission", headers=admin_h).json()
    fresh_comm = [s for s in comm_after["per_shop"] if s["shop_id"] == new_shop_id][0]
    assert fresh_comm["pending"] == pytest.approx(0.0)
    assert fresh_comm["settled"] == pytest.approx(settle_res.json()["settled_amount"])

    # 8. Upload .txt, .docx, and .pptx documents and verify conversion -> ready PDF
    # .txt upload
    r_txt = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("notes.txt", b"Hello Varna\nLine 2\nLine 3", "text/plain")},
    )
    assert r_txt.status_code == 200
    txt_id, txt_sec = r_txt.json()["job_file_id"], r_txt.json()["upload_secret"]

    # Valid .docx built via python-docx (compatible with both LibreOffice and fallback)
    docx_bytes = _make_minimal_docx_bytes(["Varna Sample Word Document", "Second line of sample assignment"])
    r_docx = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("assignment.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r_docx.status_code == 200
    docx_id, docx_sec = r_docx.json()["job_file_id"], r_docx.json()["upload_secret"]

    # Valid .pptx built via python-pptx (compatible with both LibreOffice and fallback)
    pptx_bytes = _make_minimal_pptx_bytes(["Varna Slide 1"])
    r_pptx = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("deck.pptx", pptx_bytes, "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
    )
    assert r_pptx.status_code == 200
    pptx_id, pptx_sec = r_pptx.json()["job_file_id"], r_pptx.json()["upload_secret"]

    for doc_id, doc_sec in ((txt_id, txt_sec), (docx_id, docx_sec), (pptx_id, pptx_sec)):
        info = None
        for _ in range(30):
            res = requests.get(f"{BASE}/s/test-shop/files/{doc_id}", params={"secret": doc_sec})
            assert res.status_code == 200
            info = res.json()
            if info["upload_status"] == "ready":
                break
            time.sleep(0.25)
        assert info["upload_status"] == "ready"
        assert info["page_count"] >= 1


def test_priority_queue_ordering():
    """Owner sets Urgent (2) / Medium (1) / Normal (0) priority and queue + ETA update immediately."""
    # Login as owner of test-shop (admin user in seed belongs to shop_id=1)
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert login.status_code == 200
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def place(name):
        r = requests.post(
            f"{BASE}/s/test-shop/jobs",
            json={
                "customer_name": name,
                "customer_phone": "9000011111",
                "payment_method": "counter",
                "files": [_up_pdf(1)],
            },
        )
        assert r.status_code == 200
        return r.json()

    j_norm = place("Normal Customer")
    j_med = place("Medium Customer")
    j_urg = place("Urgent Customer")

    # Ensure ETag before priority change
    r_before = requests.get(f"{BASE}/api/jobs?status=queued", headers={"X-Api-Key": TEST_API_KEY})
    assert r_before.status_code == 200
    etag_before = r_before.headers.get("ETag")

    # Invalid priority returns 422
    assert requests.patch(
        f"{BASE}/api/dashboard/jobs/{j_urg['job_id']}/priority",
        headers=owner_h,
        json={"priority": 9},
    ).status_code == 422

    # Set Medium=1, Urgent=2
    r_m = requests.patch(f"{BASE}/api/dashboard/jobs/{j_med['job_id']}/priority", headers=owner_h, json={"priority": 1})
    assert r_m.status_code == 200 and r_m.json()["priority"] == 1
    r_u = requests.patch(f"{BASE}/api/dashboard/jobs/{j_urg['job_id']}/priority", headers=owner_h, json={"priority": 2})
    assert r_u.status_code == 200 and r_u.json()["priority"] == 2

    # Agent queued endpoint orders Urgent -> Medium -> Normal, and ETag changed
    r_after = requests.get(
        f"{BASE}/api/jobs?status=queued",
        headers={"X-Api-Key": TEST_API_KEY, "If-None-Match": etag_before},
    )
    assert r_after.status_code == 200
    names_in_order = [j["customer_name"] for j in r_after.json() if j["customer_name"] in {"Normal Customer", "Medium Customer", "Urgent Customer"}]
    assert names_in_order == ["Urgent Customer", "Medium Customer", "Normal Customer"]

    # Consumer status for Urgent Customer shows priority=2 and queue_position=0 among queued jobs
    st_u = requests.get(f"{BASE}/s/test-shop/jobs/{j_urg['token']}/status").json()
    assert st_u["priority"] == 2
    assert st_u["queue_position"] == 0
    st_m = requests.get(f"{BASE}/s/test-shop/jobs/{j_med['token']}/status").json()
    assert st_m["priority"] == 1
    assert st_m["queue_position"] >= 1
    st_n = requests.get(f"{BASE}/s/test-shop/jobs/{j_norm['token']}/status").json()
    assert st_n["queue_position"] > st_m["queue_position"]

    # Default priority check: newly created job always starts at Normal (0)
    j_mid = place("MidQueue Customer")
    assert requests.get(f"{BASE}/s/test-shop/jobs/{j_mid['token']}/status").json()["priority"] == 0

    # First urgent job starts printing; bump j_mid in the middle of the queue to Urgent (2)
    agent_h = {"X-Api-Key": TEST_API_KEY}
    assert requests.patch(f"{BASE}/api/jobs/{j_urg['job_id']}/status", headers=agent_h, json={"status": "printing"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j_mid['job_id']}/priority", headers=owner_h, json={"priority": 2}).status_code == 200

    # j_mid jumps immediately to the front of remaining queued jobs
    q_mid = [j["customer_name"] for j in requests.get(f"{BASE}/api/jobs?status=queued", headers=agent_h).json()]
    assert q_mid[0] == "MidQueue Customer"

    # Full automatic agent lifecycle: printing -> ready -> collected
    assert requests.patch(f"{BASE}/api/jobs/{j_urg['job_id']}/status", headers=agent_h, json={"status": "ready"}).status_code == 200
    assert requests.get(f"{BASE}/s/test-shop/jobs/{j_urg['token']}/status").json()["status"] == "ready"
    assert requests.patch(f"{BASE}/api/jobs/{j_urg['job_id']}/status", headers=agent_h, json={"status": "collected"}).status_code == 200
    assert requests.get(f"{BASE}/s/test-shop/jobs/{j_urg['token']}/status").json()["status"] == "collected"


def test_counter_payment_and_upi_webhook():
    """Owner Paid/Unpaid controls, dynamic UPI QR, pay-intent isolation, and SMS/UPI webhook matching."""
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert login.status_code == 200
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. Invalid UPI ID rejected (422), valid saved & exposed in shop config
    assert requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=owner_h, json={"upi_id": "bad_upi"}).status_code == 422
    r_cfg_set = requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=owner_h, json={"upi_id": "testshop@okicici"})
    assert r_cfg_set.status_code == 200 and r_cfg_set.json()["upi_id"] == "testshop@okicici"
    assert requests.get(f"{BASE}/s/test-shop/config").json()["upi_id"] == "testshop@okicici"

    # 2. Place two orders (different page counts so prices differ cleanly)
    def make_order(name, phone, pages):
        r = requests.post(
            f"{BASE}/s/test-shop/jobs",
            json={
                "customer_name": name,
                "customer_phone": phone,
                "payment_method": "counter",
                "files": [_up_pdf(pages)],
            },
        )
        assert r.status_code == 200
        return r.json()

    j_cash = make_order("Cash User", "9876500001", 3)   # Rs. 4.50
    j_upi  = make_order("UPI User", "9876500002", 11)   # Rs. 16.50

    # 3. Dynamic inline SVG UPI QR
    qr_svg = requests.get(f"{BASE}/s/test-shop/jobs/{j_upi['token']}/upi-qr.svg")
    assert qr_svg.status_code == 200
    assert "image/svg+xml" in qr_svg.headers.get("Content-Type", "")
    assert "<svg" in qr_svg.text

    # 4. Customer pay-intent: wrong phone blocked (403); UPI intent marks verifying (NOT paid)
    assert requests.post(
        f"{BASE}/s/test-shop/jobs/{j_upi['token']}/pay-intent",
        json={"method": "upi", "phone": "9999999999"},
    ).status_code == 403

    r_intent = requests.post(
        f"{BASE}/s/test-shop/jobs/{j_upi['token']}/pay-intent",
        json={"method": "upi", "utr": "8899", "phone": "9876500002"},
    )
    assert r_intent.status_code == 200
    assert r_intent.json()["payment_status"] == "verifying"

    # 5. Owner manually marks Cash order as Paid (cash) and can revert if needed
    r_paid = requests.patch(
        f"{BASE}/api/dashboard/jobs/{j_cash['job_id']}/payment",
        headers=owner_h,
        json={"payment_status": "paid", "payment_method": "cash"},
    )
    assert r_paid.status_code == 200
    assert r_paid.json()["payment_status"] == "paid"
    assert r_paid.json()["payment_method"] == "cash"

    # 6. Auto-UPI webhook rejects bad API key (401), matches raw SMS alert, deduplicates UTR
    assert requests.post(
        f"{BASE}/api/upi-webhook/test-shop",
        headers={"X-Webhook-Secret": "wrong-key"},
        json={"raw_text": "Credited Rs 16.50 Ref 412345678901"},
    ).status_code == 401

    amt_upi = f"{j_upi['total_price']:.2f}"
    r_wh = requests.post(
        f"{BASE}/api/upi-webhook/test-shop",
        headers={"X-Webhook-Secret": TEST_WEBHOOK_SECRET},
        json={"raw_text": f"A/C X123 credited by Rs {amt_upi} UTR 412345678901 Varna-{j_upi['token']}"},
    )
    assert r_wh.status_code == 200
    assert r_wh.json()["matched"] is True
    assert r_wh.json()["token"] == j_upi["token"]
    assert requests.get(f"{BASE}/s/test-shop/jobs/{j_upi['token']}/status").json()["payment_status"] == "paid"

    # Duplicate UTR webhook is idempotent
    r_wh2 = requests.post(
        f"{BASE}/api/upi-webhook/test-shop",
        headers={"X-Webhook-Secret": TEST_WEBHOOK_SECRET},
        json={"raw_text": f"A/C X123 credited by Rs {amt_upi} UTR 412345678901"},
    )
    assert r_wh2.status_code == 200
    assert r_wh2.json().get("already_processed") is True


def test_seed_prod_guard_and_worker_claim(tmp_path):
    """seed.py refuses demo credentials in production unless ENABLE_SEED=true, and worker claims pending JobFile."""
    import subprocess
    from app.models import Job, JobFile
    import worker

    # Production guard check in isolated temporary SQLite DB via subprocess
    prod_db = tmp_path / "prod_guard.db"
    env = dict(os.environ)
    env.update({
        "DATABASE_URL": f"sqlite:///{prod_db}",
        "APP_ENV": "production",
        "ENABLE_SEED": "false",
        "ADMIN_EMAIL": "boss@realshop.in",
        "ADMIN_PASSWORD": "StrongProdPassword!99",
    })
    res = subprocess.run([sys.executable, "seed.py"], cwd=os.path.dirname(os.path.dirname(__file__)), env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert "Demo seeding disabled" in res.stdout

    # Verify real admin exists and demo test-shop/staff123 do NOT exist
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    e2 = create_engine(f"sqlite:///{prod_db}")
    S2 = sessionmaker(bind=e2)
    with S2() as db2:
        assert db2.query(Shop).filter(Shop.slug == "test-shop").first() is None
        assert db2.query(User).filter(User.email == "admin@varna.local").first() is None
        real_admin = db2.query(User).filter(User.email == "boss@realshop.in").first()
        assert real_admin is not None and real_admin.role == "admin"

    # Worker atomic claim picks pending JobFile cleanly once
    with _Session() as db:
        s = db.query(Shop).filter(Shop.slug == "test-shop").one()   # "first" has no order on PostgreSQL
        j = Job(shop_id=s.id, token="W-001", customer_name="Worker Test", customer_phone="9000000000", status="uploaded")
        db.add(j)
        db.flush()
        jf = JobFile(job_id=j.id, original_filename="pending.txt", stored_path="nonexistent.txt", upload_status="pending")
        db.add(jf)
        db.commit()
        jf_id = jf.id

    claimed_1 = worker.claim_next_pending_job_file_id()
    assert claimed_1 == jf_id
    # Second claim sees none pending (atomicity)
    claimed_2 = worker.claim_next_pending_job_file_id()
    assert claimed_2 is None


def test_agent_hardware_fault_heartbeat_alert():
    """Agent heartbeat paused_reason surfaces on /api/dashboard/queue and clears automatically."""
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    agent_h = {"X-Api-Key": TEST_API_KEY}

    # Report hardware fault pause
    r_p = requests.post(
        f"{BASE}/api/jobs/heartbeat",
        headers=agent_h,
        json={"version": "1.1.0", "printer_names": ["HP LaserJet"], "paused": True, "paused_reason": "HP LaserJet: Out of Paper"},
    )
    assert r_p.status_code == 200
    q_paused = requests.get(f"{BASE}/api/dashboard/queue", headers=owner_h).json()
    assert q_paused["agent_paused"] is True
    assert q_paused["paused_reason"] == "HP LaserJet: Out of Paper"

    # Clear fault -> resumes
    r_ok = requests.post(
        f"{BASE}/api/jobs/heartbeat",
        headers=agent_h,
        json={"version": "1.1.0", "printer_names": ["HP LaserJet"], "paused": False, "paused_reason": None},
    )
    assert r_ok.status_code == 200
    q_resumed = requests.get(f"{BASE}/api/dashboard/queue", headers=owner_h).json()
    assert q_resumed["agent_paused"] is False
    assert q_resumed["paused_reason"] is None


def test_nup_pdf_imposition_reaper_and_stalled_recovery(tmp_path):
    """Server-side N-up imposition reduces sheet count cleanly, stale JobFile reaps after 2 attempts, and stalled printing >10m flags Dashboard."""
    from datetime import datetime, timedelta
    import pypdf
    from app import file_handler
    from app.models import Job, JobFile
    import worker

    # 1. N-up imposition: 4 portrait pages @ 2-per-sheet -> 2 imposed pages
    src_pdf = tmp_path / "four.pdf"
    w = pypdf.PdfWriter()
    for _ in range(4):
        w.add_blank_page(width=595, height=842)
    with open(src_pdf, "wb") as f:
        w.write(f)

    out_nup = tmp_path / "two_up.pdf"
    file_handler.impose_nup_pdf(str(src_pdf), 2, str(out_nup), page_range="1-4")
    r_nup = pypdf.PdfReader(str(out_nup))
    assert len(r_nup.pages) == 2

    # 2. Worker stale processing reaper: attempt 1 -> requeued, attempt 2 -> error
    with _Session() as db:
        s = db.query(Shop).filter(Shop.slug == "test-shop").one()   # "first" has no order on PostgreSQL
        j = Job(shop_id=s.id, token="R-001", customer_name="Reaper User", customer_phone="9000000000", status="printing")
        j.updated_at = datetime.utcnow() - timedelta(minutes=15)
        db.add(j)
        db.flush()

        old_ts = datetime.utcnow() - timedelta(minutes=10)
        jf1 = JobFile(job_id=j.id, original_filename="r1.pdf", stored_path="x.pdf", upload_status="processing", processing_attempts=1, processing_started_at=old_ts)
        jf2 = JobFile(job_id=j.id, original_filename="r2.pdf", stored_path="y.pdf", upload_status="processing", processing_attempts=2, processing_started_at=old_ts)
        db.add_all([jf1, jf2])
        db.commit()
        jf1_id, jf2_id = jf1.id, jf2.id

    res_reap = worker.reclaim_stale_processing_files(stale_seconds=300, max_attempts=2)
    assert res_reap["requeued"] >= 1 and res_reap["failed"] >= 1

    with _Session() as db:
        assert db.query(JobFile).filter(JobFile.id == jf1_id).first().upload_status == "pending"
        assert db.query(JobFile).filter(JobFile.id == jf2_id).first().upload_status == "error"

    # 3. Dashboard reports stalled job stuck in 'printing' > 10 minutes
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    q_data = requests.get(f"{BASE}/api/dashboard/queue", headers=owner_h).json()
    assert any(st["token"] == "R-001" for st in q_data.get("stalled_jobs", []))


def test_s1_reject_demo_payment_verify(monkeypatch):
    """0b: Razorpay is removed; create-order/verify/webhook return 404 while counter & shop-UPI work."""
    from app.models import Job
    from app.config import settings

    # Removed Razorpay config keys must not exist on Settings
    assert not hasattr(settings, "RAZORPAY_KEY_ID")
    assert not hasattr(settings, "RAZORPAY_KEY_SECRET")
    assert not hasattr(settings, "RAZORPAY_WEBHOOK_SECRET")

    r = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Pay Victim",
            "customer_phone": "9000000001",
            "files": [_up_pdf(3)],
        },
    )
    assert r.status_code == 200
    jid = r.json()["job_id"]

    # All removed Razorpay routes return 404 and never mark jobs paid
    for path, payload in [
        ("/api/payments/create-order", {"job_id": jid, "shop_slug": "test-shop"}),
        ("/api/payments/verify", {"razorpay_order_id": f"order_DEMO_{jid}", "job_id": jid}),
        ("/api/payments/webhook", {"event": "payment.captured"}),
    ]:
        res = requests.post(f"{BASE}{path}", json=payload)
        assert res.status_code == 404, (path, res.status_code, res.text)
    with _Session() as db:
        assert db.query(Job).filter(Job.id == jid).first().payment_status == "unpaid"

    # Pay-at-counter & shop-UPI intent remain active
    pi = requests.post(
        f"{BASE}/s/test-shop/jobs/{r.json()['token']}/pay-intent",
        json={"method": "upi", "phone": "9000000001"},
    )
    assert pi.status_code == 200
    assert pi.json()["payment_status"] == "verifying"


def test_s2_file_ownership_and_secret():
    """S2: Files use UUID + upload_secret; unauthenticated status reads fail and attached files cannot be stolen."""
    import io, pypdf
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    pdf_bytes = buf.getvalue()
    up = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("secret_aadhaar.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 200
    up_data = up.json()
    jf_id = up_data["job_file_id"]
    secret = up_data.get("upload_secret")
    assert isinstance(jf_id, str) and len(jf_id) >= 16, "job_file_id must be unguessable UUID"
    assert secret and len(secret) >= 16

    # Without secret -> 401/403/404
    r_anon = requests.get(f"{BASE}/s/test-shop/files/{jf_id}")
    assert r_anon.status_code in (401, 403, 404)

    # With valid secret -> succeeds and reveals status
    for _ in range(25):
        r_ok = requests.get(f"{BASE}/s/test-shop/files/{jf_id}", params={"secret": secret})
        assert r_ok.status_code == 200
        if r_ok.json()["upload_status"] == "ready":
            break
        time.sleep(0.2)
    assert r_ok.json()["upload_status"] == "ready"

    # Victim creates order using secret
    v_order = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Victim Owner",
            "customer_phone": "9000000002",
            "files": [{"job_file_id": jf_id, "upload_secret": secret}],
        },
    )
    assert v_order.status_code == 200
    v_job_id = v_order.json()["job_id"]

    # Attacker tries to steal the already-attached file -> 4xx, victim keeps file
    a_order = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Attacker",
            "customer_phone": "9000000003",
            "files": [{"job_file_id": jf_id, "upload_secret": secret}],
        },
    )
    assert 400 <= a_order.status_code < 500

    from app.models import JobFile
    with _Session() as db:
        assert db.query(JobFile).filter(JobFile.job_id == v_job_id).count() == 1


def test_s3_admin_xss_escaping_and_csp():
    """S3: Admin UI escapes all interpolated shop names, removes interpolated onclick/onkeydown handlers, and sets CSP."""
    import pathlib
    r = requests.get(f"{BASE}/admin")
    assert r.status_code == 200
    csp = r.headers.get("Content-Security-Policy", "")
    assert "object-src 'none'" in csp and "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]

    front_dir = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    admin_src = (front_dir / "admin.html").read_text(encoding="utf-8")
    js_path = front_dir / "admin.js"
    combined = admin_src + ("\n" + js_path.read_text(encoding="utf-8") if js_path.exists() else "")

    assert "function esc(" in combined
    assert "<b>${s.name}</b>" not in combined
    assert "<b>${s.shop_name}</b>" not in combined
    assert "saveShopTerms(${s.id},'" not in combined
    assert "settleCommission(${s.shop_id}" not in combined


def test_s4_exact_10_digit_phone_check():
    """S4: pay-intent and my-orders must require exact 10-digit phone equality (no 1-digit or 4-digit suffix bypass)."""
    from app.models import Job
    r = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Phone Guard",
            "customer_phone": "9876543217",
            "files": [_up_pdf(2)],
        },
    )
    assert r.status_code == 200
    tok = r.json()["token"]
    jid = r.json()["job_id"]

    # 1. Single-digit and 4-digit suffix must fail pay-intent
    for bad in ("7", "3217", "543217"):
        res = requests.post(
            f"{BASE}/s/test-shop/jobs/{tok}/pay-intent",
            json={"method": "upi", "utr": "1234", "phone": bad},
        )
        assert 400 <= res.status_code < 500, f"short phone {bad!r} should be rejected, got {res.status_code}"

    with _Session() as db:
        assert db.query(Job).filter(Job.id == jid).first().payment_status == "unpaid"

    # 2. my-orders must not match a 4-digit suffix
    res_my_short = requests.post(
        f"{BASE}/s/test-shop/my-orders",
        json={"orders": [{"token": tok, "phone": "3217"}]},
    )
    assert res_my_short.status_code == 200
    assert res_my_short.json()["orders"] == []

    # 3. Full 10-digit (and +91 prefixed) phone must succeed
    res_my_ok = requests.post(
        f"{BASE}/s/test-shop/my-orders",
        json={"orders": [{"token": tok, "phone": "+919876543217"}]},
    )
    assert res_my_ok.status_code == 200
    assert len(res_my_ok.json()["orders"]) == 1

    res_pay_ok = requests.post(
        f"{BASE}/s/test-shop/jobs/{tok}/pay-intent",
        json={"method": "upi", "utr": "5678", "phone": "9876543217"},
    )
    assert res_pay_ok.status_code == 200
    assert res_pay_ok.json()["payment_status"] == "verifying"


def test_s5_production_config_guards(tmp_path, monkeypatch):
    """S5: seed.py refuses demo seeding unless ENABLE_SEED=true; prod startup refuses default secrets; Docker/Render hardened."""
    import pathlib, subprocess
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    repo_root = pathlib.Path(__file__).resolve().parent.parent.parent
    backend_dir = repo_root / "backend"

    # 1. Calling seed.py with NO APP_ENV and NO ENABLE_SEED must NOT create demo admin/staff users
    clean_db = tmp_path / "unset_env.db"
    env = {k: v for k, v in os.environ.items() if k not in ("APP_ENV", "ENABLE_SEED")}
    env["DATABASE_URL"] = f"sqlite:///{clean_db}"
    res = subprocess.run([sys.executable, "seed.py"], cwd=str(backend_dir), env=env, capture_output=True, text=True)
    assert res.returncode == 0
    e2 = create_engine(f"sqlite:///{clean_db}")
    S2 = sessionmaker(bind=e2)
    with S2() as db2:
        assert db2.query(User).filter(User.email == "admin@varna.local").first() is None
        assert db2.query(Shop).filter(Shop.slug == "test-shop").first() is None

    # 2. Production startup guard refuses default SECRET_KEY or default printq_strong_password
    from app.config import settings
    from app.main import validate_runtime_security

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "SECRET_KEY", "change-me-in-production")
    with pytest.raises(RuntimeError):
        validate_runtime_security()

    monkeypatch.setattr(settings, "SECRET_KEY", "a-strong-random-32-char-secret-key!!")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://printq:printq_strong_password@db:5432/printq")
    with pytest.raises(RuntimeError):
        validate_runtime_security()

    # 3. render.yaml, docker-compose.yml, backend/Dockerfile have secure production defaults
    render_txt = (repo_root / "render.yaml").read_text(encoding="utf-8")
    assert "ENABLE_SEED" in render_txt and 'value: "false"' in render_txt
    assert "APP_ENV" in render_txt and "production" in render_txt
    assert "python seed.py" not in render_txt

    compose_txt = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "printq_strong_password" not in compose_txt
    assert "change-me-in-production" not in compose_txt

    dockerfile_txt = (backend_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "USER " in dockerfile_txt and "USER root" not in dockerfile_txt.splitlines()[-1]


def test_s6_upi_webhook_rejects_debit_sms():
    """S6: UPI webhook must ignore debit/sent messages and raw texts without credit indicators."""
    r = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Debit Victim",
            "customer_phone": "9876543218",
            "files": [_up_pdf(4)],
        },
    )
    assert r.status_code == 200
    tok = r.json()["token"]
    amt = f"{r.json()['total_price']:.2f}"

    for msg in (
        f"Your A/C X123 debited by Rs {amt} via UPI Ref 999888777666 Varna-{tok}",
        f"Sent Rs {amt} from A/C X123 UTR 999888777667",
        f"Balance alert Rs {amt} Ref 999888777668 Varna-{tok}",
    ):
        res = requests.post(
            f"{BASE}/api/upi-webhook/test-shop",
            headers={"X-Webhook-Secret": TEST_WEBHOOK_SECRET},
            json={"raw_text": msg},
        )
        assert res.status_code == 200
        assert res.json().get("matched") is False, f"non-credit SMS unexpectedly matched: {msg}"
        assert requests.get(f"{BASE}/s/test-shop/jobs/{tok}/status").json()["payment_status"] == "unpaid"

    # Real credit SMS still matches cleanly
    res_ok = requests.post(
        f"{BASE}/api/upi-webhook/test-shop",
        headers={"X-Webhook-Secret": TEST_WEBHOOK_SECRET},
        json={"raw_text": f"A/C X123 credited by Rs {amt} UTR 999888777669 Varna-{tok}"},
    )
    assert res_ok.status_code == 200
    assert res_ok.json().get("matched") is True
    assert requests.get(f"{BASE}/s/test-shop/jobs/{tok}/status").json()["payment_status"] == "paid"


def test_s7_rate_limits_and_page_caps(monkeypatch):
    """S7: public endpoints enforce per-IP rate limits (429), max pages per file, and max files per order."""
    import io, pypdf
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.config import settings

    # 1. Too many files per order (> 20) -> 4xx
    r_many = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Too Many",
            "customer_phone": "9876543219",
            "files": [
                {"page_count": 1, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}
                for _ in range(21)
            ],
        },
    )
    assert 400 <= r_many.status_code < 500

    # 2. Exceeding MAX_PAGES_PER_FILE marks uploaded file error and rejects job creation
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    for _ in range(6):
        w.add_blank_page(595, 842)
    w.write(buf)
    pdf_6p = buf.getvalue()

    monkeypatch.setattr(settings, "MAX_PAGES_PER_FILE", 5)
    # The page-cap error is raised inside the background task after the 200 response was sent; newer Starlette
    # re-raises such errors into the test client, so keep them out of the way (the file's "error" state is asserted below).
    client = TestClient(fastapi_app, raise_server_exceptions=False)
    up = client.post(
        "/s/test-shop/upload-file",
        files={"file": ("too_long.pdf", pdf_6p, "application/pdf")},
    )
    assert up.status_code == 200
    jf_id = up.json()["job_file_id"]
    sec = up.json()["upload_secret"]
    for _ in range(25):
        st = client.get(f"/s/test-shop/files/{jf_id}", params={"secret": sec}).json()
        if st["upload_status"] not in ("pending", "processing"):
            break
        time.sleep(0.1)
    assert st["upload_status"] == "error"

    r_big_job = client.post(
        "/s/test-shop/jobs",
        json={
            "customer_name": "Big Pages",
            "customer_phone": "9876543219",
            "files": [{"job_file_id": jf_id, "upload_secret": sec, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}],
        },
    )
    assert 400 <= r_big_job.status_code < 500

    # 3. Per-IP rate limits return 429 after quota is exceeded
    monkeypatch.setattr(settings, "RATE_LIMIT_MY_ORDERS_PER_MIN", 3)
    statuses = [
        client.post("/s/test-shop/my-orders", json={"orders": []}).status_code
        for _ in range(5)
    ]
    assert 429 in statuses, f"Expected 429 rate-limit response, got {statuses}"


def test_r1_pricing_and_option_validation():
    """R1: copies=0/-5/1000, invalid pps, invalid page_range selecting 0 pages -> 422; attached file ignores client page_count."""
    import io, pypdf

    # 1. Invalid copies and pages_per_sheet must fail with 422
    for bad_opts in (
        {"copies": 0},
        {"copies": -5},
        {"copies": 501},
        {"pages_per_sheet": 0},
        {"pages_per_sheet": -2},
        {"pages_per_sheet": 3},
        {"color_mode": "neon"},
        {"sides": "triple"},
        {"page_range": "abc"},
    ):
        payload = {"page_count": 3, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}
        payload.update(bad_opts)
        r_bad = requests.post(
            f"{BASE}/s/test-shop/jobs",
            json={"customer_name": "Bad Opts", "customer_phone": "9876543220", "files": [payload]},
        )
        assert r_bad.status_code == 422, f"{bad_opts} should return 422, got {r_bad.status_code}"

    # 2. Valid 3-page PDF uploaded; page_range selecting 0 pages ('999') returns 422; valid range uses server page_count not client page_count=1
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    for _ in range(3):
        w.add_blank_page(595, 842)
    w.write(buf)
    up = requests.post(f"{BASE}/s/test-shop/upload-file", files={"file": ("three.pdf", buf.getvalue(), "application/pdf")}).json()
    jf_id, sec = up["job_file_id"], up["upload_secret"]
    for _ in range(25):
        st = requests.get(f"{BASE}/s/test-shop/files/{jf_id}", params={"secret": sec}).json()
        if st["upload_status"] == "ready":
            break
        time.sleep(0.15)
    assert st["upload_status"] == "ready" and st["page_count"] == 3

    r_zero_sel = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Zero Pages",
            "customer_phone": "9876543220",
            "files": [{"job_file_id": jf_id, "upload_secret": sec, "page_range": "99"}],
        },
    )
    assert r_zero_sel.status_code == 422

    # Tampered client page_count=1 must still charge for 3 server pages (3 * 1.50 = 4.50)
    r_ok = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Server Count",
            "customer_phone": "9876543220",
            "files": [{"job_file_id": jf_id, "upload_secret": sec, "page_count": 1, "page_range": " 1 - 3 "}],
        },
    )
    assert r_ok.status_code == 200
    assert abs(r_ok.json()["total_price"] - 4.50) < 0.01
    from app.models import Job
    with _Session() as db:
        assert db.query(Job).filter(Job.id == r_ok.json()["job_id"]).first().total_pages == 3


def test_r2_corrupt_encrypted_unready_files_rejected(monkeypatch):
    """R2: Corrupt, encrypted, or still-pending JobFiles must not succeed silently or attach to an order."""
    import io, pypdf
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.config import settings

    # 1. Corrupt PDF -> upload_status == "error", create_job rejected
    up_bad = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("corrupt.pdf", b"not-a-pdf-at-all", "application/pdf")},
    )
    assert up_bad.status_code == 200
    bad_id, bad_sec = up_bad.json()["job_file_id"], up_bad.json()["upload_secret"]
    for _ in range(60):
        st_bad = requests.get(f"{BASE}/s/test-shop/files/{bad_id}", params={"secret": bad_sec}).json()
        if st_bad["upload_status"] not in ("pending", "processing"):
            break
        time.sleep(0.15)
    assert st_bad["upload_status"] == "error", f"corrupt PDF must end in error, got {st_bad}"
    r_bad_job = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={"customer_name": "Bad PDF", "customer_phone": "9876543221", "files": [{"job_file_id": bad_id, "upload_secret": bad_sec}]},
    )
    assert r_bad_job.status_code == 422

    # 2. Password-encrypted PDF -> upload_status == "error"
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.encrypt("ownerpass")
    w.write(buf)
    up_enc = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("locked.pdf", buf.getvalue(), "application/pdf")},
    ).json()
    for _ in range(60):
        st_enc = requests.get(f"{BASE}/s/test-shop/files/{up_enc['job_file_id']}", params={"secret": up_enc["upload_secret"]}).json()
        if st_enc["upload_status"] not in ("pending", "processing"):
            break
        time.sleep(0.15)
    assert st_enc["upload_status"] == "error", f"encrypted PDF must end in error, got {st_enc}"

    # 3. Worker mode pending file cannot be submitted until worker finishes conversion
    monkeypatch.setattr(settings, "CONVERSION_MODE", "worker")
    client = TestClient(fastapi_app)
    buf2 = io.BytesIO()
    w2 = pypdf.PdfWriter()
    for _ in range(5):
        w2.add_blank_page(595, 842)
    w2.write(buf2)
    up_pend = client.post(
        "/s/test-shop/upload-file",
        files={"file": ("pending_80p.pdf", buf2.getvalue(), "application/pdf")},
    ).json()
    r_pend = client.post(
        "/s/test-shop/jobs",
        json={"customer_name": "Unready", "customer_phone": "9876543221", "files": [{"job_file_id": up_pend["job_file_id"], "upload_secret": up_pend["upload_secret"]}]},
    )
    assert r_pend.status_code == 422


def test_r3_no_upload_ghost_jobs_and_atomic_tokens():
    """R3: uploads create no __upload__ ghost Job rows, concurrent orders get unique tokens, and token lookup prefers newest."""
    import io, pypdf
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta
    from app.models import Job, JobFile

    # 1. Uploading a file creates JobFile(job_id=None) and NO Job(customer_name='__upload__')
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    up = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("no_ghost.pdf", buf.getvalue(), "application/pdf")},
    )
    assert up.status_code == 200
    jf_pub = up.json()["job_file_id"]

    with _Session() as db:
        ghosts = db.query(Job).filter(Job.customer_name == "__upload__").count()
        assert ghosts == 0, f"Found {ghosts} __upload__ ghost jobs in DB"
        jf = db.query(JobFile).filter(JobFile.public_id == jf_pub).first()
        assert jf is not None and jf.job_id is None

    # 2. Concurrent order creation generates strictly unique tokens
    def place_one(i: int):
        return requests.post(
            f"{BASE}/s/test-shop/jobs",
            json={
                "customer_name": f"Conc {i}",
                "customer_phone": "9876543222",
                "files": [_up_pdf(1)],
            },
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        resps = list(pool.map(place_one, range(8)))
    assert all(r.status_code == 200 for r in resps), [r.status_code for r in resps]
    tokens = [r.json()["token"] for r in resps]
    assert len(set(tokens)) == 8, f"Duplicate concurrent tokens produced: {tokens}"

    # 3. Same token on two different dates -> status returns the newest job
    with _Session() as db:
        s = db.query(Shop).filter(Shop.slug == "test-shop").one()   # "first" has no order on PostgreSQL
        old_j = Job(
            shop_id=s.id, token="Z-777", token_date="2020-01-01",
            customer_name="Old Cust", customer_phone="9876543222", status="collected",
            created_at=datetime.utcnow() - timedelta(days=5),
        )
        new_j = Job(
            shop_id=s.id, token="Z-777", token_date="2026-12-01",
            customer_name="New Cust", customer_phone="9876543222", status="ready",
            created_at=datetime.utcnow(),
        )
        db.add_all([old_j, new_j])
        db.commit()

    st = requests.get(f"{BASE}/s/test-shop/jobs/Z-777/status").json()
    assert st["status"] == "ready", f"Expected newest job ('ready'), got {st['status']}"


def test_r4_no_create_all_outside_tests_and_compose_migrate():
    """R4: No create_all() calls in backend runtime/seed/worker; docker-compose runs dedicated migrate service."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parent.parent.parent
    backend_dir = repo_root / "backend"
    bad_hits = []
    for py_file in backend_dir.rglob("*.py"):
        rel = py_file.relative_to(backend_dir)
        parts = set(rel.parts)
        if ".venv" in parts or "venv" in parts or "tests" in parts or "alembic" in parts:
            continue
        txt = py_file.read_text(encoding="utf-8", errors="ignore")
        if "create_all(" in txt:
            bad_hits.append(str(rel))
    assert not bad_hits, f"Found disallowed create_all() outside tests/alembic: {bad_hits}"

    compose_txt = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "migrate:" in compose_txt
    assert "alembic upgrade head" in compose_txt
    assert "service_completed_successfully" in compose_txt


def test_r5_docker_render_include_frontend():
    """R5: Docker Compose and Render build from repo root context so frontend/ is included in the image."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parent.parent.parent
    render_txt = (repo_root / "render.yaml").read_text(encoding="utf-8")
    compose_txt = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile_txt = (repo_root / "backend" / "Dockerfile").read_text(encoding="utf-8")

    assert "dockerContext: ." in render_txt
    assert "build: ./backend" not in compose_txt
    assert "dockerfile: backend/Dockerfile" in compose_txt
    assert "frontend/" in dockerfile_txt


def test_r6_non_ascii_filename_downloads():
    """R6: Uploading and downloading files with non-ASCII / smart-quote filenames must not throw 500 UnicodeEncodeError."""
    import io, pypdf

    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    pdf_bytes = buf.getvalue()

    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    dash_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    agent_h = {"X-Api-Key": TEST_API_KEY}

    for fname in ("నోట్స్.pdf", "Ravi’s notes.pdf"):
        up = requests.post(
            f"{BASE}/s/test-shop/upload-file",
            files={"file": (fname, pdf_bytes, "application/pdf")},
        )
        assert up.status_code == 200, up.text
        jf_id, sec = up.json()["job_file_id"], up.json()["upload_secret"]
        for _ in range(25):
            st = requests.get(f"{BASE}/s/test-shop/files/{jf_id}", params={"secret": sec}).json()
            if st["upload_status"] == "ready":
                break
            time.sleep(0.15)
        assert st["upload_status"] == "ready"

        job_res = requests.post(
            f"{BASE}/s/test-shop/jobs",
            json={
                "customer_name": "Unicode User",
                "customer_phone": "9876543225",
                "files": [{"job_file_id": jf_id, "upload_secret": sec}],
            },
        )
        assert job_res.status_code == 200
        jid = job_res.json()["job_id"]

        r_agent = requests.get(f"{BASE}/api/jobs/{jid}/files/{jf_id}/pdf", headers=agent_h)
        assert r_agent.status_code == 200, f"agent download failed for {fname!r}: {r_agent.status_code}"
        assert r_agent.content.startswith(b"%PDF")

        r_dash = requests.get(f"{BASE}/api/dashboard/jobs/{jid}/files/{jf_id}/pdf", headers=dash_h)
        assert r_dash.status_code == 200, f"dashboard download failed for {fname!r}: {r_dash.status_code}"
        assert r_dash.content.startswith(b"%PDF")


def test_r8_image_exif_alpha_and_multiframe_tiff(tmp_path):
    """R8: Transparent PNG flattens onto white, multi-frame TIFF preserves all pages, EXIF orientation 6 becomes portrait."""
    import pypdf
    from PIL import Image
    from app import file_handler

    # 1. Transparent RGBA PNG (transparent corner at 5,5, black line in center) -> white corner in PDF
    png_path = tmp_path / "sig.png"
    rgba = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    rgba.save(png_path)
    png_pdf = file_handler.convert_to_pdf(str(png_path), str(tmp_path))
    p_reader = pypdf.PdfReader(png_pdf)
    assert len(p_reader.pages) == 1
    embedded = p_reader.pages[0].images[0].image
    assert embedded.convert("L").getpixel((5, 5)) >= 240, "transparent corner turned black instead of white"

    # 2. Multi-frame 5-page TIFF -> 5-page PDF
    tiff_path = tmp_path / "scan.tiff"
    frames = [Image.new("RGB", (120, 160), (255 - i * 30, 200, 200)) for i in range(5)]
    frames[0].save(tiff_path, save_all=True, append_images=frames[1:])
    tiff_pdf = file_handler.convert_to_pdf(str(tiff_path), str(tmp_path))
    assert file_handler.count_pages(tiff_pdf) == 5

    # 3. EXIF Orientation=6 (stored 200x100 landscape -> portrait 100x200 after transpose)
    exif_path = tmp_path / "portrait_exif.jpg"
    im = Image.new("RGB", (200, 100), (200, 220, 240))
    exif = im.getexif()
    exif[274] = 6
    im.save(exif_path, exif=exif)
    exif_pdf = file_handler.convert_to_pdf(str(exif_path), str(tmp_path))
    box = pypdf.PdfReader(exif_pdf).pages[0].mediabox
    assert float(box.height) > float(box.width), f"EXIF orientation 6 stayed landscape: {box.width}x{box.height}"


def test_r9_chunk_upload_preserves_session_on_missing_chunk():
    """R9: /upload-chunk/{id}/complete with missing chunk returns 400 + missing_chunks and keeps session alive for retry."""
    import io, pypdf

    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    pdf_bytes = buf.getvalue()
    part_len = len(pdf_bytes) // 3
    chunks = [pdf_bytes[:part_len], pdf_bytes[part_len:2 * part_len], pdf_bytes[2 * part_len:]]

    init = requests.post(
        f"{BASE}/s/test-shop/upload-chunk/init",
        json={"filename": "resumable.pdf", "total_size": len(pdf_bytes)},
    )
    assert init.status_code == 200
    uid = init.json()["upload_id"]

    # Upload chunks 0 and 2, intentionally skipping 1
    assert requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/0", data=chunks[0]).status_code == 200
    assert requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/2", data=chunks[2]).status_code == 200

    r_miss = requests.post(f"{BASE}/s/test-shop/upload-chunk/{uid}/complete", json={"total_chunks": 3})
    assert r_miss.status_code == 400
    assert r_miss.json().get("missing_chunks") == [1], r_miss.text

    # Now upload only missing chunk 1 and retry /complete without re-sending 0 or 2
    assert requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/1", data=chunks[1]).status_code == 200
    r_ok = requests.post(f"{BASE}/s/test-shop/upload-chunk/{uid}/complete", json={"total_chunks": 3})
    assert r_ok.status_code == 200, f"Retry /complete failed after session wiped: {r_ok.text}"
    assert "job_file_id" in r_ok.json() and "upload_secret" in r_ok.json()


def test_r10_frontend_never_fakes_done_on_poll_timeout():
    """R10: frontend/index.html pollUploadedFile must not auto-complete unready files after 40 retries."""
    import pathlib, re

    front_html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"async function pollUploadedFile\b[\s\S]*?\n  \}", front_html)
    assert m, "pollUploadedFile function missing"
    poll_fn = m.group(0)
    assert "attempts < 40" not in poll_fn, "40-attempt fallback still present"
    # Outside the explicit 'ready' branch, pollUploadedFile must NEVER mark status='done'
    after_ready = poll_fn.split("upload_status === 'error'")[-1]
    assert "status = 'done'" not in after_ready and 'status="done"' not in after_ready
    assert "f.pageCount || 1" not in after_ready
    assert "uploadedFiles.every(f => f.status === 'done' && (f.pageCount || 0) > 0)" in front_html


def _make_minimal_docx_bytes(paragraphs: list[str]) -> bytes:
    import io
    from docx import Document

    buf = io.BytesIO()
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    doc.save(buf)
    return buf.getvalue()


def _make_minimal_pptx_bytes(slide_texts: list[str]) -> bytes:
    import io
    from pptx import Presentation

    buf = io.BytesIO()
    prs = Presentation()
    blank_layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[0]
    for txt in slide_texts:
        slide = prs.slides.add_slide(blank_layout)
        tx = slide.shapes.add_textbox(0, 0, prs.slide_width, prs.slide_height)
        tx.text_frame.text = txt
    prs.save(buf)
    return buf.getvalue()


def test_r11_docx_and_pptx_conversion(monkeypatch, tmp_path):
    """R11: Valid .docx and .pptx files built with python-docx/python-pptx convert both with LibreOffice (if installed) and without LibreOffice fallback; corrupt .docx -> error."""
    import pypdf
    from app import file_handler

    docx_bytes = _make_minimal_docx_bytes([f"Line {i}: Varna OOXML check" for i in range(1, 80)])
    pptx_bytes = _make_minimal_pptx_bytes(["Slide One Title", "Slide Two Content"])

    for fname, raw, mime in (
        ("notes.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("slides.pptx", pptx_bytes, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    ):
        up = requests.post(f"{BASE}/s/test-shop/upload-file", files={"file": (fname, raw, mime)})
        assert up.status_code == 200, up.text
        jf_id, sec = up.json()["job_file_id"], up.json()["upload_secret"]
        for _ in range(40):
            st = requests.get(f"{BASE}/s/test-shop/files/{jf_id}", params={"secret": sec}).json()
            if st["upload_status"] in ("ready", "error"):
                break
            time.sleep(0.25)
        assert st["upload_status"] == "ready", f"{fname} conversion failed: {st}"
        min_pages = 2 if (fname.endswith(".docx") or file_handler._find_libreoffice()) else 1
        assert st["page_count"] >= min_pages, f"{fname} expected >={min_pages} pages, got {st}"

    # Explicitly exercise fallback path even when LibreOffice IS installed
    monkeypatch.setattr(file_handler, "_find_libreoffice", lambda: None)
    fb_docx = tmp_path / "fb_notes.docx"
    fb_docx.write_bytes(docx_bytes)
    fb_pdf = file_handler.convert_to_pdf(str(fb_docx), str(tmp_path))
    assert len(pypdf.PdfReader(fb_pdf).pages) >= 2
    fb_pptx = tmp_path / "fb_slides.pptx"
    fb_pptx.write_bytes(pptx_bytes)
    fb_pptx_pdf = file_handler.convert_to_pdf(str(fb_pptx), str(tmp_path))
    assert len(pypdf.PdfReader(fb_pptx_pdf).pages) >= 1

    # Corrupt .docx must land in error, not ready
    up_bad = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("broken.docx", b"not-a-zip-file", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert up_bad.status_code == 200
    bid, bsec = up_bad.json()["job_file_id"], up_bad.json()["upload_secret"]
    for _ in range(25):
        st_b = requests.get(f"{BASE}/s/test-shop/files/{bid}", params={"secret": bsec}).json()
        if st_b["upload_status"] in ("ready", "error"):
            break
        time.sleep(0.15)
    assert st_b["upload_status"] == "error"


def test_r12_ci_workflow_exists():
    """R12: Repository has GitHub Actions test workflow running pytest with libreoffice + poppler + alembic checks."""
    import pathlib

    wf = pathlib.Path(__file__).resolve().parent.parent.parent / ".github" / "workflows" / "test.yml"
    assert wf.exists(), ".github/workflows/test.yml missing"
    txt = wf.read_text(encoding="utf-8")
    assert "libreoffice" in txt and "poppler-utils" in txt
    assert "alembic check" in txt and "pytest" in txt


def test_p1_hot_query_indexes_used():
    """P1: Worker pending claim, newest-first token lookup, and hourly cleanup use indexed lookups without full scans or temp sorts."""
    from sqlalchemy import text

    q_worker = "SELECT id FROM job_files WHERE upload_status='pending' ORDER BY id ASC LIMIT 1"
    q_token = "SELECT id FROM jobs WHERE shop_id=1 AND token='A-001' ORDER BY created_at DESC, id DESC"
    q_cleanup = "SELECT id FROM jobs WHERE created_at < '2020-01-01'"

    with _engine.connect() as conn:
        if _engine.dialect.name == "postgresql":
            # The test tables are tiny, so PostgreSQL would read them with a plain scan whatever indexes exist.
            # Forbid that (for this transaction only) and look at which index the planner picks instead.
            conn.execute(text("SET LOCAL enable_seqscan = off"))

            def plan(sql: str) -> str:
                return "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + sql)))

            plan_worker, plan_token, plan_cleanup = plan(q_worker), plan(q_token), plan(q_cleanup)
            assert "Seq Scan" not in plan_worker and "Index" in plan_worker, plan_worker
            assert "Seq Scan" not in plan_token and "Sort" not in plan_token and "Index" in plan_token, plan_token
            assert "Seq Scan" not in plan_cleanup and "Index" in plan_cleanup, plan_cleanup
            return

        plan_worker = str(conn.execute(text("EXPLAIN QUERY PLAN " + q_worker)).fetchall())
        assert "SCAN job_files" not in plan_worker and "INDEX" in plan_worker, plan_worker

        plan_token = str(conn.execute(text("EXPLAIN QUERY PLAN " + q_token)).fetchall())
        assert "USE TEMP B-TREE" not in plan_token and "INDEX" in plan_token, plan_token

        plan_cleanup = str(conn.execute(text("EXPLAIN QUERY PLAN " + q_cleanup)).fetchall())
        assert "SCAN jobs" not in plan_cleanup and "INDEX" in plan_cleanup, plan_cleanup


def test_p2_worker_idle_backoff():
    """P2: Worker backs off idle polling from 1s up to 5s and resets immediately when work arrives."""
    import worker

    s = 1.0
    sleeps = []
    for _ in range(8):
        s = worker.next_idle_sleep(s, had_work=False)
        sleeps.append(s)
    assert sleeps[0] > 1.0 and sleeps[-1] == 5.0
    assert worker.next_idle_sleep(s, had_work=True) == 1.0


def test_p3_etag_304_and_static_cache_and_visibility_backoff():
    """P3: Public status & dashboard queue emit ETags returning 304 on unchanged polls; static admin.js sets Cache-Control; frontends pause polls when tab hidden."""
    import pathlib

    r_job = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "ETag User",
            "customer_phone": "9876543229",
            "files": [_up_pdf(1)],
        },
    )
    tok = r_job.json()["token"]

    st1 = requests.get(f"{BASE}/s/test-shop/jobs/{tok}/status")
    assert st1.status_code == 200
    assert "private" in st1.headers.get("Cache-Control", "") and "no-store" in st1.headers.get("Cache-Control", "")
    etag = st1.headers.get("ETag")
    assert etag, "GET /jobs/{token}/status must return ETag header"
    st2 = requests.get(f"{BASE}/s/test-shop/jobs/{tok}/status", headers={"If-None-Match": etag})
    assert st2.status_code == 304
    assert "private" in st2.headers.get("Cache-Control", "") and "no-store" in st2.headers.get("Cache-Control", "")

    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    q1 = requests.get(f"{BASE}/api/dashboard/queue", headers=h)
    assert q1.status_code == 200
    assert "private" in q1.headers.get("Cache-Control", "") and "no-store" in q1.headers.get("Cache-Control", "")
    q_etag = q1.headers.get("ETag")
    assert q_etag, "GET /api/dashboard/queue must return ETag header"
    q2 = requests.get(f"{BASE}/api/dashboard/queue", headers={**h, "If-None-Match": q_etag})
    assert q2.status_code == 304
    assert "private" in q2.headers.get("Cache-Control", "") and "no-store" in q2.headers.get("Cache-Control", "")

    import re
    adm = requests.get(f"{BASE}/admin")
    assert "no-cache" in adm.headers.get("Cache-Control", "")
    m = re.search(r'/static/admin\.js\?v=[0-9a-f]+', adm.text)
    assert m, "admin HTML must embed hashed /static/admin.js?v=..."
    js_ver = requests.get(f"{BASE}{m.group(0)}")
    assert js_ver.status_code == 200 and "immutable" in js_ver.headers.get("Cache-Control", "")
    js_unver = requests.get(f"{BASE}/static/admin.js")
    assert js_unver.status_code == 200 and "no-cache" in js_unver.headers.get("Cache-Control", "")

    for html_path in ("/", "/dashboard"):
        r_html = requests.get(f"{BASE}{html_path}")
        assert r_html.status_code == 200 and "no-cache" in r_html.headers.get("Cache-Control", "")

    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    assert "visibilitychange" in (front / "index.html").read_text(encoding="utf-8")
    assert "visibilitychange" in (front / "dashboard.html").read_text(encoding="utf-8")


def test_item4_proxy_ip_csrf_cookie_and_unattached_thumbnail(monkeypatch):
    """Item 4+5: XFF spoofing blocked, admin uses HttpOnly SameSite cookie + CSRF header, and unattached thumbnails work."""
    import io, pathlib, pypdf
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.config import settings
    from app.ratelimit import get_client_ip

    # 1. Rate-limiter IP spoofing check
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    req_public_spoof = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.10"),
        headers={"x-forwarded-for": "9.9.9.9"},
    )
    assert get_client_ip(req_public_spoof) == "198.51.100.10"

    req_behind_docker_proxy = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.2"),
        headers={"x-forwarded-for": "9.9.9.9, 203.0.113.5"},
    )
    assert get_client_ip(req_behind_docker_proxy) == "203.0.113.5"

    req_behind_render_cgnat = SimpleNamespace(
        client=SimpleNamespace(host="100.64.1.5"),
        headers={"x-forwarded-for": "1.1.1.1, 192.0.2.44"},
    )
    assert get_client_ip(req_behind_render_cgnat) == "192.0.2.44"

    # 2. Admin HttpOnly SameSite cookie auth + CSRF header + zero localStorage token
    client = TestClient(fastapi_app)
    r_login = client.post("/api/admin/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert r_login.status_code == 200
    set_cookie = r_login.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie
    assert client.get("/api/admin/shops").status_code == 200
    # Cookie mutation without X-Requested-With rejected (403); with X-Requested-With allowed (non-403)
    assert client.post("/api/admin/shops/999999/settle-commission").status_code == 403
    assert client.post("/api/admin/shops/999999/settle-commission", headers={"X-Requested-With": "Varna"}).status_code == 404
    client.post("/api/admin/logout")
    assert client.get("/api/admin/shops").status_code == 401

    admin_js = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "admin.js").read_text(encoding="utf-8")
    assert "localStorage.setItem" not in admin_js

    # 3. Unattached uploaded file thumbnail works BEFORE job creation
    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    up = requests.post(f"{BASE}/s/test-shop/upload-file", files={"file": ("pre_thumb.pdf", buf.getvalue(), "application/pdf")}).json()
    jid, sec = up["job_file_id"], up["upload_secret"]
    for _ in range(25):
        st = requests.get(f"{BASE}/s/test-shop/files/{jid}", params={"secret": sec}).json()
        if st["upload_status"] in ("ready", "error"):
            break
        time.sleep(0.15)
    assert st["upload_status"] == "ready" and st["thumbnail_url"]
    th = requests.get(f"{BASE}{st['thumbnail_url']}")
    assert th.status_code == 200 and th.content.startswith(b"\x89PNG")


def test_0c_commission_exact_collected_idempotent_and_settled_immutable():
    """0c: Commission totals equal collected jobs only, ignore retries/replays, and lock settled periods."""
    from app.models import Job, CommissionLedger, Settlement

    admin_login = requests.post(
        f"{BASE}/api/dashboard/auth/login",
        json={"email": "admin@varna.local", "password": "admin123"},
    )
    assert admin_login.status_code == 200
    admin_h = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

    # Isolated shop at 10% commission so arithmetic is exact
    created_shop = requests.post(
        f"{BASE}/api/admin/shops",
        headers=admin_h,
        json={"name": "Comm Proof Shop", "owner_email": "comm-proof@varna.local", "commission_pct": 10.0},
    )
    assert created_shop.status_code == 200
    sdata = created_shop.json()
    sid, slug = sdata["id"], sdata["slug"]
    assert "api_key" not in sdata, "the admin answer must not carry a permanent key"
    api_key = _pair(sdata["pairing_code"])
    shop_login = requests.post(
        f"{BASE}/api/dashboard/auth/login",
        json={"email": "comm-proof@varna.local", "password": sdata["temp_password"]},
    )
    assert shop_login.status_code == 200
    shop_h = {"Authorization": f"Bearer {shop_login.json()['access_token']}"}

    def _mk_job(pages: int, name: str):
        r = requests.post(
            f"{BASE}/s/{slug}/jobs",
            json={
                "customer_name": name,
                "customer_phone": "9888877777",
                "files": [_up_pdf(pages, slug=slug)],
            },
        )
        assert r.status_code == 200
        return r.json()

    j1 = _mk_job(10, "Collected One")   # ₹15.0 -> ₹1.50 commission
    j2 = _mk_job(20, "Queued Two")      # ₹30.0 -> never collected
    j3 = _mk_job(20, "Cancelled Three") # ₹30.0 -> cancelled

    # Move j2 to ready and j3 to cancelled; neither should add commission
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j2['job_id']}/status", headers=shop_h, json={"status": "ready"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j3['job_id']}/status", headers=shop_h, json={"status": "cancelled"}).status_code == 200

    dash0 = requests.get(f"{BASE}/api/dashboard/commission", headers=shop_h).json()
    assert dash0["total_gross"] == pytest.approx(0.0)
    assert dash0["total_commission"] == pytest.approx(0.0)

    # Transition j1 -> collected, then replay/retry across all endpoints 5 times
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/queue/{j1['job_id']}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/jobs/{j1['job_id']}/status", headers={"X-Api-Key": api_key}, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/payment", headers=shop_h, json={"payment_status": "paid", "payment_method": "upi"}).status_code == 200

    dash1 = requests.get(f"{BASE}/api/dashboard/commission", headers=shop_h).json()
    admin1 = [s for s in requests.get(f"{BASE}/api/admin/commission", headers=admin_h).json()["per_shop"] if s["shop_id"] == sid][0]
    assert dash1["total_gross"] == pytest.approx(15.0)
    assert dash1["total_commission"] == pytest.approx(1.5)
    assert dash1["total_commission_pending"] == pytest.approx(1.5)
    assert admin1["gmv"] == pytest.approx(15.0)
    assert admin1["commission"] == pytest.approx(1.5)
    assert admin1["pending"] == pytest.approx(1.5)

    with _Session() as db:
        rows = db.query(CommissionLedger).filter(CommissionLedger.shop_id == sid).all()
        assert len(rows) == 1
        collected_sum = sum(
            j.commission_amount or 0.0
            for j in db.query(Job).filter(Job.shop_id == sid, Job.status == "collected").all()
        )
        assert dash1["total_commission"] == pytest.approx(round(collected_sum, 2))

    # Settle period once, then retry settle-commission (idempotent)
    settle1 = requests.post(f"{BASE}/api/admin/shops/{sid}/settle-commission", headers=admin_h)
    assert settle1.status_code == 200
    assert settle1.json()["settled_amount"] == pytest.approx(1.5)
    assert settle1.json()["entries_settled"] == 1

    settle2 = requests.post(f"{BASE}/api/admin/shops/{sid}/settle-commission", headers=admin_h)
    assert settle2.status_code == 200
    assert settle2.json()["settled_amount"] == pytest.approx(0.0)
    assert settle2.json()["entries_settled"] == 0

    # After settlement: change shop commission %, replay collected, cancel blocked (409), reprint allowed (200) without altering settled commission
    assert requests.patch(f"{BASE}/api/admin/shops/{sid}", headers=admin_h, json={"commission_pct": 25.0}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/status", headers=shop_h, json={"status": "cancelled"}).status_code == 409
    assert requests.post(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/reprint", headers=shop_h).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{j1['job_id']}/status", headers=shop_h, json={"status": "collected"}).status_code == 200

    with _Session() as db:
        settlements = db.query(Settlement).filter(Settlement.shop_id == sid).all()
        assert len(settlements) == 1
        assert settlements[0].total_commission == pytest.approx(1.5)
        ledger = db.query(CommissionLedger).filter(CommissionLedger.job_id == j1["job_id"]).first()
        assert ledger.status == "settled"
        assert ledger.commission_amount == pytest.approx(1.5)
        assert ledger.commission_pct == pytest.approx(10.0)


def test_2a_compact_pdf_range_resume_sha256_since_and_pair():
    """2a: Server produces compact print-ready PDFs (downscaled/pruned/N-up), serves 206 Range + X-File-SHA256, supports ?since=, and exchanges pairing codes."""
    import hashlib
    import io
    import pypdf
    from PIL import Image

    # Build a 4-page PDF with oversized color raster images (>2000px) to verify downscaling & page-range pruning
    big_raw = os.urandom(1800 * 1800 * 3)
    im = Image.frombytes("RGB", (1800, 1800), big_raw)
    big_writer = pypdf.PdfWriter()
    for _ in range(4):
        b = io.BytesIO()
        im.save(b, format="PDF", resolution=300.0)
        r = pypdf.PdfReader(io.BytesIO(b.getvalue()))
        big_writer.add_page(r.pages[0])
    src_buf = io.BytesIO()
    big_writer.write(src_buf)
    orig_bytes = src_buf.getvalue()

    up = requests.post(
        f"{BASE}/s/test-shop/upload-file",
        files={"file": ("scan_4p.pdf", orig_bytes, "application/pdf")},
    ).json()
    fid, sec = up["job_file_id"], up["upload_secret"]
    for _ in range(40):
        st = requests.get(f"{BASE}/s/test-shop/files/{fid}", params={"secret": sec}).json()
        if st["upload_status"] == "ready":
            break
        time.sleep(0.15)
    assert st["upload_status"] == "ready" and st["page_count"] == 4

    # Request only pages 2-3 as B&W 2-up
    ord_r = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "RangeTester",
            "customer_phone": "9876509999",
            "files": [{
                "job_file_id": fid,
                "upload_secret": sec,
                "color_mode": "bw",
                "sides": "single",
                "paper_size": "A4",
                "pages_per_sheet": 2,
                "page_range": "2-3",
                "copies": 1,
            }],
        },
    )
    assert ord_r.status_code == 200
    jid = ord_r.json()["job_id"]

    # GET /api/jobs exposes file_sha256, compact_size_bytes, and honors ?since=
    jobs_res = requests.get(f"{BASE}/api/jobs", params={"status": "queued"}, headers={"X-Api-Key": TEST_API_KEY})
    assert jobs_res.status_code == 200
    matched = [j for j in jobs_res.json() if j["id"] == jid][0]
    expected_sha = matched["files"][0]["file_sha256"]
    assert expected_sha and len(expected_sha) == 64

    future_since = "2099-01-01T00:00:00"
    empty_since = requests.get(
        f"{BASE}/api/jobs",
        params={"status": "queued", "since": future_since},
        headers={"X-Api-Key": TEST_API_KEY},
    )
    assert empty_since.status_code == 200
    assert empty_since.json() == []

    # Full download is much smaller than original 4-page color PDF and imposes 2 pages -> 1 N-up sheet
    full = requests.get(f"{BASE}/api/jobs/{jid}/files/{fid}/pdf", headers={"X-Api-Key": TEST_API_KEY})
    assert full.status_code == 200
    assert full.headers.get("Accept-Ranges") == "bytes"
    assert full.headers.get("X-File-SHA256") == expected_sha
    assert hashlib.sha256(full.content).hexdigest() == expected_sha
    assert len(full.content) < len(orig_bytes) * 0.6
    out_reader = pypdf.PdfReader(io.BytesIO(full.content))
    assert len(out_reader.pages) == 1

    # Partial HTTP Range 206 resume splits cleanly & reassembles identically
    cut = len(full.content) // 2
    p1 = requests.get(
        f"{BASE}/api/jobs/{jid}/files/{fid}/pdf",
        headers={"X-Api-Key": TEST_API_KEY, "Range": f"bytes=0-{cut - 1}"},
    )
    p2 = requests.get(
        f"{BASE}/api/jobs/{jid}/files/{fid}/pdf",
        headers={"X-Api-Key": TEST_API_KEY, "Range": f"bytes={cut}-"},
    )
    assert p1.status_code == 206 and p2.status_code == 206
    assert (p1.content + p2.content) == full.content
    assert hashlib.sha256(p1.content + p2.content).hexdigest() == expected_sha
    assert requests.get(
        f"{BASE}/api/jobs/{jid}/files/{fid}/pdf",
        headers={"X-Api-Key": TEST_API_KEY, "Range": f"bytes={len(full.content) + 10}-"},
    ).status_code == 416

    # Pairing code lookup & exchange (on-demand one-time code)
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    dash_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    qr_d = requests.get(f"{BASE}/api/dashboard/shop/qr-data", headers=dash_h).json()
    assert "pairing_code" not in qr_d
    pair_resp = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h).json()
    pair_code = pair_resp["pairing_code"]
    assert pair_code.startswith("PQ-")
    paired = requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": pair_code})
    assert paired.status_code == 200
    assert len(paired.json()["api_key"]) == 64 and paired.json()["api_key"] != TEST_API_KEY
    assert requests.get(f"{BASE}/api/jobs", headers={"X-API-Key": paired.json()["api_key"]}).status_code == 200
    _restore_test_shop_key()
    assert requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": "PQ-1-BADCODEX"}).status_code == 401


def test_2b_caddy_http3_compression_timeouts():
    """2b: Caddyfile enables HTTP/3, zstd/gzip, and long slow-upload timeouts; compose exposes 443/udp."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    caddy = (root / "Caddyfile").read_text(encoding="utf-8")
    assert "protocols h1 h2 h3" in caddy
    assert "encode zstd gzip" in caddy
    assert "read_body 600s" in caddy
    assert "read_timeout 300s" in caddy
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "443:443/udp" in compose
    assert "ENABLE_CHUNKED_UPLOAD" in compose
    assert "ENABLE_OFFLINE_QUEUE" in compose
    assert "ENABLE_AGENT_PREDOWNLOAD" in compose


def test_3a_idempotency_nat_rate_limits_and_chunk_resume(monkeypatch):
    """3a: Idempotency-Key deduplicates retries (409 on payload mismatch), NAT-safe rate limits allow 50 customers behind one IP, and chunk status/checksum resume works."""
    import hashlib
    import io
    import pypdf
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.config import settings
    from app.models import Job

    # 1. Retrying POST /jobs 3 times with the same Idempotency-Key returns exact same token & job_id
    idem_h = {"Idempotency-Key": f"idem-job-{int(time.time() * 1000)}"}
    payload = {
        "customer_name": "Idem User",
        "customer_phone": "9876543210",
        "files": [_up_pdf(3)],
    }
    r1 = requests.post(f"{BASE}/s/test-shop/jobs", json=payload, headers=idem_h)
    r2 = requests.post(f"{BASE}/s/test-shop/jobs", json=payload, headers=idem_h)
    r3 = requests.post(f"{BASE}/s/test-shop/jobs", json=payload, headers=idem_h)
    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200
    assert r1.json()["token"] == r2.json()["token"] == r3.json()["token"]
    assert r1.json()["job_id"] == r2.json()["job_id"] == r3.json()["job_id"]
    assert r2.headers.get("Idempotency-Replayed") == "true"

    # Different body with same Idempotency-Key -> 409 Conflict
    r_bad = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={**payload, "customer_name": "Changed"},
        headers=idem_h,
    )
    assert r_bad.status_code == 409

    # 2. Chunked upload status + per-chunk SHA-256 + final checksum verification
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    b = io.BytesIO()
    w.write(b)
    pdf_bytes = b.getvalue()
    full_sha = hashlib.sha256(pdf_bytes).hexdigest()
    mid = len(pdf_bytes) // 2

    init_r = requests.post(
        f"{BASE}/s/test-shop/upload-chunk/init",
        json={"filename": "resume.pdf", "total_size": len(pdf_bytes), "file_sha256": full_sha},
    )
    assert init_r.status_code == 200
    uid = init_r.json()["upload_id"]

    # Bad chunk checksum rejected cleanly (400)
    assert requests.put(
        f"{BASE}/s/test-shop/upload-chunk/{uid}/0",
        data=pdf_bytes[:mid],
        headers={"X-Chunk-SHA256": "0" * 64},
    ).status_code == 400

    c0_sha = hashlib.sha256(pdf_bytes[:mid]).hexdigest()
    assert requests.put(
        f"{BASE}/s/test-shop/upload-chunk/{uid}/0",
        data=pdf_bytes[:mid],
        headers={"X-Chunk-SHA256": c0_sha},
    ).status_code == 200

    # Reload / network switch recovery checks GET /status -> shows chunk 0 done
    st_r = requests.get(f"{BASE}/s/test-shop/upload-chunk/{uid}/status")
    assert st_r.status_code == 200
    assert st_r.json()["uploaded_chunks"] == [0]

    # Finish remaining chunk 1 and complete
    c1_sha = hashlib.sha256(pdf_bytes[mid:]).hexdigest()
    assert requests.put(
        f"{BASE}/s/test-shop/upload-chunk/{uid}/1",
        data=pdf_bytes[mid:],
        headers={"X-Chunk-SHA256": c1_sha},
    ).status_code == 200
    comp_r = requests.post(
        f"{BASE}/s/test-shop/upload-chunk/{uid}/complete",
        json={"total_chunks": 2, "file_sha256": full_sha},
        headers={"Idempotency-Key": f"chunk-done-{uid}"},
    )
    assert comp_r.status_code == 200
    assert comp_r.json()["job_file_id"]

    # 3. 50 distinct customers behind 1 shared IP all order without HTTP 429
    client = TestClient(fastapi_app)
    monkeypatch.setattr(settings, "RATE_LIMIT_JOBS_PER_MIN", 10)
    statuses_50 = []
    for k in range(50):
        res_k = client.post(
            "/s/test-shop/jobs",
            json={
                "customer_name": f"NAT {k}",
                "customer_phone": f"980000{k:04d}",
                "files": [_up_pdf(1, client=client)],
            },
        )
        statuses_50.append(res_k.status_code)
    assert all(s == 200 for s in statuses_50), f"Unexpected status behind NAT IP: {set(statuses_50)}"

    # Shop config exposes kill switches
    cfg = requests.get(f"{BASE}/s/test-shop/config").json()
    assert cfg["enable_chunked_upload"] is True
    assert cfg["enable_offline_queue"] is True


def test_3b_frontend_size_no_external_cdn_and_resumable_features():
    """3b: Customer page stays <= 150 KB with 0 external CDNs/fonts and supports photo downscale, adaptive resumable chunks, Idempotency-Key, and UPI state restore."""
    import pathlib

    html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
    assert len(html.encode("utf-8")) <= 150 * 1024
    for ext in ("fonts.googleapis.com", "cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com"):
        assert ext not in html
    for marker in (
        "downscalePhotoIfNeeded",
        "preferredChunkSize",
        "upload-chunk/",
        "X-Chunk-SHA256",
        "Idempotency-Key",
        "saveActiveOrder",
        "retryFileUpload",
    ):
        assert marker in html, marker


def test_4_dashboard_offline_queue_link_status_and_pairing():
    """4: Dashboard mutations honor Idempotency-Key replays, UI ships offline action outbox + link status dot + Quick Print/pairing code."""
    import pathlib

    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=h)
    assert q.status_code == 200
    assert q.json()["enable_offline_queue"] is True

    # Create job and replay dashboard offline payment + status actions with Idempotency-Key
    jr = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "Dash Offline",
            "customer_phone": "9876543299",
            "files": [_up_pdf(2)],
        },
    ).json()
    jid = jr["job_id"]
    idem_pay = {"Idempotency-Key": f"dash-pay-{jid}"}
    p1 = requests.patch(
        f"{BASE}/api/dashboard/jobs/{jid}/payment",
        headers={**h, **idem_pay},
        json={"payment_status": "paid", "payment_method": "upi"},
    )
    p2 = requests.patch(
        f"{BASE}/api/dashboard/jobs/{jid}/payment",
        headers={**h, **idem_pay},
        json={"payment_status": "paid", "payment_method": "upi"},
    )
    assert p1.status_code == 200 and p2.status_code == 200
    assert p2.headers.get("Idempotency-Replayed") == "true"

    dash_html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    for marker in ("varna_dash_outbox", "flushDashOutbox", "Internet OK", "Offline, printing continues", "If-None-Match", "visibilitychange"):
        assert marker in dash_html, marker
    admin_js = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "admin.js").read_text(encoding="utf-8")
    assert "pairing_code" in admin_js


def test_5a_request_id_logging_and_admin_alerts():
    """5a: Responses carry X-Request-ID and evaluate_health_alerts fires on high disk & offline agents > 10m."""
    from collections import namedtuple
    from datetime import datetime, timedelta
    from app.alerts import evaluate_health_alerts, _LAST_SENT
    from app.models import AgentHeartbeat, Shop

    r = requests.get(f"{BASE}/health", headers={"X-Request-ID": "trace-req-42"})
    assert r.status_code == 200
    assert r.headers.get("X-Request-ID") == "trace-req-42"

    r_auto = requests.get(f"{BASE}/health")
    assert r_auto.status_code == 200
    assert len(r_auto.headers.get("X-Request-ID", "")) >= 8

    # Verify disk >= 80% and offline agent > 10m trigger deduplicated admin alerts
    _LAST_SENT.clear()
    FakeUsage = namedtuple("usage", ["total", "used", "free"])
    sent_msgs: list[str] = []
    with _Session() as db:
        shop = db.query(Shop).filter(Shop.slug == "test-shop").first()
        hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop.id).first()
        stale_ts = datetime.utcnow() - timedelta(minutes=15)
        if hb:
            hb.last_seen = stale_ts
        else:
            db.add(AgentHeartbeat(shop_id=shop.id, last_seen=stale_ts, version="1.2.0", printer_names="[]"))
        db.commit()

        triggered = evaluate_health_alerts(
            db,
            disk_usage_fn=lambda _: FakeUsage(1000, 850, 150),
            sender=sent_msgs.append,
        )
        assert "disk_high" in triggered
        assert f"agent_offline_{shop.id}" in triggered
        assert len(sent_msgs) == 2

        # Cooldown suppresses immediate repeat
        triggered2 = evaluate_health_alerts(
            db,
            disk_usage_fn=lambda _: FakeUsage(1000, 850, 150),
            sender=sent_msgs.append,
        )
        assert triggered2 == []
        # Restore fresh heartbeat so later tests see online agent if needed
        hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop.id).first()
        hb.last_seen = datetime.utcnow()
        db.commit()


def test_5b_kill_switches_and_backup_migration_roundtrip(monkeypatch):
    """5b: Kill switches disable optional flows cleanly with simple fallback, and realistic data migration + rollback + backup roundtrip passes."""
    import pathlib
    import sys
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.config import settings

    client = TestClient(fastapi_app)
    monkeypatch.setattr(settings, "ENABLE_CHUNKED_UPLOAD", False)
    monkeypatch.setattr(settings, "ENABLE_OFFLINE_QUEUE", False)
    monkeypatch.setattr(settings, "ENABLE_AGENT_PREDOWNLOAD", False)

    cfg = client.get("/s/test-shop/config").json()
    assert cfg["enable_chunked_upload"] is False
    assert cfg["enable_offline_queue"] is False

    hb = client.post("/api/jobs/heartbeat", headers={"X-API-Key": TEST_API_KEY}, json={"version": "1.2.0"})
    assert hb.status_code == 200
    assert hb.json()["enable_agent_predownload"] is False

    # Realistic backup + migration + downgrade rollback verification
    scripts_dir = pathlib.Path(__file__).resolve().parent.parent.parent / "scripts"
    sys.path.insert(0, str(scripts_dir))
    from verify_backup_and_migration import verify_migration_and_rollback_and_backup

    res = verify_migration_and_rollback_and_backup()
    assert res["rollback_and_reupgrade"] == "ok"
    assert res["backup_bytes"] > 0

    for doc in ("PILOT.md", "RUNBOOK.md", "PAIRING_CHECKLIST.md", "SLOW_NETWORK_DESIGN.md"):
        p = pathlib.Path(__file__).resolve().parent.parent.parent / "docs" / doc
        assert p.exists() and p.stat().st_size > 200, doc


def test_1_idempotency_race_multiprocess_12_concurrent(tmp_path):
    """Item 1: 12 concurrent requests across --workers 2 must claim Idempotency-Key atomically and execute once."""
    import hashlib
    import io
    import pathlib
    import socket
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    import pypdf
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from app.models import AuditLog, Job, JobFile, PricingRule, Shop, User

    backend_dir = pathlib.Path(__file__).resolve().parent.parent
    pg_url = os.environ.get("TEST_POSTGRES_URL", "").strip()
    db_url = pg_url if pg_url else f"sqlite:///{(tmp_path / 'race.db').as_posix()}"
    up_dir = str(tmp_path / "uploads")

    env = {
        **os.environ,
        "DATABASE_URL": db_url,
        "UPLOAD_DIR": up_dir,
        "SECRET_KEY": "race-test-secret-key-32bytes-min",
    }
    mig = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
    )
    assert mig.returncode == 0, mig.stdout + mig.stderr

    eng = create_engine(db_url, connect_args={"check_same_thread": False} if db_url.startswith("sqlite") else {})
    Sess = sessionmaker(bind=eng)
    db = Sess()
    # Clean any leftovers if using shared Postgres test container
    for tbl in ("idempotency_keys", "audit_log", "commission_ledger", "job_files", "jobs", "shop_token_counters", "pricing_rules", "users", "shops"):
        if tbl == "shop_token_counters":
            db.execute(text("DELETE FROM shop_token_counters"))
        else:
            db.execute(text(f"DELETE FROM {tbl}"))
    db.commit()

    shop = Shop(
        name="Race Shop",
        slug="race-shop",
        owner_email="race@varna.local",
        api_key=secrets.token_hex(32),
        is_active=True,
        commission_pct=5.0,
    )
    db.add(shop)
    db.flush()
    shop_id = shop.id
    db.add(User(email="race@varna.local", hashed_password=hash_password("racepass"), role="shop_owner", shop_id=shop_id, is_active=True))
    db.add(PricingRule(shop_id=shop_id, color_mode="bw", sides="single", paper_size="A4", price_per_page=1.5, is_active=True))
    db.commit()
    db.close()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    srv_log_path = tmp_path / "uvicorn.log"
    srv_log_f = open(srv_log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--workers", "2"],
        cwd=str(backend_dir),
        env=env,
        stdout=srv_log_f,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                if requests.get(f"{base_url}/health", timeout=1).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.15)
        else:
            raise AssertionError("Multi-worker uvicorn did not become healthy")

        def _fire_12(fn):
            barrier = threading.Barrier(12)
            def _one(idx: int):
                barrier.wait(timeout=10)
                return fn(idx)
            with ThreadPoolExecutor(max_workers=12) as pool:
                return list(pool.map(_one, range(12)))

        # 1. 12 simultaneous POST /jobs with same Idempotency-Key -> exactly 1 order!
        job_body = {
            "customer_name": "Race User",
            "customer_phone": "9876500001",
            "payment_method": "counter",
            "files": [_up_pdf(2, slug="race-shop", base=base_url)],
        }
        job_hdrs = {"Idempotency-Key": "race-create-job-1"}
        res_jobs = _fire_12(lambda _i: requests.post(f"{base_url}/s/race-shop/jobs", json=job_body, headers=job_hdrs, timeout=15))
        assert all(r.status_code == 200 for r in res_jobs), [(r.status_code, r.text) for r in res_jobs]
        job_ids = {r.json()["job_id"] for r in res_jobs}
        tokens = {r.json()["token"] for r in res_jobs}
        assert len(job_ids) == 1 and len(tokens) == 1, f"Expected 1 job_id/token, got ids={job_ids}, tokens={tokens}"
        job_id = next(iter(job_ids))
        token = next(iter(tokens))

        # 2. 12 simultaneous POST /upload-chunk/init -> 1 upload_id
        pdf_buf = io.BytesIO()
        pw = pypdf.PdfWriter()
        pw.add_blank_page(200, 200)
        pw.write(pdf_buf)
        pdf_bytes = pdf_buf.getvalue()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

        init_hdrs = {"Idempotency-Key": "race-chunk-init-1"}
        res_init = _fire_12(lambda _i: requests.post(
            f"{base_url}/s/race-shop/upload-chunk/init",
            json={"filename": "race.pdf", "total_size": len(pdf_bytes), "file_sha256": pdf_sha},
            headers=init_hdrs,
            timeout=15,
        ))
        assert all(r.status_code == 200 for r in res_init), [(r.status_code, r.text) for r in res_init]
        upload_ids = {r.json()["upload_id"] for r in res_init}
        assert len(upload_ids) == 1, f"Expected 1 upload_id, got {upload_ids}"
        upload_id = next(iter(upload_ids))

        # Upload chunk 0 once, then 12 simultaneous POST /complete -> 1 JobFile
        r_put = requests.put(f"{base_url}/s/race-shop/upload-chunk/{upload_id}/0", data=pdf_bytes, timeout=10)
        assert r_put.status_code == 200
        done_hdrs = {"Idempotency-Key": "race-chunk-done-1"}
        res_done = _fire_12(lambda _i: requests.post(
            f"{base_url}/s/race-shop/upload-chunk/{upload_id}/complete",
            json={"total_chunks": 1, "file_sha256": pdf_sha},
            headers=done_hdrs,
            timeout=15,
        ))
        assert all(r.status_code == 200 for r in res_done), [(r.status_code, r.text) for r in res_done]
        jf_ids = {r.json()["job_file_id"] for r in res_done}
        assert len(jf_ids) == 1, f"Expected 1 job_file_id, got {jf_ids}"

        # 3. 12 simultaneous pay-intent -> 1 AuditLog
        pi_hdrs = {"Idempotency-Key": "race-pay-intent-1"}
        res_pi = _fire_12(lambda _i: requests.post(
            f"{base_url}/s/race-shop/jobs/{token}/pay-intent",
            json={"phone": "9876500001", "method": "upi", "utr": "123456789012"},
            headers=pi_hdrs,
            timeout=15,
        ))
        assert all(r.status_code == 200 for r in res_pi), [(r.status_code, r.text) for r in res_pi]

        # 4. 12 simultaneous dashboard priority PATCH -> 1 AuditLog
        staff_tok = requests.post(
            f"{base_url}/api/dashboard/auth/login",
            json={"email": "race@varna.local", "password": "racepass"},
            timeout=10,
        ).json()["access_token"]
        dash_hdrs = {"Authorization": f"Bearer {staff_tok}", "Idempotency-Key": "race-dash-prio-1"}
        res_prio = _fire_12(lambda _i: requests.patch(
            f"{base_url}/api/dashboard/jobs/{job_id}/priority",
            json={"priority": 2},
            headers=dash_hdrs,
            timeout=15,
        ))
        assert all(r.status_code == 200 for r in res_prio), [(r.status_code, r.text) for r in res_prio]

        db2 = Sess()
        try:
            assert db2.query(Job).filter(Job.shop_id == shop_id).count() == 1
            assert db2.query(JobFile).filter(JobFile.shop_id == shop_id, JobFile.original_filename == "race.pdf").count() == 1
            assert db2.query(AuditLog).filter(AuditLog.job_id == job_id, AuditLog.action == "customer_pay_intent").count() == 1
            assert db2.query(AuditLog).filter(AuditLog.job_id == job_id, AuditLog.action == "priority_change").count() == 1
        finally:
            db2.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv_log_f.close()
        eng.dispose()


def test_2_one_time_pairing_code_security():
    """Item 2: Pairing codes are random >=8 chars (no lookalikes), hashed, expire in 15m, burned on use, lockout after 5 failures, non-ASCII 401, 1000 guesses hit 429."""
    from datetime import datetime, timedelta
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app.models import Shop
    from app import ratelimit

    client = TestClient(fastapi_app)
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert login.status_code == 200
    dash_h = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. Non-ASCII input returns 401, never 500
    for bad in ("PQ-1-ТЕСТ1234", "પ્રિન્ટ123", "PQ-1-café1234"):
        r_nonascii = client.post("/api/jobs/pair", json={"pairing_code": bad})
        assert r_nonascii.status_code == 401, f"Non-ASCII returned {r_nonascii.status_code}: {r_nonascii.text}"

    # 2. On-demand code generation: random, >=8 secret chars, no look-alikes (0, O, 1, I, L), stored hashed
    r_gen1 = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h)
    assert r_gen1.status_code == 200, r_gen1.text
    code1 = r_gen1.json()["pairing_code"]
    r_gen2 = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h)
    assert r_gen2.status_code == 200
    code2 = r_gen2.json()["pairing_code"]
    assert code1 != code2, "Pairing codes must be random, not deterministic"
    secret_part = "".join(code2.split("-")[2:])
    assert len(secret_part) >= 8
    assert not any(c in secret_part for c in "01ILO"), f"Look-alike character in {secret_part}"

    db = _Session()
    try:
        shop = db.query(Shop).filter(Shop.slug == "test-shop").first()
        assert shop.pairing_code_hash and secret_part not in shop.pairing_code_hash
        assert shop.pairing_code_expires_at is not None
    finally:
        db.close()

    # 3. Valid code works once and is burned on first use (reuse -> 401)
    r_ok = requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": code2})
    assert r_ok.status_code == 200 and len(r_ok.json()["api_key"]) == 64
    _restore_test_shop_key()
    r_reuse = requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": code2})
    assert r_reuse.status_code == 401, f"Reused pairing code returned {r_reuse.status_code}"

    # 4. Expired code (>15m) returns 401
    code3 = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h).json()["pairing_code"]
    db = _Session()
    try:
        shop = db.query(Shop).filter(Shop.slug == "test-shop").first()
        shop.pairing_code_expires_at = datetime.utcnow() - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": code3}).status_code == 401

    # 5. Admin on-demand code & 5-failure lockout + 1000 wrong guesses -> 429
    code4 = requests.post(f"{BASE}/api/admin/shops/1/pairing-code", headers=dash_h).json()["pairing_code"]
    assert code4.startswith("PQ-1-")
    ratelimit._BUCKETS.clear()
    statuses = [client.post("/api/jobs/pair", json={"pairing_code": f"PQ-1-ZZZZ{i:04d}"}).status_code for i in range(1000)]
    assert 429 in statuses, f"Expected 429 in 1000 wrong guesses, got {set(statuses)}"
    assert statuses[4] == 429 or statuses[5] == 429, f"Expected per-shop lockout by 5-6th attempt, got {statuses[:10]}"

    # Clean up rate limit & lockout state for downstream tests
    ratelimit._BUCKETS.clear()
    from app.models import PairingLockout
    db = _Session()
    try:
        shop = db.query(Shop).filter(Shop.slug == "test-shop").first()
        shop.pairing_failed_attempts = 0
        shop.pairing_locked_until = None
        db.query(PairingLockout).delete()
        db.commit()
    finally:
        db.close()


def test_5_pinned_requirements_and_pg_driver_normalization():
    """Item 5: All dependencies are pinned with == and postgresql:// normalizes to postgresql+psycopg2://."""
    import pathlib
    from app.config import Settings

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    for req_file in (
        root / "backend" / "requirements.txt",
        root / "backend" / "requirements-dev.txt",
        root / "agent" / "requirements_agent.txt",
    ):
        lines = [
            ln.strip()
            for ln in req_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert lines, f"{req_file} is empty"
        for ln in lines:
            pkg_part = ln.split(";", 1)[0].strip()
            assert "==" in pkg_part and ">=" not in pkg_part and "<" not in pkg_part, (
                f"Unpinned dependency in {req_file.name}: {ln}"
            )

    s1 = Settings(DATABASE_URL="postgresql://user:pass@db:5432/varna", SECRET_KEY="x" * 32)
    s2 = Settings(DATABASE_URL="postgres://user:pass@db:5432/varna", SECRET_KEY="x" * 32)
    assert s1.DATABASE_URL == "postgresql+psycopg2://user:pass@db:5432/varna"
    assert s2.DATABASE_URL == "postgresql+psycopg2://user:pass@db:5432/varna"


def test_6_ops_upgrade_abort_and_offsite_backup():
    """Item 6: upgrade.sh must abort if backup fails (unless --first-install), and off-server backup is scripted/documented."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    upg = (root / "scripts" / "upgrade.sh").read_text(encoding="utf-8")
    assert "|| echo" not in upg, "upgrade.sh must not ignore backup failure"
    assert "--first-install" in upg
    bkp = (root / "scripts" / "backup.sh").read_text(encoding="utf-8")
    assert "OFFSITE_" in bkp
    runbook = (root / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "Off-Server Backup" in runbook or "off-server" in runbook.lower()
    rst = (root / "scripts" / "restore_test.sh").read_text(encoding="utf-8")
    assert "DROP DATABASE IF EXISTS ${RESTORE_DB}; CREATE DATABASE" not in rst


def test_7_settled_reprint_and_reject_unverified_file_orders():
    """Item 7: Settled jobs allow reprint without changing commission; orders without uploaded job_file_id are rejected (422)."""
    import io
    import pathlib
    import pypdf
    from app.models import CommissionLedger, Settlement

    # 1. Orders with no uploaded file or missing job_file_id must be rejected (422)
    r_empty = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={"customer_name": "NoFiles", "customer_phone": "9876543211", "files": []},
    )
    assert r_empty.status_code == 422, f"Empty files got {r_empty.status_code}"

    r_fake = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={
            "customer_name": "SpoofPages",
            "customer_phone": "9876543211",
            "files": [{"page_count": 10, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}],
        },
    )
    assert r_fake.status_code == 422, f"Order with no job_file_id got {r_fake.status_code}: {r_fake.text}"

    # 2. Upload a real 2-page PDF, collect + settle, then reprint -> 200 without changing settled commission
    admin_tok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"}).json()["access_token"]
    admin_h = {"Authorization": f"Bearer {admin_tok}"}
    slug = f"settle-reprint-{secrets.token_hex(4)}"
    sc = requests.post(f"{BASE}/api/admin/shops", headers=admin_h, json={"name": "Reprint Settled", "slug": slug, "owner_email": f"{slug}@varna.local", "commission_pct": 10.0}).json()
    sid = sc["id"]
    shop_tok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": f"{slug}@varna.local", "password": sc["temp_password"]}).json()["access_token"]
    shop_h = {"Authorization": f"Bearer {shop_tok}"}

    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.add_blank_page(595, 842)
    w.write(buf)
    up = requests.post(f"{BASE}/s/{slug}/upload-file", files={"file": ("doc.pdf", buf.getvalue(), "application/pdf")}).json()
    jf_id, jf_sec = up["job_file_id"], up["upload_secret"]
    for _ in range(25):
        if requests.get(f"{BASE}/s/{slug}/files/{jf_id}", params={"secret": jf_sec}).json()["upload_status"] == "ready":
            break
        time.sleep(0.1)

    job_res = requests.post(
        f"{BASE}/s/{slug}/jobs",
        json={"customer_name": "Settled Reprint", "customer_phone": "9876543212", "files": [{"job_file_id": jf_id, "upload_secret": jf_sec, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}]},
    )
    assert job_res.status_code == 200
    jid = job_res.json()["job_id"]
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    settle = requests.post(f"{BASE}/api/admin/shops/{sid}/settle-commission", headers=admin_h).json()
    orig_comm = settle["settled_amount"]
    assert orig_comm > 0

    # Reprint in settled period -> 200!
    rep = requests.post(f"{BASE}/api/dashboard/jobs/{jid}/reprint", headers=shop_h)
    assert rep.status_code == 200, f"Settled reprint failed: {rep.status_code} {rep.text}"
    assert rep.json()["print_attempt"] == 2
    assert rep.json()["status"] == "queued"

    # Full print lifecycle transition after settled reprint succeeds and preserves settled ledger
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "printing"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "ready"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "cancelled"}).status_code == 409

    with _Session() as db:
        ledger = db.query(CommissionLedger).filter(CommissionLedger.job_id == jid).first()
        assert ledger.status == "settled" and ledger.commission_amount == pytest.approx(orig_comm)
        assert db.query(Settlement).filter(Settlement.shop_id == sid).one().total_commission == pytest.approx(orig_comm)

    # Rate-limit per-worker documentation check
    rl_src = (pathlib.Path(__file__).resolve().parent.parent / "app" / "ratelimit.py").read_text(encoding="utf-8")
    assert "per-worker" in rl_src.lower() or "per uvicorn worker" in rl_src.lower()


def test_2_pairing_normalization_and_per_ip_lockout():
    """Pairing accepts lowercase, spaces, no dashes; formatting mistakes don't count toward lockout; lockout is per-IP (not per-shop)."""
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    from app import ratelimit

    ratelimit._BUCKETS.clear()
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert login.status_code == 200
    dash_h = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def _client_with_ip(ip: str):
        async def _asgi(scope, receive, send):
            s = dict(scope)
            if s.get("type") == "http":
                s["client"] = (ip, 50000)
            await fastapi_app(s, receive, send)
        return TestClient(_asgi)

    owner_client = _client_with_ip("203.0.113.10")
    stranger_client = _client_with_ip("198.51.100.44")

    # 1. Accept codes in lowercase, spaces, and without dashes
    for transform in (
        lambda c: c.lower(),
        lambda c: c.replace("-", " ").lower(),
        lambda c: c.replace("-", ""),
        lambda c: c.replace("-", "").lower(),
        lambda c: f"  {c[:4].lower()}  {c[5:].replace('-', '   ')}  ",
    ):
        code = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h).json()["pairing_code"]
        variant = transform(code)
        r = owner_client.post("/api/jobs/pair", json={"pairing_code": variant})
        assert r.status_code == 200, f"Variant {variant!r} of {code!r} failed: {r.status_code} {r.text}"
        assert len(r.json()["api_key"]) == 64

    # 2. Formatting mistakes (wrong length, missing prefix, invalid chars, non-ASCII) do NOT count toward lockout
    fresh_code = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h).json()["pairing_code"]
    for bad_fmt in ("short", "pq-1-abc", "1-abcdefgh", "pq-1-ab!defgh", "pq-1-abcdefghi", "PQ-1-ТЕСТ1234"):
        r_fmt = owner_client.post("/api/jobs/pair", json={"pairing_code": bad_fmt})
        assert r_fmt.status_code == 401, f"Format error {bad_fmt!r} got {r_fmt.status_code}"
    # Plus 4 genuine wrong guesses (still < 5) followed by valid code must succeed!
    for i in range(4):
        assert owner_client.post("/api/jobs/pair", json={"pairing_code": f"PQ-1-ZZZZ000{i}"}).status_code == 401
    r_still_ok = owner_client.post("/api/jobs/pair", json={"pairing_code": fresh_code.lower()})
    assert r_still_ok.status_code == 200, f"Valid attempt blocked by formatting mistakes: {r_still_ok.status_code} {r_still_ok.text}"

    # 3. Stranger IP hammering 15 bad guesses locks out ONLY the stranger IP; real shop IP still pairs shop 1!
    shop_code = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=dash_h).json()["pairing_code"]
    stranger_statuses = [
        stranger_client.post("/api/jobs/pair", json={"pairing_code": f"PQ-1-XXXX{i:04d}"}).status_code
        for i in range(15)
    ]
    assert stranger_statuses[4] == 429 and stranger_statuses[-1] == 429, f"Stranger not locked out: {stranger_statuses}"

    r_owner = owner_client.post("/api/jobs/pair", json={"pairing_code": shop_code.replace("-", " ").lower()})
    assert r_owner.status_code == 200, f"Stranger blocked legitimate shop from pairing! got {r_owner.status_code} {r_owner.text}"
    assert len(r_owner.json()["api_key"]) == 64
    _restore_test_shop_key()

    ratelimit._BUCKETS.clear()
    from app.models import PairingLockout
    with _Session() as db:
        db.query(PairingLockout).delete()
        db.commit()


def test_3_compose_log_rotation_health_nolog_and_gzip_close_clean(caplog):
    """Compose defines 10m/3 log rotation per service; /health is not logged; GZipMiddleware closes gzip buffers cleanly."""
    import gc
    import logging
    import pathlib
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    compose_txt = (root / "docker-compose.yml").read_text(encoding="utf-8")
    for svc in ("db:", "migrate:", "api:", "worker:", "caddy:"):
        assert svc in compose_txt
    assert compose_txt.count('max-size: "10m"') >= 5 or compose_txt.count("max-size: 10m") >= 5, "Missing max-size 10m on all 5 services"
    assert compose_txt.count('max-file: "3"') >= 5 or compose_txt.count("max-file: 3") >= 5, "Missing max-file 3 on all 5 services"

    client = TestClient(fastapi_app)
    with caplog.at_level(logging.INFO):
        assert client.get("/health").status_code == 200
        assert client.get("/api/network-info").status_code == 200
    health_logs = [r.message for r in caplog.records if '"/health"' in r.message]
    net_logs = [r.message for r in caplog.records if '"/api/network-info"' in r.message]
    assert not health_logs, f"/health must not be logged, got: {health_logs}"
    assert net_logs, "Normal endpoints must still be logged"

    # Uvicorn access filter also suppresses /health records
    uv_acc = logging.getLogger("uvicorn.access")
    rec_health = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "GET", "/health", "1.1", 200), None)
    assert any(not f.filter(rec_health) for f in uv_acc.filters), "uvicorn.access filter must suppress /health"

    # GZipMiddleware on small responses must not raise ValueError("I/O operation on closed file") during GC
    unraisable_errors = []
    orig_hook = sys.unraisablehook
    def _spy_hook(args):
        if args.exc_type is ValueError and "closed file" in str(args.exc_value):
            unraisable_errors.append(str(args.exc_value))
        orig_hook(args)
    sys.unraisablehook = _spy_hook
    try:
        for _ in range(5):
            r = client.get("/health", headers={"Accept-Encoding": "gzip"})
            assert r.status_code == 200
        gc.collect()
    finally:
        sys.unraisablehook = orig_hook
    assert not unraisable_errors, f"GZip leaked unclosed gzip file: {unraisable_errors}"


def test_4_runbook_first_deploy_checklist():
    """docs/RUNBOOK.md includes exact first-deploy checklist: real secrets, ENABLE_SEED off, test alert, restore test."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    rb = (root / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "## 0. First-Deploy Checklist" in rb or "First-Deploy Checklist" in rb
    for needle in ("SECRET_KEY", "POSTGRES_PASSWORD", "ENABLE_SEED=false", "send_admin_alert", "restore_test.sh"):
        assert needle in rb, f"docs/RUNBOOK.md missing {needle!r}"


def test_non_ascii_input_never_500s():
    """Robustness: odd characters in secrets / API keys / phones must give a 4xx, never a server error."""
    f = _up_pdf(2)
    r = requests.post(
        f"{BASE}/s/test-shop/jobs",
        json={"customer_name": "Unicode Check", "customer_phone": "9876543299", "files": [f]},
    )
    assert r.status_code == 200, r.text
    tok = r.json()["token"]

    # file secret
    res = requests.get(f"{BASE}/s/test-shop/files/{f['job_file_id']}", params={"secret": "é\u0000ü€"})
    assert 400 <= res.status_code < 500, res.status_code
    # webhook API key (header values arrive as latin-1 text)
    res = requests.post(
        f"{BASE}/api/upi-webhook/test-shop",
        json={"raw_text": "nothing"},
        headers={"X-Webhook-Secret": "é".encode("latin-1")},
    )
    assert res.status_code == 401, res.status_code
    # thumbnail signature
    res = requests.get(f"{BASE}/s/test-shop/files/{f['job_file_id']}/thumbnail", params={"secret": "é", "exp": 9999999999, "sig": "é"})
    assert res.status_code < 500, res.status_code
    # pay-intent / my-orders with non-ASCII phone: rejected cleanly
    res = requests.post(f"{BASE}/s/test-shop/jobs/{tok}/pay-intent", json={"method": "upi", "utr": "1", "phone": "ఫోన్"})
    assert 400 <= res.status_code < 500, res.status_code
    res = requests.post(f"{BASE}/s/test-shop/my-orders", json={"orders": [{"token": tok, "phone": "ఫోన్"}]})
    assert res.status_code == 200 and res.json()["orders"] == []

    # Customers typing their number with native digits still match their own order
    res = requests.post(
        f"{BASE}/s/test-shop/my-orders",
        json={"orders": [{"token": tok, "phone": "٩٨٧٦٥٤٣٢٩٩"}]},
    )
    assert res.status_code == 200 and len(res.json()["orders"]) == 1


def test_page_range_friendly_inputs():
    """'all', spaces, and typographic dashes are accepted the way a customer would type them."""
    f = _up_pdf(10)

    def total(**kw):
        r = requests.post(f"{BASE}/s/test-shop/price-preview", json={"files": [{**f, **kw}]})
        assert r.status_code == 200, (kw, r.status_code, r.text)
        return r.json()["total_price"]

    full = total()
    assert total(page_range="all") == full
    assert total(page_range="ALL ") == full
    assert total(page_range=" 1 - 10 ") == full
    assert total(page_range="1–10") == full        # en dash
    assert total(page_range="1—10") == full        # em dash
    assert total(page_range="1–5") == total(page_range="1-5")
    for bad in ("10-1", "0", "abc", "1-"):
        r = requests.post(f"{BASE}/s/test-shop/price-preview", json={"files": [{**f, "page_range": bad}]})
        assert r.status_code == 422, (bad, r.status_code)


# ===========================================================================
# Multi-printer (backend): heartbeat upsert, routing config, queue override, printed_on
# ===========================================================================

def _new_shop(tag: str) -> dict:
    """An isolated shop (own API key, owner login, A4 B&W price) so printer tests never disturb other tests."""
    import secrets
    from app.models import Shop, User, PricingRule
    from app.auth import hash_password

    slug = f"mp-{tag}-{secrets.token_hex(3)}"
    key = secrets.token_hex(32)
    email = f"{slug}@varna.local"
    db = _Session()
    try:
        shop = Shop(name=f"MP {tag}", slug=slug, owner_email=email, api_key=key, is_active=True, commission_pct=5.0)
        db.add(shop)
        db.flush()
        db.add(User(email=email, hashed_password=hash_password("pw12345678"), role="shop_owner", shop_id=shop.id, is_active=True))
        db.add(PricingRule(shop_id=shop.id, color_mode="bw", sides="single", paper_size="A4", price_per_page=1.5, is_active=True))
        db.commit()
        sid = shop.id
    finally:
        db.close()
    return {"slug": slug, "key": key, "id": sid, "email": email, "password": "pw12345678"}


def _hb(shop: dict, printers=..., **extra):
    body = {"version": "test", "printer_names": [], **extra}
    if printers is not ...:
        body["printers"] = printers
    return requests.post(f"{BASE}/api/jobs/heartbeat", json=body, headers={"X-API-Key": shop["key"]})


def _printer_rows(shop_id: int) -> dict:
    from app.models import ShopPrinter
    db = _Session()
    try:
        return {p.os_name: p for p in db.query(ShopPrinter).filter(ShopPrinter.shop_id == shop_id).order_by(ShopPrinter.id).all()}
    finally:
        db.close()


MP_THREE = [
    {"name": "HP LaserJet", "ok": True, "faults": [], "color": False, "a3": False, "duplex": True},
    {"name": "Canon Colour", "ok": False, "faults": ["Out of Paper"], "color": True, "a3": True, "duplex": False},
    {"name": "Microsoft Print to PDF", "ok": True, "faults": [], "virtual": True},
]


def test_mp_heartbeat_creates_printers_and_returns_routing_config():
    shop = _new_shop("create")
    r = _hb(shop, MP_THREE)
    assert r.status_code == 200, r.text
    cfg = r.json()["printers_config"]
    # the virtual PDF printer is stored but switched off, so it is not offered for real orders
    assert [c["os_name"] for c in cfg] == ["HP LaserJet", "Canon Colour"]
    hp, canon = cfg
    assert hp["default"] is True and canon["default"] is False          # first real printer is the main one
    assert hp["color"] is False and hp["bw"] is True and hp["paper_sizes"] == ["A4"] and hp["duplex"] is True
    assert canon["color"] is True and canon["paper_sizes"] == ["A4", "A3"]
    rows = _printer_rows(shop["id"])
    assert set(rows) == {"HP LaserJet", "Canon Colour", "Microsoft Print to PDF"}
    assert rows["Microsoft Print to PDF"].is_enabled is False and rows["Microsoft Print to PDF"].is_virtual is True
    assert json.loads(rows["Canon Colour"].faults) == ["Out of Paper"]
    assert rows["HP LaserJet"].faults is None and rows["HP LaserJet"].online is True
    assert sum(1 for p in rows.values() if p.is_default) == 1


def test_mp_owner_edits_are_never_overwritten_by_heartbeats():
    from app.models import ShopPrinter
    shop = _new_shop("edits")
    assert _hb(shop, MP_THREE).status_code == 200
    db = _Session()
    try:  # owner customises everything in the dashboard
        hp = db.query(ShopPrinter).filter_by(shop_id=shop["id"], os_name="HP LaserJet").one()
        canon = db.query(ShopPrinter).filter_by(shop_id=shop["id"], os_name="Canon Colour").one()
        hp.display_name, hp.supports_color, hp.paper_sizes, hp.is_default = "Front desk", True, "A4,A5", False
        canon.is_enabled, canon.is_default, canon.supports_duplex = False, True, True
        db.commit()
    finally:
        db.close()
    # the agent now reports different capabilities and a new fault
    changed = [
        {"name": "HP LaserJet", "ok": False, "faults": ["Paper Jam"], "color": False, "a3": True, "duplex": False},
        {"name": "Canon Colour", "ok": True, "faults": [], "color": False, "a3": False, "duplex": False},
    ]
    assert _hb(shop, changed).status_code == 200
    rows = _printer_rows(shop["id"])
    hp, canon = rows["HP LaserJet"], rows["Canon Colour"]
    assert (hp.display_name, hp.supports_color, hp.paper_sizes) == ("Front desk", True, "A4,A5")
    assert canon.is_enabled is False and canon.supports_duplex is True
    assert json.loads(hp.faults) == ["Paper Jam"] and canon.faults is None   # only live status is refreshed
    # canon was the default but is switched off -> a still-enabled printer takes over (exactly one main printer)
    assert [p.os_name for p in rows.values() if p.is_default] == ["HP LaserJet"]


def test_mp_unplugged_printer_goes_offline_and_old_agents_change_nothing():
    shop = _new_shop("offline")
    assert _hb(shop, MP_THREE).status_code == 200
    # an old agent sends no `printers` key at all: nothing may change
    assert _hb(shop).status_code == 200
    assert all(p.online for p in _printer_rows(shop["id"]).values())
    # a new agent that no longer sees Canon marks it offline (row and settings are kept)
    assert _hb(shop, [MP_THREE[0], MP_THREE[2]]).status_code == 200
    rows = _printer_rows(shop["id"])
    assert rows["Canon Colour"].online is False and rows["HP LaserJet"].online is True
    # plugged back in
    assert _hb(shop, MP_THREE).status_code == 200
    assert _printer_rows(shop["id"])["Canon Colour"].online is True


def test_mp_heartbeat_input_is_sanitised_and_can_never_fail():
    shop = _new_shop("junk")
    many = [{"name": f"Printer {i}"} for i in range(25)]
    assert _hb(shop, many).status_code == 200
    assert len(_printer_rows(shop["id"])) == 20                          # capped

    shop = _new_shop("junk2")
    nasty = [
        None, 5, "text", [], {"nope": 1}, {"name": ""}, {"name": "   "}, {"name": 123},
        {"name": "HP\x00\n\tLaser Jet"},                              # control characters
        {"name": "HP Laser Jet"},                                          # same name after cleaning -> one row
        {"name": "X" * 500},                                               # too long
        {"name": "Faulty", "ok": False, "faults": "not a list"},
        {"name": "Many faults", "faults": [("F" * 300)] * 3 + [f"fault {i}" for i in range(10)]},
        {"name": "Odd flags", "color": "yes", "a3": 1, "duplex": "true", "virtual": "no"},
    ]
    r = _hb(shop, nasty)
    assert r.status_code == 200, r.text
    rows = _printer_rows(shop["id"])
    assert "HP Laser Jet" in rows and len([n for n in rows if "Laser" in n]) == 1
    assert any(len(n) == 200 for n in rows)
    assert json.loads(rows["Faulty"].faults) == ["Printer problem"]       # ok=False without a usable reason
    faults = json.loads(rows["Many faults"].faults)
    assert len(faults) == 5 and all(len(f) <= 100 for f in faults)
    odd = rows["Odd flags"]
    assert (odd.supports_color, odd.supports_duplex, odd.is_virtual, odd.paper_sizes) == (False, False, False, "A4")
    # a `printers` value of the wrong type is ignored, not an error
    for weird in ("not-a-list", {"a": 1}, 7, True):
        assert _hb(shop, weird).status_code == 200
    assert len(_printer_rows(shop["id"])) == len(rows)


def test_mp_concurrent_first_heartbeats_create_each_printer_once():
    from concurrent.futures import ThreadPoolExecutor
    shop = _new_shop("race")
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: _hb(shop, MP_THREE), range(16)))
    assert [r.status_code for r in results] == [200] * 16
    rows = _printer_rows(shop["id"])
    assert sorted(rows) == sorted(p["name"] for p in MP_THREE)            # no duplicates, no missing
    assert sum(1 for p in rows.values() if p.is_default) == 1


def test_mp_queue_shows_override_and_status_records_printed_on():
    from app.models import ShopPrinter, JobFile
    shop = _new_shop("queue")
    other = _new_shop("queue-other")
    assert _hb(shop, MP_THREE).status_code == 200

    def make_job(s, pages=1):
        f = _up_pdf(pages, slug=s["slug"])
        r = requests.post(f"{BASE}/s/{s['slug']}/jobs", json={"customer_name": "Printed On", "customer_phone": "9876500001", "files": [f]})
        assert r.status_code == 200, r.text
        return r.json()["job_id"]

    job_id, other_job = make_job(shop), make_job(other)
    h, oh = {"X-API-Key": shop["key"]}, {"X-API-Key": other["key"]}
    job = requests.get(f"{BASE}/api/jobs/{job_id}", headers=h).json()
    file_id = job["files"][0]["id"]
    assert job["files"][0]["printer_override"] is None and job["files"][0]["printed_on"] is None
    other_file = requests.get(f"{BASE}/api/jobs/{other_job}", headers=oh).json()["files"][0]["id"]

    canon_id = _printer_rows(shop["id"])["Canon Colour"].id
    db = _Session()
    try:
        db.query(JobFile).filter(JobFile.id == file_id).update({"printer_id": canon_id})
        db.commit()
    finally:
        db.close()
    shown = requests.get(f"{BASE}/api/jobs/{job_id}", headers=h).json()["files"][0]["printer_override"]
    assert shown == {"id": canon_id, "os_name": "Canon Colour"}

    junk = [
        {"file_id": file_id, "printer": "Canon\x00 Colour"},       # valid (control char cleaned)
        {"file_id": other_file, "printer": "HACK"},                  # another shop's file: ignored
        {"file_id": 999999, "printer": "Nobody"},                    # unknown file: ignored
        {"file_id": "abc", "printer": "x"}, {"file_id": True, "printer": "x"}, {"printer": "x"},
        "junk", None, 42,
    ]
    r = requests.patch(f"{BASE}/api/jobs/{job_id}/status", json={"status": "ready", "files_printed": junk}, headers=h)
    assert r.status_code == 200, r.text
    assert requests.get(f"{BASE}/api/jobs/{job_id}", headers=h).json()["files"][0]["printed_on"] == "Canon Colour"
    assert requests.get(f"{BASE}/api/jobs/{other_job}", headers=oh).json()["files"][0]["printed_on"] is None
    # a status update with a non-list files_printed is harmless
    r = requests.patch(f"{BASE}/api/jobs/{job_id}/status", json={"status": "ready", "files_printed": "oops"}, headers=h)
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Multi-printer (dashboard side): list / edit printers, per-file "print on"
# ---------------------------------------------------------------------------

def _login(shop: dict) -> dict:
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"], "password": shop["password"]})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _dash_printers(shop: dict, auth: dict) -> dict:
    """{os_name: printer dict} as the owner sees it."""
    r = requests.get(f"{BASE}/api/dashboard/printers", headers=auth)
    assert r.status_code == 200, r.text
    return {p["os_name"]: p for p in r.json()["printers"]}


def _mp_shop_with_printers(tag: str):
    shop = _new_shop(tag)
    assert _hb(shop, MP_THREE).status_code == 200
    return shop, _login(shop)


def _mp_job(shop: dict) -> tuple[int, int]:
    f = _up_pdf(1, slug=shop["slug"])
    r = requests.post(f"{BASE}/s/{shop['slug']}/jobs", json={"customer_name": "Dash Printer", "customer_phone": "9876500002", "files": [f]})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    file_id = requests.get(f"{BASE}/api/jobs/{job_id}", headers={"X-API-Key": shop["key"]}).json()["files"][0]["id"]
    return job_id, file_id


def test_mp_dash_list_shows_status_and_is_tenant_isolated():
    from app.models import ShopPrinter
    shop, auth = _mp_shop_with_printers("dlist")
    other, other_auth = _mp_shop_with_printers("dlist-other")
    assert requests.get(f"{BASE}/api/dashboard/printers").status_code in (401, 403)

    mine = _dash_printers(shop, auth)
    assert set(mine) == {"HP LaserJet", "Canon Colour", "Microsoft Print to PDF"}
    assert mine["HP LaserJet"]["status"] == "ready" and mine["HP LaserJet"]["name"] == "HP LaserJet"
    assert mine["Canon Colour"]["status"] == "problem" and mine["Canon Colour"]["faults"] == ["Out of Paper"]
    assert mine["Microsoft Print to PDF"]["is_enabled"] is False
    body = requests.get(f"{BASE}/api/dashboard/printers", headers=auth).json()
    assert body["printers_enabled"] == 2
    assert body["printers_summary"] == "Canon Colour: Out of Paper"
    # nothing of the other shop leaks (ids differ, and each shop sees only its own rows)
    mine_ids = {p["id"] for p in mine.values()}
    assert mine_ids.isdisjoint({p["id"] for p in _dash_printers(other, other_auth).values()})

    # a printer not heard from for > 10 minutes shows as not connected
    from datetime import datetime, timedelta
    db = _Session()
    try:
        db.query(ShopPrinter).filter_by(shop_id=shop["id"], os_name="HP LaserJet").update({"last_seen_at": datetime.utcnow() - timedelta(minutes=11)})
        db.commit()
    finally:
        db.close()
    body = requests.get(f"{BASE}/api/dashboard/printers", headers=auth).json()
    assert {p["os_name"]: p["status"] for p in body["printers"]}["HP LaserJet"] == "not_connected"
    assert body["printers_summary"] == "HP LaserJet not connected; Canon Colour: Out of Paper"


def test_mp_dash_edit_printer_and_audit_log():
    from app.models import AuditLog
    shop, auth = _mp_shop_with_printers("dedit")
    ids = {n: p["id"] for n, p in _dash_printers(shop, auth).items()}
    url = f"{BASE}/api/dashboard/printers/{ids['HP LaserJet']}"

    r = requests.patch(url, json={"display_name": "  Front \x00 desk\n printer  ", "supports_color": True, "paper_sizes": "a4, A3 ,junk!!, a4"}, headers=auth)
    assert r.status_code == 200, r.text
    hp = {p["os_name"]: p for p in r.json()["printers"]}["HP LaserJet"]
    assert hp["display_name"] == "Front desk printer" and hp["name"] == "Front desk printer"
    assert hp["supports_color"] is True and hp["paper_sizes"] == ["A4", "A3"]
    # name longer than 60 chars is capped; an empty name or the OS name itself goes back to the OS name
    r = requests.patch(url, json={"display_name": "N" * 100}, headers=auth)
    assert len({p["os_name"]: p for p in r.json()["printers"]}["HP LaserJet"]["display_name"]) == 60
    for blank in ("", "   ", None, "HP LaserJet"):
        r = requests.patch(url, json={"display_name": blank}, headers=auth)
        hp = {p["os_name"]: p for p in r.json()["printers"]}["HP LaserJet"]
        assert hp["display_name"] is None and hp["name"] == "HP LaserJet"

    # the edit survives the next heartbeat (agent reports different capabilities)
    requests.patch(url, json={"display_name": "Front desk", "supports_color": True}, headers=auth)
    assert _hb(shop, [{"name": "HP LaserJet", "ok": True, "color": False, "a3": False}, MP_THREE[1], MP_THREE[2]]).status_code == 200
    hp = _dash_printers(shop, auth)["HP LaserJet"]
    assert hp["display_name"] == "Front desk" and hp["supports_color"] is True

    db = _Session()
    try:
        logs = db.query(AuditLog).filter(AuditLog.shop_id == shop["id"], AuditLog.action == "printer_update").all()
        assert logs and "Front desk" in "".join(l.detail for l in logs)
    finally:
        db.close()


def test_mp_dash_edit_guards_keep_the_shop_printable():
    shop, auth = _mp_shop_with_printers("dguard")
    printers = _dash_printers(shop, auth)
    hp, canon, pdf = (printers[n]["id"] for n in ("HP LaserJet", "Canon Colour", "Microsoft Print to PDF"))
    patch = lambda pid, body: requests.patch(f"{BASE}/api/dashboard/printers/{pid}", json=body, headers=auth)

    # never switch off the last enabled printer
    assert patch(canon, {"is_enabled": False}).status_code == 200
    r = patch(hp, {"is_enabled": False})
    assert r.status_code == 422 and "at least one" in r.json()["detail"].lower()
    assert _dash_printers(shop, auth)["HP LaserJet"]["is_enabled"] is True
    # the main printer cannot be un-set directly, nor be switched off in the same breath
    assert patch(hp, {"is_default": False}).status_code == 422
    assert patch(canon, {"is_default": True, "is_enabled": False}).status_code == 422
    # a printer that does neither b&w nor colour is useless
    assert patch(hp, {"supports_color": False, "supports_bw": False}).status_code == 422
    assert patch(hp, {"supports_bw": False}).status_code == 422          # HP has no colour, so this would leave nothing
    now = _dash_printers(shop, auth)["HP LaserJet"]
    assert now["supports_bw"] is True, "a rejected edit must change nothing"
    # junk types are rejected, not coerced
    for bad in ({"is_enabled": "yes"}, {"supports_color": 1}, {"display_name": 5}, {"is_default": "true"}):
        assert patch(hp, bad).status_code == 422, bad
    assert patch(99999999, {"is_enabled": True}).status_code == 404

    # making a switched-off printer the main one switches it on and moves the star
    r = patch(canon, {"is_default": True})
    assert r.status_code == 200
    after = {p["os_name"]: p for p in r.json()["printers"]}
    assert after["Canon Colour"]["is_enabled"] and after["Canon Colour"]["is_default"]
    assert [n for n, p in after.items() if p["is_default"]] == ["Canon Colour"]
    # switching the main printer off hands the star to another enabled printer
    assert patch(canon, {"is_enabled": False}).status_code == 200
    after = _dash_printers(shop, auth)
    assert [n for n, p in after.items() if p["is_default"]] == ["HP LaserJet"]


def test_mp_dash_cannot_touch_another_shops_printers_or_files():
    from app.models import ShopPrinter
    a, a_auth = _mp_shop_with_printers("iso-a")
    b, b_auth = _mp_shop_with_printers("iso-b")
    a_ids = {n: p["id"] for n, p in _dash_printers(a, a_auth).items()}
    b_ids = {n: p["id"] for n, p in _dash_printers(b, b_auth).items()}
    # B edits A's printer -> 404, and nothing changed
    r = requests.patch(f"{BASE}/api/dashboard/printers/{a_ids['HP LaserJet']}", json={"display_name": "HACKED", "is_enabled": False}, headers=b_auth)
    assert r.status_code == 404
    assert _dash_printers(a, a_auth)["HP LaserJet"]["display_name"] is None
    # B points its own file at A's printer -> 404; A's job through B's login -> 404
    b_job, b_file = _mp_job(b)
    a_job, a_file = _mp_job(a)
    r = requests.patch(f"{BASE}/api/dashboard/jobs/{b_job}/files/{b_file}/printer", json={"printer_id": a_ids["HP LaserJet"]}, headers=b_auth)
    assert r.status_code == 404
    r = requests.patch(f"{BASE}/api/dashboard/jobs/{a_job}/files/{a_file}/printer", json={"printer_id": b_ids["HP LaserJet"]}, headers=b_auth)
    assert r.status_code == 404
    detail = requests.get(f"{BASE}/api/dashboard/queue/{a_job}", headers=a_auth).json()
    assert detail["files"][0]["printer_id"] is None


def test_mp_dash_file_printer_override_flow():
    from app.models import Job, JobFile
    shop, auth = _mp_shop_with_printers("dover")
    other, other_auth = _mp_shop_with_printers("dover-other")
    ids = {n: p["id"] for n, p in _dash_printers(shop, auth).items()}
    job_id, file_id = _mp_job(shop)
    _, other_file = _mp_job(other)
    url = f"{BASE}/api/dashboard/jobs/{job_id}/files/{file_id}/printer"

    q = requests.get(f"{BASE}/api/dashboard/queue", headers=auth)
    etag = q.headers["ETag"]
    assert requests.get(f"{BASE}/api/dashboard/queue", headers={**auth, "If-None-Match": etag}).status_code == 304

    r = requests.patch(url, json={"printer_id": ids["Canon Colour"]}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["printer_name"] == "Canon Colour" and r.json()["warning"] is None
    # the dashboard queue notices (ETag changed -> open dashboards refresh)
    q2 = requests.get(f"{BASE}/api/dashboard/queue", headers={**auth, "If-None-Match": etag})
    assert q2.status_code == 200 and q2.headers["ETag"] != etag
    detail = requests.get(f"{BASE}/api/dashboard/queue/{job_id}", headers=auth).json()["files"][0]
    assert detail["printer_id"] == ids["Canon Colour"] and detail["printer_name"] == "Canon Colour" and detail["printed_on"] is None
    # the agent sees the override by exact printer name
    agent_file = requests.get(f"{BASE}/api/jobs/{job_id}", headers={"X-API-Key": shop["key"]}).json()["files"][0]
    assert agent_file["printer_override"] == {"id": ids["Canon Colour"], "os_name": "Canon Colour"}

    # same value again is a harmless no-op; null puts it back on automatic
    assert requests.patch(url, json={"printer_id": ids["Canon Colour"]}, headers=auth).status_code == 200
    r = requests.patch(url, json={"printer_id": None}, headers=auth)
    assert r.status_code == 200 and r.json()["printer_id"] is None
    assert requests.get(f"{BASE}/api/dashboard/queue/{job_id}", headers=auth).json()["files"][0]["printer_id"] is None

    # rejected requests
    assert requests.patch(url, json={}, headers=auth).status_code == 422
    for junk in ("1", True, 1.5, [1], {"id": 1}):
        assert requests.patch(url, json={"printer_id": junk}, headers=auth).status_code == 422, junk
    assert requests.patch(url, json={"printer_id": ids["Microsoft Print to PDF"]}, headers=auth).status_code == 422   # switched off
    assert requests.patch(url, json={"printer_id": 99999999}, headers=auth).status_code == 404
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{job_id}/files/{other_file}/printer", json={"printer_id": ids["HP LaserJet"]}, headers=auth).status_code == 404
    assert requests.patch(f"{BASE}/api/dashboard/jobs/99999999/files/{file_id}/printer", json={"printer_id": None}, headers=auth).status_code == 404
    assert requests.patch(url, json={"printer_id": ids["HP LaserJet"]}).status_code in (401, 403)

    # a colour file sent to a black & white printer still goes through, with a plain warning
    db = _Session()
    try:
        db.query(JobFile).filter(JobFile.id == file_id).update({"color_mode": "color", "paper_size": "A3"})
        db.commit()
    finally:
        db.close()
    r = requests.patch(url, json={"printer_id": ids["HP LaserJet"]}, headers=auth)
    assert r.status_code == 200 and "black & white" in r.json()["warning"]

    # not while the order is printing
    db = _Session()
    try:
        db.query(Job).filter(Job.id == job_id).update({"status": "printing"})
        db.commit()
    finally:
        db.close()
    r = requests.patch(url, json={"printer_id": ids["Canon Colour"]}, headers=auth)
    assert r.status_code == 409
    assert requests.get(f"{BASE}/api/dashboard/queue/{job_id}", headers=auth).json()["files"][0]["printer_id"] == ids["HP LaserJet"]


def test_mp_dash_queue_carries_printer_summary_and_etag_follows_printers():
    shop, auth = _mp_shop_with_printers("dqueue")
    ids = {n: p["id"] for n, p in _dash_printers(shop, auth).items()}
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=auth)
    body = q.json()
    assert body["printers_enabled"] == 2 and body["printers_summary"] == "Canon Colour: Out of Paper"
    assert {p["os_name"] for p in body["printers"]} == {"HP LaserJet", "Canon Colour", "Microsoft Print to PDF"}
    etag = q.headers["ETag"]
    assert requests.get(f"{BASE}/api/dashboard/queue", headers={**auth, "If-None-Match": etag}).status_code == 304
    # a fault clears on the next heartbeat -> the dashboard's next poll is not a 304
    assert _hb(shop, [MP_THREE[0], {**MP_THREE[1], "ok": True, "faults": []}, MP_THREE[2]]).status_code == 200
    q2 = requests.get(f"{BASE}/api/dashboard/queue", headers={**auth, "If-None-Match": etag})
    assert q2.status_code == 200 and q2.json()["printers_summary"] == "All 2 printers ready"
    # owner switches one off -> summary talks about one printer
    assert requests.patch(f"{BASE}/api/dashboard/printers/{ids['Canon Colour']}", json={"is_enabled": False}, headers=auth).status_code == 200
    q3 = requests.get(f"{BASE}/api/dashboard/queue", headers=auth).json()
    assert q3["printers_enabled"] == 1 and q3["printers_summary"] == "Printer ready"


def test_mp_summary_text_variants():
    from datetime import datetime, timedelta
    from app import printers as pl
    from app.models import ShopPrinter
    now = datetime.utcnow()

    def mk(name, enabled=True, faults=None, online=True, age=0):
        return ShopPrinter(os_name=name, is_enabled=enabled, faults=json.dumps(faults) if faults else None,
                           online=online, last_seen_at=now - timedelta(minutes=age))
    assert pl.summary_text([], now) == ""
    assert pl.summary_text([mk("A", enabled=False)], now) == ""
    assert pl.summary_text([mk("A")], now) == "Printer ready"
    assert pl.summary_text([mk("A"), mk("B"), mk("C", enabled=False, faults=["x"])], now) == "All 2 printers ready"
    assert pl.summary_text([mk("A", faults=["Out of Paper", "Jam"])], now) == "A: Out of Paper"
    assert pl.summary_text([mk("A", online=False)], now) == "A not connected"
    assert pl.summary_text([mk("A", age=30), mk("B", faults=["Toner low"])], now) == "A not connected; B: Toner low"
    p = mk("Q")
    p.display_name = "Counter"
    assert pl.summary_text([p], now) == "Printer ready" and pl.summary_text([mk("Z", age=11)], now).startswith("Z not")


# ---------------------------------------------------------------------------
# Multi-printer: "why is this order waiting" (agent -> heartbeat -> dashboard queue)
# ---------------------------------------------------------------------------

def _queue_job(auth: dict, job_id: int) -> dict:
    jobs = requests.get(f"{BASE}/api/dashboard/queue", headers=auth).json()["jobs"]
    return next(j for j in jobs if j["id"] == job_id)


def test_mp_waiting_reason_flows_from_agent_to_queue():
    from datetime import datetime, timedelta
    from app.models import AgentHeartbeat, Job
    shop, auth = _mp_shop_with_printers("wait")
    other, other_auth = _mp_shop_with_printers("wait-other")
    job_id, _ = _mp_job(shop)
    other_job, _ = _mp_job(other)
    assert _queue_job(auth, job_id)["waiting_reason"] is None
    etag = requests.get(f"{BASE}/api/dashboard/queue", headers=auth).headers["ETag"]

    reasons = [{"job_id": job_id, "reason": "No printer set up for A3 colour\x00"},
               {"job_id": other_job, "reason": "belongs to another shop"},     # harmless: only this shop's jobs are looked up
               {"job_id": True, "reason": "bool id"}, {"job_id": "x", "reason": "str id"}, {"job_id": 5}, "junk", None]
    assert _hb(shop, MP_THREE, waiting=reasons).status_code == 200
    assert _queue_job(auth, job_id)["waiting_reason"] == "No printer set up for A3 colour"
    assert _queue_job(other_auth, other_job)["waiting_reason"] is None           # the other shop never sees it
    assert requests.get(f"{BASE}/api/dashboard/queue", headers={**auth, "If-None-Match": etag}).status_code == 200  # ETag changed

    # long reasons are capped, 25 entries are capped to 20
    many = [{"job_id": 1000 + i, "reason": "R" * 400} for i in range(25)] + [{"job_id": job_id, "reason": "R" * 400}]
    assert _hb(shop, MP_THREE, waiting=many).status_code == 200
    db = _Session()
    try:
        hb = db.query(AgentHeartbeat).filter_by(shop_id=shop["id"]).one()
        stored = json.loads(hb.waiting_jobs)
        assert len(stored) == 20 and all(len(w["reason"]) <= 120 for w in stored)
    finally:
        db.close()

    # a heartbeat without the key keeps the last reasons (old agents); an empty list clears them
    assert _hb(shop, MP_THREE, waiting=[{"job_id": job_id, "reason": "Canon Colour: Out of Paper"}]).status_code == 200
    assert _hb(shop, MP_THREE).status_code == 200
    assert _queue_job(auth, job_id)["waiting_reason"] == "Canon Colour: Out of Paper"
    for weird in ("text", {"a": 1}, 5):
        assert _hb(shop, MP_THREE, waiting=weird).status_code == 200              # wrong type: ignored, not an error
    assert _queue_job(auth, job_id)["waiting_reason"] == "Canon Colour: Out of Paper"
    assert _hb(shop, MP_THREE, waiting=[]).status_code == 200
    assert _queue_job(auth, job_id)["waiting_reason"] is None

    # only shown while the order is still queued, and not when the agent has gone quiet
    assert _hb(shop, MP_THREE, waiting=[{"job_id": job_id, "reason": "still waiting"}]).status_code == 200
    db = _Session()
    try:
        db.query(Job).filter(Job.id == job_id).update({"status": "printing"})
        db.commit()
        assert _queue_job(auth, job_id)["waiting_reason"] is None
        db.query(Job).filter(Job.id == job_id).update({"status": "queued"})
        db.query(AgentHeartbeat).filter_by(shop_id=shop["id"]).update({"last_seen": datetime.utcnow() - timedelta(minutes=3)})
        db.commit()
    finally:
        db.close()
    assert _queue_job(auth, job_id)["waiting_reason"] is None


def test_network_info_hides_lan_ip_in_production(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app as fastapi_app
    import app.network as network

    monkeypatch.setattr(network, "get_lan_ip", lambda: "192.168.1.77")
    client = TestClient(fastapi_app)

    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "BASE_URL", "")
    dev = client.get("/api/network-info").json()
    assert dev["lan_ip"] == "192.168.1.77" and dev["lan_url"].startswith("http://192.168.1.77")

    monkeypatch.setattr(settings, "APP_ENV", "production")
    prod = client.get("/api/network-info")
    assert prod.status_code == 200
    body = prod.json()
    assert body["lan_ip"] is None and body["lan_url"] is None
    assert "192.168.1.77" not in prod.text, "private LAN IP leaked in production"
    # behind the proxy the public host is still used
    fwd = client.get("/api/network-info", headers={"X-Forwarded-Host": "varna.example.com", "X-Forwarded-Proto": "https"}).json()
    assert fwd["effective_url"] == "https://varna.example.com" and fwd["lan_url"] is None


def test_admin_session_check_is_quiet_and_correct():
    """The admin page asks this on load; it must answer 200 (not 401) when signed out."""
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app

    c = TestClient(fastapi_app)
    r = c.get("/api/admin/session")
    assert r.status_code == 200 and r.json() == {"logged_in": False}
    c.cookies.set("varna_admin_session", "garbage.token.value")
    r = c.get("/api/admin/session")
    assert r.status_code == 200 and r.json() == {"logged_in": False}
    # real admin login sets the cookie -> logged in
    c2 = TestClient(fastapi_app)
    lr = c2.post("/api/admin/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert lr.status_code == 200, lr.text
    assert c2.get("/api/admin/session").json() == {"logged_in": True}
    c2.post("/api/admin/logout", headers={"X-Requested-With": "Varna"})
    assert c2.get("/api/admin/session").json() == {"logged_in": False}
    # shop staff are not admins
    assert c.get("/api/admin/shops").status_code in (401, 403)


def test_a_session_from_before_the_rename_still_works_and_new_ones_use_the_new_names():
    """The admin cookie and the security header used to carry the old product name. Someone who is still signed in
    (24 h) or has a tab open from before the upgrade must not be thrown out; nothing new is written under the old names."""
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app

    c = TestClient(fastapi_app)
    lr = c.post("/api/admin/login", json={"email": "admin@varna.local", "password": "admin123"})
    assert lr.status_code == 200, lr.text
    cookies = lr.headers.get_list("set-cookie")
    assert any(h.startswith("varna_admin_session=") and "Max-Age=86400" in h for h in cookies), cookies
    assert not any(h.startswith("printq_admin_session=") and "Max-Age=86400" in h for h in cookies), "never set under the old name"
    token = c.cookies.get("varna_admin_session")
    assert token

    old = TestClient(fastapi_app)
    old.cookies.set("printq_admin_session", token)
    assert old.get("/api/admin/session").json() == {"logged_in": True}, "the old cookie is still read"
    for header, expected in (("PrintQ", 404), ("Varna", 404), ("Something else", 403), (None, 403)):
        h = {"X-Requested-With": header} if header else {}
        got = old.post("/api/admin/shops/999999/settle-commission", headers=h).status_code
        assert got == expected, (header, got)

    out = old.post("/api/admin/logout")
    gone = " ".join(out.headers.get_list("set-cookie"))
    assert "varna_admin_session=" in gone and "printq_admin_session=" in gone, "logging out clears both names"


def test_shop_page_gets_its_own_config_before_the_page_scripts():
    """Regression: the page used to read the built-in 'test-shop' fallback, so every other
    shop's customers would have sent their orders to test-shop."""
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    import re

    shop = _new_shop("cfgshop")
    c = TestClient(fastapi_app)
    r = c.get(f"/s/{shop['slug']}", headers={"Accept": "text/html"})
    assert r.status_code == 200
    html = r.text
    pos_cfg = html.find("window.SHOP_CONFIG=")
    pos_main = html.find("const C = window.SHOP_CONFIG")
    pos_fallback = html.find("if (!window.SHOP_CONFIG)")
    assert pos_cfg != -1 and pos_main != -1 and pos_fallback != -1
    assert pos_cfg < pos_fallback < pos_main, "shop config must come before the fallback and the main script"
    m = re.search(r"window\.SHOP_CONFIG=(\{.*?\});</script>", html, re.S)
    import json as _json
    assert _json.loads(m.group(1))["shop_slug"] == shop["slug"]
    assert html.count("window.SHOP_CONFIG=") == 1


# ---------------------------------------------------------------------------
# Change password, forgot password (admin reset), failed-login limit
# ---------------------------------------------------------------------------
def _new_admin(tag: str) -> dict:
    """A separate platform admin, so password tests never touch the shared admin@varna.local login."""
    from app.models import User
    from app.auth import hash_password

    email = f"admin-{tag}-{secrets.token_hex(3)}@varna.local"
    db = _Session()
    try:
        db.add(User(email=email, hashed_password=hash_password("adminpw-1234"), role="admin", shop_id=None, is_active=True))
        db.commit()
    finally:
        db.close()
    return {"email": email, "password": "adminpw-1234"}


def _admin_session(admin: dict) -> "requests.Session":
    s = requests.Session()
    s.headers["X-Requested-With"] = "Varna"
    r = s.post(f"{BASE}/api/admin/login", json={"email": admin["email"], "password": admin["password"]})
    assert r.status_code == 200, r.text
    return s


def test_owner_can_change_password_and_old_sessions_end():
    shop = _new_shop("pwchange")
    old_auth = _login(shop)
    url = f"{BASE}/api/account/change-password"
    # wrong current password -> 400 (never 401: the dashboard would treat that as "session expired")
    r = requests.post(url, json={"current_password": "nope", "new_password": "brand-new-pw"}, headers=old_auth)
    assert r.status_code == 400 and "current password" in r.json()["detail"].lower()
    # bad new passwords are explained in plain words
    for bad, word in (("short", "8 characters"), (shop["password"], "different"), ("x" * 73, "too long"), (shop["email"], "email")):
        r = requests.post(url, json={"current_password": shop["password"], "new_password": bad}, headers=old_auth)
        assert r.status_code == 400 and word in r.json()["detail"], (bad, r.text)
    # nothing changed so far
    assert requests.get(f"{BASE}/api/dashboard/printers", headers=old_auth).status_code == 200

    r = requests.post(url, json={"current_password": shop["password"], "new_password": "brand-new-pw"}, headers=old_auth)
    assert r.status_code == 200 and r.json()["ok"], r.text
    new_auth = {"Authorization": f"Bearer {r.json()['access_token']}"}

    assert requests.get(f"{BASE}/api/dashboard/printers", headers=new_auth).status_code == 200, "this screen stays signed in"
    r_old = requests.get(f"{BASE}/api/dashboard/printers", headers=old_auth)
    assert r_old.status_code == 401 and "password was changed" in r_old.json()["detail"], "other devices must be signed out"
    bad_login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"], "password": shop["password"]})
    assert bad_login.status_code == 401
    good_login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"], "password": "brand-new-pw"})
    assert good_login.status_code == 200
    # signed-out callers cannot use it
    assert requests.post(url, json={"current_password": "a", "new_password": "b" * 9}).status_code == 401


def test_admin_changes_own_password_with_cookie_and_csrf_header():
    admin = _new_admin("chg")
    s = _admin_session(admin)
    url = f"{BASE}/api/account/change-password"
    # a cookie session must send the CSRF header like every other admin action
    no_hdr = requests.Session()
    no_hdr.cookies.update(s.cookies)
    assert no_hdr.post(url, json={"current_password": admin["password"], "new_password": "another-pw-9"}).status_code == 403

    r = s.post(url, json={"current_password": admin["password"], "new_password": "another-pw-9"})
    assert r.status_code == 200, r.text
    assert s.get(f"{BASE}/api/admin/session").json() == {"logged_in": True}, "this browser keeps its session"
    bad = requests.post(f"{BASE}/api/admin/login", json={"email": admin["email"], "password": admin["password"]})
    assert bad.status_code == 401
    ok = requests.post(f"{BASE}/api/admin/login", json={"email": admin["email"], "password": "another-pw-9"})
    assert ok.status_code == 200


def test_admin_can_reset_an_owner_password_and_owner_is_signed_out():
    shop = _new_shop("pwreset")
    owner_auth = _login(shop)
    admin = _admin_session(_new_admin("rst"))
    r = admin.post(f"{BASE}/api/admin/shops/{shop['id']}/reset-owner-password")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["owner_email"] == shop["email"] and len(body["temp_password"]) >= 12
    assert requests.get(f"{BASE}/api/dashboard/printers", headers=owner_auth).status_code == 401
    assert requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"], "password": shop["password"]}).status_code == 401
    ok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"], "password": body["temp_password"]})
    assert ok.status_code == 200
    # a shop owner cannot reset passwords; unknown shops are a clean 404
    new_owner_auth = {"Authorization": f"Bearer {ok.json()['access_token']}"}
    assert requests.post(f"{BASE}/api/admin/shops/{shop['id']}/reset-owner-password", headers=new_owner_auth).status_code in (401, 403)
    assert admin.post(f"{BASE}/api/admin/shops/999999/reset-owner-password").status_code == 404


def test_wrong_passwords_are_limited_but_good_ones_never_are():
    email = f"nobody-{secrets.token_hex(3)}@varna.local"
    statuses = [requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": email, "password": "wrong"}).status_code
                for _ in range(9)]
    assert statuses[:8] == [401] * 8 and statuses[8] == 429, statuses
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": email, "password": "wrong"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    # someone else on the same network is not locked out by that
    shop = _new_shop("limit-ok")
    for _ in range(3):
        assert requests.post(f"{BASE}/api/dashboard/auth/login",
                             json={"email": shop["email"], "password": shop["password"]}).status_code == 200


def test_login_limiter_counts_only_failures_and_clears_on_success():
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app import ratelimit as rl

    rl._BUCKETS.clear()
    req = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"), headers={})
    for _ in range(rl.LOGIN_FAIL_LIMIT - 1):
        rl.check_login_allowed(req, "A@x.in")
        rl.record_login_failure(req, "A@x.in")
    rl.check_login_allowed(req, "a@X.in")            # still allowed (and the e-mail is case-insensitive)
    rl.record_login_failure(req, "a@x.in")
    with pytest.raises(HTTPException) as ei:
        rl.check_login_allowed(req, "a@x.in")
    assert ei.value.status_code == 429
    rl.check_login_allowed(req, "someone-else@x.in")  # other accounts are fine
    rl.clear_login_failures(req, "a@x.in")
    rl.check_login_allowed(req, "a@x.in")
    # one IP spraying many accounts is stopped too
    rl._BUCKETS.clear()
    for i in range(rl.LOGIN_FAIL_IP_LIMIT):
        rl.record_login_failure(req, f"user{i}@x.in")
    with pytest.raises(HTTPException):
        rl.check_login_allowed(req, "brand-new@x.in")
    rl._BUCKETS.clear()


def test_admin_command_line_reset_works():
    import reset_admin_password

    admin = _new_admin("cli")
    who, new_pw = reset_admin_password.reset(admin["email"])
    assert who == admin["email"] and len(new_pw) >= 16
    assert requests.post(f"{BASE}/api/admin/login", json={"email": admin["email"], "password": admin["password"]}).status_code == 401
    assert requests.post(f"{BASE}/api/admin/login", json={"email": admin["email"], "password": new_pw}).status_code == 200
    with pytest.raises(SystemExit):
        reset_admin_password.reset("no-such-admin@varna.local")


def test_burst_of_simultaneous_requests_all_succeed():
    """Smoke test (SQLite). The real regression guard is tools/netsim/load_test.py on PostgreSQL: database work used to run on the event loop, so ~20 simultaneous requests used up the
    connection pool and the whole server froze until the 30 s pool timeout (500 shops would hit this daily)."""
    import concurrent.futures as cf

    shop = _new_shop("burst")
    auth = _login(shop)
    chunk = os.urandom(300 * 1024)

    def hit(i: int) -> int:
        if i % 3 == 0:
            return requests.get(f"{BASE}/api/dashboard/queue", headers=auth, timeout=25).status_code
        if i % 3 == 1:
            return requests.get(f"{BASE}/s/{shop['slug']}/config", timeout=25).status_code
        up = requests.post(f"{BASE}/s/{shop['slug']}/upload-chunk/init",
                           json={"filename": "b.pdf", "total_size": len(chunk), "chunk_size": 262144}, timeout=25)
        if up.status_code != 200:
            return up.status_code
        return requests.put(f"{BASE}/s/{shop['slug']}/upload-chunk/{up.json()['upload_id']}/0", data=chunk, timeout=25).status_code

    t0 = time.time()
    with cf.ThreadPoolExecutor(90) as ex:
        codes = list(ex.map(hit, range(270)))
    took = time.time() - t0
    assert set(codes) == {200}, {c: codes.count(c) for c in set(codes)}
    assert took < 40, f"server stalled: {took:.0f}s for 270 requests"


# ---------------------------------------------------------------------------
# Hands-free: the single "money received" tap also closes a ready order
# ---------------------------------------------------------------------------

def _agent_status(shop: dict, job_id: int, status: str, **extra):
    r = requests.patch(f"{BASE}/api/jobs/{job_id}/status", json={"status": status, **extra}, headers={"X-API-Key": shop["key"]})
    assert r.status_code == 200, r.text
    return r.json()


def _pay(auth: dict, job_id: int, status="paid", method="cash"):
    r = requests.patch(f"{BASE}/api/dashboard/jobs/{job_id}/payment",
                       json={"payment_status": status, "payment_method": method}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_paying_a_ready_order_marks_it_collected():
    from app.models import CommissionLedger
    shop = _new_shop("paycollect")
    auth = _login(shop)
    job_id, _ = _mp_job(shop)
    _agent_status(shop, job_id, "ready")
    _pay(auth, job_id, method="upi")
    assert _queue_job(auth, job_id)["status"] == "collected"
    db = _Session()
    try:
        row = db.query(CommissionLedger).filter(CommissionLedger.job_id == job_id).one()
        assert row.payment_method == "upi"
    finally:
        db.close()


def test_paying_before_the_print_is_ready_does_not_close_the_order():
    shop = _new_shop("payearly")
    auth = _login(shop)
    job_id, _ = _mp_job(shop)
    _pay(auth, job_id)
    assert _queue_job(auth, job_id)["status"] == "queued"


# ---------------------------------------------------------------------------
# "Your print is ready" phone buzz (Web Push)
# ---------------------------------------------------------------------------

_SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "keys": {"p256dh": "BPubKey_-x", "auth": "secret_-y"}}


def _subscribe(shop: dict, token: str, phone="9876500002", sub=_SUB, lang="en"):
    return requests.post(f"{BASE}/s/{shop['slug']}/jobs/{token}/notify-me",
                         json={"phone": phone, "subscription": sub, "lang": lang})


def _order_for_push(tag: str):
    shop = _new_shop(tag)
    job_id, _ = _mp_job(shop)
    token = requests.get(f"{BASE}/api/jobs/{job_id}", headers={"X-API-Key": shop["key"]}).json()["token_number"]
    return shop, job_id, token


def _capture_pushes(monkeypatch):
    from app import push
    sent = []
    monkeypatch.setattr(push, "webpush", lambda **kw: sent.append(kw))
    return sent


def _wait_for(sent: list, n: int):
    end = time.time() + 3
    while len(sent) < n and time.time() < end:
        time.sleep(0.02)
    time.sleep(0.15)          # catch an unwanted extra send
    assert len(sent) == n, sent


def test_push_key_is_a_stable_p256_public_key():
    import base64
    shop = _new_shop("pushkey")
    key = requests.get(f"{BASE}/s/{shop['slug']}/push-key").json()["key"]
    raw = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    assert len(raw) == 65 and raw[0] == 4
    assert requests.get(f"{BASE}/s/{shop['slug']}/push-key").json()["key"] == key


def test_push_subscribe_needs_the_right_phone_and_a_real_push_service():
    shop, _, token = _order_for_push("pushguard")
    assert _subscribe(shop, token, phone="9000000000").status_code == 403
    for bad in ["http://fcm.googleapis.com/x", "https://evil.example/x", "https://fcm.googleapis.com.evil.example/x",
                "https://127.0.0.1/x", "https://evil.example\\@fcm.googleapis.com/x",
                "https://user@fcm.googleapis.com/x", "https://fcm.googleapis.com:8000/x"]:
        r = _subscribe(shop, token, sub={**_SUB, "endpoint": bad})
        assert r.status_code == 422, bad
    assert _subscribe(shop, token, sub="junk").status_code == 422
    assert _subscribe(shop, token).status_code == 200


def test_customer_is_buzzed_once_when_the_print_is_really_ready(monkeypatch):
    sent = _capture_pushes(monkeypatch)
    shop, job_id, token = _order_for_push("pushready")
    assert _subscribe(shop, token, lang="te").status_code == 200
    _agent_status(shop, job_id, "printing")
    _wait_for(sent, 0)
    _agent_status(shop, job_id, "ready")
    _wait_for(sent, 1)
    _agent_status(shop, job_id, "ready")                     # a replayed agent update
    _wait_for(sent, 1)
    message = json.loads(sent[0]["data"])
    assert token in message["body"] and message["url"] == f"/s/{shop['slug']}"
    assert "సిద్ధంగా" in message["title"]
    assert sent[0]["subscription_info"]["endpoint"] == _SUB["endpoint"]


def test_half_printed_order_does_not_buzz(monkeypatch):
    sent = _capture_pushes(monkeypatch)
    shop, job_id, token = _order_for_push("pushpartial")
    assert _subscribe(shop, token).status_code == 200
    _agent_status(shop, job_id, "ready", partial=True)
    _wait_for(sent, 0)


def test_owner_marking_ready_also_buzzes(monkeypatch):
    sent = _capture_pushes(monkeypatch)
    shop, job_id, token = _order_for_push("pushowner")
    assert _subscribe(shop, token).status_code == 200
    r = requests.patch(f"{BASE}/api/dashboard/queue/{job_id}/status", json={"status": "ready"}, headers=_login(shop))
    assert r.status_code == 200, r.text
    _wait_for(sent, 1)


def test_service_worker_is_served_from_the_root():
    r = requests.get(f"{BASE}/sw.js")
    assert r.status_code == 200 and "showNotification" in r.text
    assert r.headers["content-type"].startswith("application/javascript")


# ---------------------------------------------------------------------------
# Day-end summary: cash, UPI, not paid
# ---------------------------------------------------------------------------

def _today(auth: dict) -> dict:
    r = requests.get(f"{BASE}/api/dashboard/reports/today", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_day_end_summary_splits_cash_upi_and_unpaid():
    shop = _new_shop("dayend")
    auth = _login(shop)
    cash_job, _ = _mp_job(shop)
    upi_job, _ = _mp_job(shop)
    unpaid_job, _ = _mp_job(shop)
    cancelled_job, _ = _mp_job(shop)
    _pay(auth, cash_job, method="cash")
    _pay(auth, upi_job, method="upi")
    assert requests.patch(f"{BASE}/api/dashboard/queue/{cancelled_job}/status",
                          json={"status": "cancelled"}, headers=auth).status_code == 200
    day = _today(auth)
    assert day["cash"] == {"count": 1, "amount": 1.5}
    assert day["upi"] == {"count": 1, "amount": 1.5}
    assert day["unpaid"]["count"] == 1 and day["unpaid"]["amount"] == 1.5
    assert [o["id"] for o in day["unpaid"]["orders"]] == [unpaid_job]
    assert day["earlier_unpaid"] == {"count": 0, "amount": 0}

    # undoing a payment moves the money back to "not paid"
    _pay(auth, cash_job, status="unpaid", method="cash")
    day = _today(auth)
    assert day["cash"]["count"] == 0 and day["unpaid"]["count"] == 2

    row = requests.get(f"{BASE}/api/dashboard/reports/daily", headers=auth).json()[-1]
    assert row["upi"] == 1.5 and row["cash"] == 0 and row["unpaid"] == 3.0
    assert requests.get(f"{BASE}/api/dashboard/reports/today").status_code in (401, 403)


def test_day_end_summary_counts_money_on_the_day_it_was_received_in_indian_time():
    from datetime import datetime, timedelta
    from app.models import Job
    shop = _new_shop("dayist")
    auth = _login(shop)
    old_job, _ = _mp_job(shop)
    late_job, _ = _mp_job(shop)
    ist_midnight_utc = datetime.combine((datetime.utcnow() + timedelta(hours=5, minutes=30)).date(),
                                        datetime.min.time()) - timedelta(hours=5, minutes=30)
    db = _Session()
    try:
        db.get(Job, old_job).created_at = ist_midnight_utc - timedelta(minutes=1)      # yesterday 23:59 IST
        db.get(Job, late_job).created_at = ist_midnight_utc - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    day = _today(auth)
    assert day["unpaid"]["count"] == 0 and day["earlier_unpaid"] == {"count": 2, "amount": 3.0}
    _pay(auth, old_job)                                                                 # paid today
    day = _today(auth)
    assert day["cash"] == {"count": 1, "amount": 1.5} and day["earlier_unpaid"]["count"] == 1


def test_id_card_script_is_served():
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    client = TestClient(fastapi_app)
    res = client.get("/static/idcard.js")
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]
    assert "openIdCard" in res.text


def test_language_script_is_served():
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app
    res = TestClient(fastapi_app).get("/static/i18n.js")
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]
    assert "తెలుగు" in res.text and "हिंदी" in res.text


def test_upgrade_script_rebuilds_every_image():
    # "migrate" has its own image: if it is not rebuilt, new database columns are never created.
    from pathlib import Path
    script = (Path(__file__).resolve().parents[2] / "scripts" / "upgrade.sh").read_text(encoding="utf-8")
    builds = [line.split()[3:] for line in script.splitlines() if line.strip().startswith("docker compose build")]
    assert builds and all(not services or "migrate" in services for services in builds)


# ---------------------------------------------------------------------------
# Owner self-signup: ₹2000 by UPI, then the platform admin approves with one tap
# ---------------------------------------------------------------------------

def _platform_admin() -> "requests.Session":
    return _admin_session(_new_admin("signup"))


def _open_signups(admin, upi="varna@okbank", fee=2000):
    r = admin.put(f"{BASE}/api/admin/platform", json={"upi_id": upi, "onboarding_fee": fee})
    assert r.status_code == 200, r.text
    return r.json()


def _signup_body(tag: str, **over) -> dict:
    n = secrets.token_hex(3)
    body = {"shop_name": f"Join Xerox {tag} {n}", "owner_name": "Ravi Kumar", "phone": "98765" + str(int(n, 16) % 100000).zfill(5),
            "email": f"join-{tag}-{n}@example.com", "password": "my-own-pass-1", "utr": "4" + str(int(n, 16)).zfill(11)[:11],
            "accepted_terms": True}
    body.update(over)
    return body


def test_signup_stays_closed_until_the_admin_sets_a_upi_id():
    admin = _platform_admin()
    assert admin.put(f"{BASE}/api/admin/platform", json={"upi_id": ""}).status_code == 200
    info = requests.get(f"{BASE}/api/join/info").json()
    assert info["open"] is False
    r = requests.post(f"{BASE}/api/join/signup", json=_signup_body("closed"))
    assert r.status_code == 409 and "not open" in r.json()["detail"].lower()
    assert requests.get(f"{BASE}/api/join/qr.svg").status_code == 404

    assert admin.put(f"{BASE}/api/admin/platform", json={"upi_id": "no-at-sign"}).status_code == 422
    assert admin.put(f"{BASE}/api/admin/platform", json={"upi_id": "a@b", "onboarding_fee": 0}).status_code == 422
    _open_signups(admin)
    info = requests.get(f"{BASE}/api/join/info").json()
    assert info == {"open": True, "fee": 2000, "commission_pct": 5.0, "upi_id": "varna@okbank", "payee_name": "Varna"}
    qr = requests.get(f"{BASE}/api/join/qr.svg")
    assert qr.status_code == 200 and qr.headers["content-type"].startswith("image/svg+xml")
    # only a platform admin may change these
    assert requests.put(f"{BASE}/api/admin/platform", json={"upi_id": "x@y"}).status_code in (401, 403)
    assert requests.get(f"{BASE}/api/admin/signups").status_code in (401, 403)


def test_signup_waits_for_approval_then_shop_goes_live_at_five_percent():
    admin = _platform_admin()
    _open_signups(admin)
    body = _signup_body("flow")
    r = requests.post(f"{BASE}/api/join/signup", json=body)
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    slug = r.json()["slug"]

    # not live yet: customers cannot order and the owner is told to wait
    assert requests.get(f"{BASE}/s/{slug}/config").status_code == 404
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": body["email"], "password": body["password"]})
    assert login.status_code == 403 and "waiting" in login.json()["detail"].lower()

    pending = [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == slug]
    assert len(pending) == 1
    p = pending[0]
    assert p["utr"] == body["utr"] and p["owner_email"] == body["email"] and p["phone"] == body["phone"] and p["fee"] == 2000
    assert p["owner_name"] == "Ravi Kumar" and p["commission_pct"] == 5.0

    ok = admin.post(f"{BASE}/api/admin/signups/{p['id']}/approve")
    assert ok.status_code == 200, ok.text
    assert ok.json()["pairing_code"] and ok.json()["slug"] == slug
    assert [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == slug] == []

    cfg = requests.get(f"{BASE}/s/{slug}/config")
    assert cfg.status_code == 200 and len(cfg.json()["paper_options"]) == 3 and len(cfg.json()["binding_options"]) > 1, "paper and binding are ready on day one"
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": body["email"], "password": body["password"]})
    assert login.status_code == 200 and login.json()["shop_slug"] == slug
    shops = {s["slug"]: s for s in admin.get(f"{BASE}/api/admin/shops").json()}
    assert shops[slug]["commission_pct"] == 5.0 and shops[slug]["is_active"] is True


def test_rejected_signup_stays_closed_and_owner_is_told():
    admin = _platform_admin()
    _open_signups(admin)
    body = _signup_body("rej")
    slug = requests.post(f"{BASE}/api/join/signup", json=body).json()["slug"]
    sid = [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == slug][0]["id"]
    assert admin.post(f"{BASE}/api/admin/signups/{sid}/reject", json={"reason": "Payment not received"}).status_code == 200
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": body["email"], "password": body["password"]})
    assert login.status_code == 403 and "payment not received" in login.json()["detail"].lower()
    assert requests.get(f"{BASE}/s/{slug}/config").status_code == 404
    assert [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == slug] == []
    # a second tap on Approve/Reject for the same signup is refused
    assert admin.post(f"{BASE}/api/admin/signups/{sid}/approve").status_code == 409


def test_signup_checks_the_form_and_refuses_reused_payments_and_emails():
    admin = _platform_admin()
    _open_signups(admin)
    good = _signup_body("dup")
    assert requests.post(f"{BASE}/api/join/signup", json=good).status_code == 200
    again_email = requests.post(f"{BASE}/api/join/signup", json=_signup_body("dup2", email=good["email"]))
    assert again_email.status_code == 409 and "already" in again_email.json()["detail"].lower()
    again_utr = requests.post(f"{BASE}/api/join/signup", json=_signup_body("dup3", utr=good["utr"]))
    assert again_utr.status_code == 409 and "payment" in again_utr.json()["detail"].lower()
    for field, bad, word in (("phone", "12345", "phone"), ("password", "short", "8 characters"), ("email", "not-an-email", "email"),
                             ("shop_name", " ", "shop name"), ("utr", "12", "payment")):
        r = requests.post(f"{BASE}/api/join/signup", json=_signup_body("bad", **{field: bad}))
        assert r.status_code == 422 and word in r.json()["detail"].lower(), (field, r.text)


def test_two_shops_with_the_same_name_get_different_web_addresses():
    admin = _platform_admin()
    _open_signups(admin)
    a = requests.post(f"{BASE}/api/join/signup", json=_signup_body("same", shop_name="Sri Sai Xerox Same"))
    b = requests.post(f"{BASE}/api/join/signup", json=_signup_body("same", shop_name="Sri Sai Xerox Same"))
    assert a.status_code == b.status_code == 200 and a.json()["slug"] != b.json()["slug"]


def test_new_signup_buzzes_the_admin_phone():
    from unittest import mock
    admin = _platform_admin()
    _open_signups(admin)
    with mock.patch("app.routers.join.send_admin_alert") as alert:
        assert requests.post(f"{BASE}/api/join/signup", json=_signup_body("alert", shop_name="Alert Xerox Shop")).status_code == 200
        for _ in range(40):                     # the alert is sent in a thread so the owner's screen never waits for it
            if alert.called:
                break
            time.sleep(0.05)
    assert alert.called and "Alert Xerox Shop" in alert.call_args[0][2]


def test_join_page_is_served():
    r = requests.get(f"{BASE}/join")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.history == [], "/join must serve the page itself, not redirect"
    for needle in ('id="shop_name"', 'id="utr"', "/api/join/signup", "/api/join/info", "/api/join/qr.svg"):
        assert needle in r.text, needle


def test_admin_signup_screen_follows_the_admin_security_rules():
    """The new Approve/Reject and UPI screens must work under the strict admin CSP: no inline handlers,
    owner-supplied text escaped before it goes into the page."""
    import pathlib
    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    html = (front / "admin.html").read_text(encoding="utf-8")
    js = (front / "admin.js").read_text(encoding="utf-8")
    for needle in ('id="signupList"', 'id="btnSavePlat"', 'id="platUpi"'):
        assert needle in html, needle
    assert " onclick=" not in html and " onclick=" not in js
    assert "${s.owner_name" not in js.replace("esc(s.owner_name", "")      # every owner field goes through esc()
    assert "${s.utr" not in js.replace("esc(s.utr", "")
    assert "${s.owner_email" not in js.replace("esc(s.owner_email", "")
    assert "data-action=\"approve\"" in js and "data-action=\"reject\"" in js


def test_dashboard_connects_the_shop_pc_with_one_download_button():
    """Owners connect the shop PC from Settings: one button, no codes or typing, and a live 'connected' line."""
    import pathlib
    html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    for needle in ('id="connect-card"', 'id="cp-get"', 'id="cp-status"', "/api/dashboard/shop/agent-download"):
        assert needle in html, needle
    for gone in ("cp-code", "cp-url", "dash-pair-box", "setup.bat"):
        assert gone not in html, gone


def test_admin_can_download_the_pc_app_from_the_shops_list():
    import pathlib
    js = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "admin.js").read_text(encoding="utf-8")
    assert 'data-action="pc-app"' in js and "/agent-download" in js and "onclick=" not in js


def test_admin_page_has_no_plan_picker():
    import pathlib
    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    assert "shopPlan" not in (front / "admin.html").read_text(encoding="utf-8")
    assert "plan-${" not in (front / "admin.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# One download for the shop PC: the server puts this shop's address and key inside the app zip
# ---------------------------------------------------------------------------

def _fake_app_zip(path, version="9.9.9"):
    """A pretend release. `version` None = built before VERSION.txt existed."""
    import zipfile
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        if version:
            z.writestr("Varna-ShopPC/VERSION.txt", f"version={version}\nsha256={'a' * 64}\nbuilt=2026-12-22T10:00:00Z\n")
        z.writestr("Varna-ShopPC/Varna.exe", b"MZ-windowless-app")
        z.writestr("Varna-ShopPC/Varna-debug.exe", b"MZ-app-with-window")
        z.writestr("Varna-ShopPC/SumatraPDF.exe", b"MZ-sumatra")
        z.writestr("Varna-ShopPC/README.txt", "double-click Varna")


@pytest.fixture
def app_zip(monkeypatch):
    """A pretend 'latest release' so no test touches the internet. Starts with nothing cached."""
    from app import agent_bundle
    cache = agent_bundle._cache_path()
    cache.unlink(missing_ok=True)
    calls = []

    def fake_download(url, dest):
        calls.append(url)
        _fake_app_zip(dest)

    monkeypatch.setattr(agent_bundle, "_download", fake_download)
    yield calls
    cache.unlink(missing_ok=True)


def _read_zip(content: bytes) -> dict:
    import io
    import zipfile
    z = zipfile.ZipFile(io.BytesIO(content))
    return {n: z.read(n) for n in z.namelist()}


def test_shop_pc_app_zip_has_the_shops_address_and_a_pairing_code_inside(app_zip):
    import configparser
    shop = _new_shop("pcapp")
    auth = _login(shop)
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth)
    assert r.status_code == 200, r.text
    link = r.json()["url"]
    assert link.startswith("/api/agent/download/")
    got = requests.get(BASE + link)
    assert got.status_code == 200 and got.headers["content-type"] == "application/zip"
    assert "attachment" in got.headers["content-disposition"] and shop["slug"] in got.headers["content-disposition"]
    files = _read_zip(got.content)
    assert files["Varna-ShopPC/Varna.exe"] == b"MZ-windowless-app"
    assert files["Varna-ShopPC/SumatraPDF.exe"] == b"MZ-sumatra"
    cfg = configparser.ConfigParser()
    cfg.read_string(files["Varna-ShopPC/config.ini"].decode())
    assert "api_key" not in cfg["server"] and shop["key"] not in files["Varna-ShopPC/config.ini"].decode()
    assert cfg["server"]["pairing_code"].startswith(f"PQ-{shop['id']}-")
    assert cfg["server"]["url"] == BASE                       # no BASE_URL set in tests: the address the owner used
    assert cfg["agent"]["auto_collect_seconds"] == "1800" and cfg["agent"]["separator_page"] == "true"
    assert len(app_zip) == 1                                  # downloaded once ...
    requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth)
    assert len(app_zip) == 1                                  # ... then served from the saved copy


def test_shop_pc_app_link_is_private_short_lived_and_per_shop(app_zip):
    import time as _t
    from app.auth import sign_agent_download
    a = _new_shop("pcapp-a")
    assert requests.post(f"{BASE}/api/dashboard/shop/agent-download").status_code == 401
    link = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=_login(a)).json()["url"]
    sid, query = link.rsplit("/", 1)[1].split("?")
    assert requests.get(BASE + link).status_code == 200
    assert requests.get(f"{BASE}/api/agent/download/{sid}?{query[:-3]}abc").status_code == 403     # forged signature
    other = int(sid) + 1000
    assert requests.get(f"{BASE}/api/agent/download/{other}?{query}").status_code in (403, 404)      # another shop
    sig, exp = sign_agent_download(int(sid), expires_seconds=-5)
    assert requests.get(f"{BASE}/api/agent/download/{sid}?exp={exp}&sig={sig}").status_code == 403  # expired


def test_admin_can_make_the_pc_app_for_any_shop_but_owners_cannot(app_zip):
    shop = _new_shop("pcapp-adm")
    admin = _admin_session(_new_admin("pcapp"))
    sid = shop["id"]
    r = admin.post(f"{BASE}/api/admin/shops/{sid}/agent-download")
    assert r.status_code == 200, r.text
    files = _read_zip(requests.get(BASE + r.json()["url"]).content)
    ini = files["Varna-ShopPC/config.ini"].decode()
    assert shop["key"] not in ini and f"pairing_code = PQ-{sid}-" in ini
    r = requests.post(f"{BASE}/api/admin/shops/{sid}/agent-download", headers=_login(shop))
    assert r.status_code in (401, 403)
    assert admin.post(f"{BASE}/api/admin/shops/999999/agent-download").status_code == 404


def test_shop_pc_app_not_published_yet_is_explained(monkeypatch):
    from app import agent_bundle
    agent_bundle._cache_path().unlink(missing_ok=True)

    def offline(url, dest):
        raise requests.ConnectionError("github unreachable")

    monkeypatch.setattr(agent_bundle, "_download", offline)
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=_login(_new_shop("pcapp-none")))
    assert r.status_code == 503 and "not ready" in r.json()["detail"].lower()


def test_an_older_saved_copy_is_still_served_when_github_is_down(app_zip, monkeypatch):
    import os as _os
    import time as _t
    from app import agent_bundle
    shop = _new_shop("pcapp-old")
    auth = _login(shop)
    assert requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth).status_code == 200
    old = _t.time() - 30 * 3600
    _os.utime(agent_bundle._cache_path(), (old, old))

    def offline(url, dest):
        raise requests.ConnectionError("github unreachable")

    monkeypatch.setattr(agent_bundle, "_download", offline)
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth)
    assert r.status_code == 200 and requests.get(BASE + r.json()["url"]).status_code == 200


def test_a_download_that_is_not_the_app_is_never_kept(monkeypatch):
    from app import agent_bundle
    agent_bundle._cache_path().unlink(missing_ok=True)
    monkeypatch.setattr(agent_bundle, "_download", lambda url, dest: dest.write_bytes(b"<html>404 not found</html>"))
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=_login(_new_shop("pcapp-bad")))
    assert r.status_code == 503 and not agent_bundle._cache_path().exists()


def test_a_shop_still_waiting_for_approval_gets_no_app(app_zip):
    from app.models import Shop
    shop = _new_shop("pcapp-pend")
    db = _Session()
    try:
        s = db.query(Shop).filter(Shop.slug == shop["slug"]).one()
        sid = s.id
        s.is_active, s.signup_status = False, "pending"
        db.commit()
    finally:
        db.close()
    from app.auth import sign_agent_download
    sig, exp = sign_agent_download(sid)
    assert requests.get(f"{BASE}/api/agent/download/{sid}?exp={exp}&sig={sig}").status_code in (403, 404)


# ===========================================================================
# SECURITY AUDIT (Dec 2026) — tests for every fix below
# ===========================================================================

def _b64url(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _hand_made_token(payload: dict, key: str | None, alg: str = "HS256") -> str:
    """Build a JWT by hand (no JWT library), so the test does not depend on the library under test."""
    import hashlib
    import hmac
    header = _b64url(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    body = _b64url(json.dumps(payload).encode())
    signing_input = f"{header}.{body}".encode()
    sig = b"" if key is None else hmac.new(key.encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{body}.{_b64url(sig)}"


def test_login_tokens_only_work_when_properly_signed_and_unexpired():
    shop = _new_shop("jwt")
    url = f"{BASE}/api/dashboard/printers"
    good = _login(shop)
    assert requests.get(url, headers=good).status_code == 200
    now = int(time.time())
    live = {"sub": shop["email"], "role": "shop_owner", "shop_id": shop["id"], "exp": now + 600}
    # The same claims signed with the real key are accepted (proves the hand-made helper is right) ...
    assert requests.get(url, headers={"Authorization": "Bearer " + _hand_made_token(live, os.environ["SECRET_KEY"])}).status_code == 200
    # ... and every forgery is refused.
    forged = {
        "alg none": _hand_made_token(live, None, alg="none"),
        "wrong key": _hand_made_token(live, "not-the-secret-key-at-all"),
        "expired": _hand_made_token({**live, "exp": now - 10}, os.environ["SECRET_KEY"]),
        "no expiry": _hand_made_token({k: v for k, v in live.items() if k != "exp"}, os.environ["SECRET_KEY"]),
        "other algorithm": _hand_made_token(live, os.environ["SECRET_KEY"], alg="HS512"),
        "tampered": good["Authorization"][:-3] + ("AAA" if not good["Authorization"].endswith("AAA") else "BBB"),
        "garbage": "Bearer not.a.token",
    }
    for name, tok in forged.items():
        hdr = {"Authorization": tok if tok.startswith("Bearer ") else "Bearer " + tok}
        r = requests.get(url, headers=hdr)
        assert r.status_code == 401, (name, r.status_code, r.text)


def test_cors_is_closed_to_other_websites():
    """Any website used to be allowed to call the API with the visitor's cookies. Now only same-site pages can."""
    evil = "https://evil.example"
    # preflight, as a browser sends it before a cross-site POST with the admin cookie
    r = requests.options(
        f"{BASE}/api/admin/shops",
        headers={"Origin": evil, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-requested-with,content-type"},
    )
    for h in ("access-control-allow-origin", "access-control-allow-credentials"):
        assert h not in {k.lower() for k in r.headers}, (h, dict(r.headers))
    r = requests.get(f"{BASE}/health", headers={"Origin": evil})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_security_headers_on_pages_and_api():
    for path in ("/health", "/admin", "/dashboard", "/api/network-info"):
        r = requests.get(f"{BASE}{path}")
        h = {k.lower(): v for k, v in r.headers.items()}
        assert h.get("x-content-type-options") == "nosniff", path
        assert h.get("x-frame-options") == "DENY", path
        assert h.get("referrer-policy") == "strict-origin-when-cross-origin", path
        assert h.get("cross-origin-opener-policy") == "same-origin", path
        pp = h.get("permissions-policy", "")
        for feature in ("camera=()", "microphone=()", "geolocation=()", "payment=()"):
            assert feature in pp, (path, pp)
        # HSTS belongs only on real https in production (a localhost/http run must not send it)
        assert "strict-transport-security" not in h, path
    # admin and dashboard pages must stay out of search engines
    for path in ("/admin", "/dashboard"):
        assert "noindex" in requests.get(f"{BASE}{path}").headers.get("X-Robots-Tag", ""), path
    # sign-in answers carry a token: never let a browser or proxy keep them
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "nobody@x.y", "password": "wrong-password"})
    assert "no-store" in r.headers.get("Cache-Control", "")


def test_request_id_header_cannot_be_abused():
    r = requests.get(f"{BASE}/health", headers={"X-Request-ID": "abc-123_OK"})
    assert r.headers["X-Request-ID"] == "abc-123_OK"
    for bad in ('x"><script>alert(1)</script>', "has space", "a" * 200, "caf\u00e9"):
        try:
            r = requests.get(f"{BASE}/health", headers={"X-Request-ID": bad})
        except Exception:
            continue  # the HTTP client itself refused to send it
        got = r.headers["X-Request-ID"]
        assert got != bad and 1 <= len(got) <= 64 and all(c.isalnum() or c in "-_." for c in got), (bad, got)


def test_oversized_request_bodies_are_refused_early():
    """A stranger could POST a huge JSON body to any endpoint and make the server read it all into memory."""
    big = b'{"email":"a@b.co","password":"' + b"x" * (2 * 1024 * 1024) + b'"}'
    r = requests.post(f"{BASE}/api/dashboard/auth/login", data=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413, r.status_code

    def stream():  # no Content-Length (chunked): the limit must hold while reading too
        for _ in range(40):
            yield b"x" * 65536
    r = requests.post(f"{BASE}/api/dashboard/auth/login", data=stream(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413, r.status_code
    # normal-sized requests still work, and so do real uploads (covered by the upload tests)
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "nobody@x.y", "password": "wrong-password"})
    assert r.status_code in (400, 401), r.status_code
    # a chunk bigger than the allowed chunk size is refused before it is stored
    init = requests.post(f"{BASE}/s/test-shop/upload-chunk/init", json={"filename": "big.pdf", "total_size": 100})
    assert init.status_code == 200, init.text
    uid = init.json()["upload_id"]
    r = requests.put(f"{BASE}/s/test-shop/upload-chunk/{uid}/0", data=b"x" * (5 * 1024 * 1024))
    assert r.status_code in (400, 413), r.status_code


def _staff_auth(shop: dict) -> dict:
    """A counter-staff login (role 'staff') for an existing shop."""
    from app.models import User
    from app.auth import hash_password

    email = f"staff-{secrets.token_hex(3)}@varna.local"
    db = _Session()
    try:
        db.add(User(email=email, hashed_password=hash_password("staff-pw-1234"), role="staff", shop_id=shop["id"], is_active=True))
        db.commit()
    finally:
        db.close()
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": email, "password": "staff-pw-1234"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_staff_cannot_use_owner_only_controls_but_can_run_the_counter():
    shop = _new_shop("rbac")
    owner = _login(shop)
    staff = _staff_auth(shop)
    d = f"{BASE}/api/dashboard"

    # things owners create first, so staff can be tested against real ids
    rule = requests.post(f"{d}/pricing/rules", headers=owner, json={"color_mode": "color", "sides": "single", "paper_size": "A3", "price_per_page": 12})
    assert rule.status_code == 200, rule.text
    rule_id = rule.json()["id"]
    bind = requests.post(f"{d}/pricing/binding", headers=owner, json={"name": "Spiral", "price": 30})
    assert bind.status_code == 200, bind.text
    paper = requests.post(f"{d}/pricing/paper", headers=owner, json={"name": "Glossy", "price": 2})
    assert paper.status_code == 200, paper.text

    owner_only = [
        ("patch", "/shop/settings", {"min_order": 5}),
        ("post", "/shop/pairing-code", None),
        ("post", "/shop/agent-download", None),
        ("post", "/shop/agent-key/reset", None),
        ("post", "/shop/webhook-secret", None),
        ("post", "/pricing/rules", {"color_mode": "color", "sides": "double", "paper_size": "A3", "price_per_page": 9}),
        ("put", f"/pricing/rules/{rule_id}", {"price_per_page": 99}),
        ("delete", f"/pricing/rules/{rule_id}", None),
        ("post", "/pricing/binding", {"name": "Comb", "price": 20}),
        ("put", f"/pricing/binding/{bind.json()['id']}", {"price": 1}),
        ("delete", f"/pricing/binding/{bind.json()['id']}", None),
        ("post", "/pricing/paper", {"name": "Matte", "price": 3}),
        ("put", f"/pricing/paper/{paper.json()['id']}", {"price": 1}),
        ("delete", f"/pricing/paper/{paper.json()['id']}", None),
        ("get", "/commission", None),
        ("get", "/reports/daily", None),
    ]
    for method, path, body in owner_only:
        kw = {"json": body} if body is not None else {}
        r = requests.request(method, d + path, headers=staff, **kw)
        assert r.status_code == 403, (method, path, r.status_code, r.text)
        assert "owner" in r.json()["detail"].lower(), r.text

    # nothing was changed by those refused calls
    rules = requests.get(f"{d}/pricing/rules", headers=owner).json()
    rules = rules["rules"] if isinstance(rules, dict) else rules
    assert any(x["id"] == rule_id and float(x["price_per_page"]) == 12 for x in rules)

    # the counter keeps working for staff
    for path in ("/queue", "/reports/today", "/printers", "/pricing/rules", "/pricing/binding", "/pricing/paper",
                 "/shop/qr-data", "/shop/settings", "/agent/status"):
        r = requests.get(d + path, headers=staff)
        assert r.status_code == 200, (path, r.status_code, r.text)
    # staff may open/close the shop and switch auto-print, but not touch anything else in the same call
    assert requests.patch(f"{d}/shop/settings", headers=staff, json={"open": False}).status_code == 200
    assert requests.patch(f"{d}/shop/settings", headers=staff, json={"open": True, "auto_print": True}).status_code == 200
    assert requests.patch(f"{d}/shop/settings", headers=staff, json={"open": True, "upi_id": "thief@okicici"}).status_code == 403
    assert requests.get(f"{d}/shop/settings", headers=owner).json()["upi_id"] is None
    # ... but the shop's secret key and pairing details are for owners only
    staff_cfg = requests.get(f"{d}/shop/settings", headers=staff).json()
    assert "agent_key" not in staff_cfg and "pairing_code_active" not in staff_cfg and staff_cfg["slug"] == shop["slug"]
    assert shop["key"] not in requests.get(f"{d}/shop/settings", headers=staff).text

    # owners are unchanged: every owner-only call still works for them (they see the start of the key, never all of it)
    owner_cfg = requests.get(f"{d}/shop/settings", headers=owner)
    assert owner_cfg.json()["agent_key"]["prefix"] == shop["key"][:8] and shop["key"] not in owner_cfg.text
    for method, path, body in owner_only:
        kw = {"json": body} if body is not None else {}
        r = requests.request(method, d + path, headers=owner, **kw)
        if path == "/shop/agent-download":
            assert r.status_code in (200, 503), (path, r.status_code, r.text)   # 503 = the app zip is not built in the test setup
            continue
        assert r.status_code in (200, 201, 204), (method, path, r.status_code, r.text)


def test_admin_adds_shop_users_only_with_safe_roles_and_passwords():
    shop = _new_shop("adduser")
    s = _admin_session(_new_admin("adduser"))
    url = f"{BASE}/api/admin/shops/{shop['id']}/users"
    ok_email = f"counter-{secrets.token_hex(3)}@shop.example"
    for bad in (
        {"email": ok_email, "password": "long-enough-pw", "role": "admin"},       # never make a platform admin this way
        {"email": ok_email, "password": "long-enough-pw", "role": "superuser"},
        {"email": "not-an-email", "password": "long-enough-pw", "role": "staff"},
        {"email": ok_email, "password": "short", "role": "staff"},
        {"email": ok_email, "password": "x" * 80, "role": "staff"},                # bcrypt would silently cut this at 72 bytes
        {"email": "a" * 130 + "@shop.example", "password": "long-enough-pw", "role": "staff"},
        {"email": 123, "password": "long-enough-pw"},
    ):
        r = s.post(url, json=bad)
        assert r.status_code == 422, (bad, r.status_code, r.text)
    good = s.post(url, json={"email": ok_email.upper(), "password": "long-enough-pw", "role": "staff"})
    assert good.status_code == 200, good.text
    assert good.json()["role"] == "staff" and good.json()["email"] == ok_email   # stored lower-case like sign-ups
    dup = s.post(url, json={"email": ok_email, "password": "long-enough-pw", "role": "staff"})
    assert dup.status_code == 409
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": ok_email, "password": "long-enough-pw"})
    assert login.status_code == 200


def test_shop_settings_reject_junk_and_keep_good_values():
    shop = _new_shop("setval")
    auth = _login(shop)
    url = f"{BASE}/api/dashboard/shop/settings"
    bad_values = [
        {"name": ""}, {"name": "   "}, {"name": "x" * 61}, {"name": 123}, {"name": None},
        {"shop_name": ""},
        {"min_order": "abc"}, {"min_order": "nan"}, {"min_order": "inf"}, {"min_order": 10 ** 9}, {"min_order": -1}, {"min_order": None},
        {"logo_url": "javascript:alert(1)"}, {"logo_url": "//evil.example/x.png"}, {"logo_url": "http://x.example/a.png"},
        {"logo_url": "https://x.example/" + "a" * 400}, {"logo_url": 5},
        {"upi_id": "a" * 200 + "@okicici"}, {"upi_id": "two words@okicici"}, {"upi_id": "<b>@okicici"},
        {"open": "false"}, {"auto_print": "no"}, {"is_open": 5},
    ]
    for bad in bad_values:
        r = requests.patch(url, headers=auth, json=bad)
        assert r.status_code == 422, (bad, r.status_code, r.text)
    r = requests.patch(url, headers={**auth, "Content-Type": "application/json"}, data="[1,2,3]")
    assert r.status_code in (400, 422), r.status_code
    # nothing above changed the shop
    cfg = requests.get(url, headers=auth).json()
    assert cfg["name"] == "MP setval" and cfg["min_order"] == 0

    good = {"name": "  Shree   Xerox & Prints  ", "min_order": 5.5, "logo_url": "https://cdn.example/logo.png",
            "upi_id": "shree.xerox-1@okicici", "open": False, "auto_print": True}
    r = requests.patch(url, headers=auth, json=good)
    assert r.status_code == 200, r.text
    cfg = requests.get(url, headers=auth).json()
    assert cfg["name"] == "Shree Xerox & Prints"          # spaces tidied
    assert cfg["min_order"] == 5.5 and cfg["upi_id"] == "shree.xerox-1@okicici" and cfg["open"] is False
    assert requests.patch(url, headers=auth, json={"logo_url": "/static/logo.png"}).status_code == 200
    assert requests.patch(url, headers=auth, json={"logo_url": ""}).status_code == 200
    assert requests.get(url, headers=auth).json()["logo_url"] in (None, "")


def test_sign_in_ignores_capital_letters_in_the_email():
    """Phone keyboards capitalise the first letter; sign-ups store lower case. Both logins must still work."""
    shop = _new_shop("caseemail")
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "  " + shop["email"].title() + " ", "password": shop["password"]})
    assert r.status_code == 200, r.text
    admin = _new_admin("caseemail")
    r = requests.post(f"{BASE}/api/admin/login", json={"email": admin["email"].upper(), "password": admin["password"]})
    assert r.status_code == 200, r.text
    # a wrong password for a differently-capitalised email is still refused
    r = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": shop["email"].upper(), "password": "wrong-password"})
    assert r.status_code == 401


def test_admin_create_shop_rejects_bad_input():
    s = _admin_session(_new_admin("mkshop"))
    ok_email = f"owner-{secrets.token_hex(3)}@shop.example"
    for bad in (
        {"name": "", "owner_email": ok_email},
        {"name": 5, "owner_email": ok_email},
        {"name": "Fine Name", "owner_email": "nope"},
        {"name": "Fine Name", "owner_email": ok_email, "commission_pct": "abc"},
        {"name": "Fine Name", "owner_email": ok_email, "commission_pct": "nan"},
        {"name": "Fine Name", "owner_email": ok_email, "commission_pct": 99},
        {"name": "!!!", "owner_email": ok_email},                       # no letters or digits: no web address possible
        {"name": "Fine Name", "owner_email": "admin@varna.local"},      # already used by another account
    ):
        r = s.post(f"{BASE}/api/admin/shops", json=bad)
        assert r.status_code in (409, 422), (bad, r.status_code, r.text)
    r = s.post(f"{BASE}/api/admin/shops", json={"name": "  Good   Print  Shop ", "owner_email": ok_email.upper(), "slug": "../Weird Slug!"})
    assert r.status_code == 200, r.text
    made = r.json()
    assert made["name"] == "Good Print Shop" and made["owner_email"] == ok_email
    assert all(ch.isalnum() or ch == "-" for ch in made["slug"]) and made["slug"]


def test_shop_name_cannot_break_out_of_the_page_config():
    """Anyone can now sign up a shop, so the shop name must never be able to inject script into customer pages."""
    import re as _re
    from app.models import Shop
    shop = _new_shop("xssname")
    evil = '</script><script>alert(1)</script><!--<script> & "quote" \u2028'
    db = _Session()
    try:
        db.query(Shop).filter(Shop.id == shop["id"]).update({"name": evil})
        db.commit()
    finally:
        db.close()
    html = requests.get(f"{BASE}/s/{shop['slug']}", headers={"Accept": "text/html"}).text
    start = html.index("window.SHOP_CONFIG=") + len("window.SHOP_CONFIG=")
    end = html.index(";</script>", start)
    block = html[start:end]
    assert "<" not in block and ">" not in block and "\u2028" not in block, block[:300]
    cfg = json.loads(block)
    assert cfg["name"] == evil or cfg.get("shop_name") == evil or evil in json.dumps(cfg)
    assert html.count("<script>alert(1)</script>") == 0


def test_chunk_upload_cannot_be_used_to_hang_or_fill_the_server():
    base = f"{BASE}/s/test-shop/upload-chunk"
    init = requests.post(f"{base}/init", json={"filename": "a.pdf", "total_size": 100})
    assert init.status_code == 200, init.text
    uid = init.json()["upload_id"]
    t0 = time.time()
    r = requests.post(f"{base}/{uid}/complete", json={"total_chunks": 10 ** 9}, timeout=10)
    assert r.status_code == 400 and time.time() - t0 < 3, (r.status_code, r.text[:200])
    for junk in ("abc", None, [], {"a": 1}, -5, True, 1.5, 10 ** 30):
        r = requests.post(f"{base}/{uid}/complete", json={"total_chunks": junk}, timeout=10)
        assert r.status_code == 400, (junk, r.status_code, r.text[:200])
    r = requests.put(f"{base}/{uid}/999999999", data=b"x")
    assert r.status_code == 400, r.status_code
    # junk numbers at the start of an upload are a plain 4xx, never a server error
    for body in ({"filename": "a.pdf", "total_size": "abc"}, {"filename": "a.pdf", "total_size": [1]},
                 {"filename": "a.pdf", "total_size": 10, "chunk_size": "big"}, {"filename": ["a.pdf"], "total_size": 10}):
        r = requests.post(f"{base}/init", json=body)
        assert 400 <= r.status_code < 500, (body, r.status_code, r.text[:200])

    # one upload session can never hold more bytes than the shop's file-size limit
    from app.models import Shop
    shop = _new_shop("chunkcap")
    db = _Session()
    try:
        db.query(Shop).filter(Shop.id == shop["id"]).update({"max_file_size_mb": 1})
        db.commit()
    finally:
        db.close()
    base = f"{BASE}/s/{shop['slug']}/upload-chunk"
    uid = requests.post(f"{base}/init", json={"filename": "a.pdf", "total_size": 100}).json()["upload_id"]
    part = b"x" * (600 * 1024)
    assert requests.put(f"{base}/{uid}/0", data=part).status_code == 200
    assert requests.put(f"{base}/{uid}/0", data=part).status_code == 200        # re-sending the same chunk is fine
    assert requests.put(f"{base}/{uid}/1", data=part).status_code == 400        # 1.2 MB > the 1 MB limit
    assert requests.put(f"{base}/{uid}/1", data=b"y" * 100).status_code == 200  # the failed chunk left nothing behind


def test_upload_filenames_are_made_safe():
    from app.routers.shop_public import _safe_filename
    assert _safe_filename("../../etc/passwd.pdf") == "passwd.pdf"
    assert _safe_filename("C:\\Users\\me\\My Notes.pdf") == "My Notes.pdf"
    assert _safe_filename("a\x00b\x01c.pdf") == "a b c.pdf"
    assert _safe_filename("  report.pdf. ") == "report.pdf"
    assert _safe_filename("") == "upload" and _safe_filename(None) == "upload" and _safe_filename("..") == "upload"
    long = _safe_filename("x" * 300 + ".pdf")
    assert long.endswith(".pdf") and len(long) <= 120
    for ch in '<>:"|?*':
        assert ch not in _safe_filename(f"a{ch}b.pdf")
    # through the real endpoint: a very long name used to crash the server (file name too long)
    import io, pypdf
    buf = io.BytesIO(); w = pypdf.PdfWriter(); w.add_blank_page(595, 842); w.write(buf)
    r = requests.post(f"{BASE}/s/test-shop/upload-file", files={"file": ("n" * 400 + ".pdf", buf.getvalue(), "application/pdf")})
    assert r.status_code == 200, r.text
    # a form whose "file" is plain text, or that carries too many files, is a clean 4xx
    r = requests.post(f"{BASE}/s/test-shop/upload-file", data={"file": "just text"})
    assert 400 <= r.status_code < 500, r.status_code
    many = [("file", (f"f{i}.pdf", buf.getvalue(), "application/pdf")) for i in range(10)]
    r = requests.post(f"{BASE}/s/test-shop/upload-file", files=many)
    assert 400 <= r.status_code < 500, r.status_code


def test_my_orders_survives_malformed_bodies():
    url = f"{BASE}/s/test-shop/my-orders"
    for body in ({}, {"orders": "x"}, {"orders": [1, 2]}, {"orders": {"a": 1}}, {"orders": [{"token": 5, "phone": [1]}]},
                 {"orders": [None, {"token": {"a": 1}}]}):
        r = requests.post(url, json=body)
        assert r.status_code == 200 and r.json() == {"orders": []}, (body, r.status_code, r.text)


def test_guessing_order_tokens_and_api_keys_is_slowed_down():
    from app import ratelimit
    # order status: a single token cannot be hammered
    codes = [requests.get(f"{BASE}/s/test-shop/jobs/ZZ-999/status").status_code for _ in range(130)]
    assert 429 in codes and codes[0] == 404, set(codes)
    for key in [k for k in ratelimit._BUCKETS if k[0].startswith("job_status")]:
        ratelimit._BUCKETS.pop(key, None)

    # wrong shop-PC keys: allowed a while, then refused; a correct key always keeps working
    good = {"X-API-Key": TEST_API_KEY}
    assert requests.get(f"{BASE}/api/jobs", headers=good).status_code == 200
    codes = [requests.get(f"{BASE}/api/jobs", headers={"X-API-Key": f"wrong-{i}"}).status_code for i in range(ratelimit.BAD_KEY_LIMIT + 3)]
    assert codes[0] == 401 and codes[-1] == 429, codes
    assert requests.get(f"{BASE}/api/jobs", headers=good).status_code == 200
    r = requests.post(f"{BASE}/api/upi-webhook/test-shop", json={"amount": 1, "utr": "X1"}, headers={"X-Webhook-Secret": "wrong-again"})
    assert r.status_code == 429
    ratelimit._BUCKETS.pop(("bad_api_key", "127.0.0.1"), None)


def test_rate_limit_tables_do_not_grow_forever():
    from app import ratelimit
    old = time.monotonic() - 7200
    with ratelimit._LOCK:
        for i in range(25000):
            ratelimit._BUCKETS[("junk", f"k{i}")].append(old)
        ratelimit._last_sweep = 0.0
    ratelimit.enforce_rate_limit(None, "sweep_test", 1000)
    assert not any(k[0] == "junk" for k in ratelimit._BUCKETS)


def test_page_escape_helpers_neutralise_quotes_in_attributes():
    """dashboard.html's esc() left quote marks alone, so a name containing " could break out of value="..."."""
    import subprocess
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    frontend = os.path.join(os.path.dirname(__file__), "..", "..", "frontend")
    js = r'''
const fs = require("fs");
const [file, name] = process.argv.slice(1);
const src = fs.readFileSync(file, "utf8");
const m = src.match(new RegExp("function " + name + "\\(\\w+\\) \\{[\\s\\S]*?\\n  \\}"));
const fn = eval("(" + m[0].replace("function " + name, "function") + ")");
console.log(JSON.stringify(fn("\"onfocus=alert(1) x=' <b>&")));
'''
    for page, name in (("dashboard.html", "esc"), ("index.html", "escHtml")):
        out = subprocess.run(["node", "-e", js, os.path.join(frontend, page), name], capture_output=True, text=True, timeout=30)
        assert out.returncode == 0, out.stderr
        escaped = json.loads(out.stdout)
        leftovers = escaped.replace("&amp;", "").replace("&lt;", "").replace("&gt;", "").replace("&quot;", "").replace("&#39;", "")
        assert not any(ch in leftovers for ch in "\"'<>"), (page, escaped)


# ---------------------------------------------------------------------------
# Shop terms the admin agrees with each owner: address, phone, setup fee, own commission, paid / not paid
# ---------------------------------------------------------------------------

def _terms_admin():
    admin = _admin_session(_new_admin("terms"))
    _open_signups(admin)          # sets the platform UPI id the owners are shown
    return admin


def _make_shop(admin, tag: str, **over) -> dict:
    n = secrets.token_hex(3)
    body = {"name": f"Terms {tag} {n}", "owner_email": f"terms-{tag}-{n}@shop.example", "address": "12 Main Road, Bhongir",
            "phone": "98765 43210", "commission_pct": 3.5, "onboarding_fee": 1500}
    body.update(over)
    r = admin.post(f"{BASE}/api/admin/shops", json=body)
    assert r.status_code == 200, r.text
    d = r.json()
    d["email"], d["password"] = body["owner_email"], d["temp_password"]
    return d


def _billing(shop: dict) -> dict:
    r = requests.get(f"{BASE}/api/dashboard/billing", headers=_login(shop))
    assert r.status_code == 200, r.text
    return r.json()


def _shop_row(admin, shop_id: int) -> dict:
    return {s["id"]: s for s in admin.get(f"{BASE}/api/admin/shops").json()}[shop_id]


def test_admin_sets_each_shops_address_phone_fee_and_commission():
    admin = _terms_admin()
    shop = _make_shop(admin, "create")
    assert shop["address"] == "12 Main Road, Bhongir" and shop["phone"] == "9876543210"
    assert shop["commission_pct"] == 3.5 and shop["onboarding_fee"] == 1500 and shop["onboarding_paid"] is False
    row = _shop_row(admin, shop["id"])
    assert row["address"] == "12 Main Road, Bhongir" and row["phone"] == "9876543210"
    assert row["commission_pct"] == 3.5 and row["onboarding_fee"] == 1500 and row["onboarding_paid"] is False


def test_owner_sees_fixed_commission_and_the_unpaid_fee_with_the_admins_upi():
    admin = _terms_admin()
    shop = _make_shop(admin, "owner")
    b = _billing(shop)
    assert b["commission_pct"] == 3.5
    assert b["onboarding_fee"] == 1500 and b["fee_due"] == 1500 and b["onboarding_paid"] is False
    assert b["upi_id"] == "varna@okbank" and b["payee_name"] == "Varna"


def test_marking_the_fee_paid_hides_it_and_marking_unpaid_brings_it_back():
    admin = _terms_admin()
    shop = _make_shop(admin, "paid")
    url = f"{BASE}/api/admin/shops/{shop['id']}"
    r = admin.patch(url, json={"onboarding_paid": True})
    assert r.status_code == 200 and r.json()["onboarding_paid"] is True, r.text
    b = _billing(shop)
    assert b["fee_due"] == 0 and b["onboarding_paid"] is True and b["onboarding_paid_at"]
    assert b["commission_pct"] == 3.5 and b["upi_id"] == "varna@okbank"     # commission and UPI stay visible
    assert _shop_row(admin, shop["id"])["onboarding_paid"] is True
    assert admin.patch(url, json={"onboarding_paid": False}).status_code == 200
    b = _billing(shop)
    assert b["fee_due"] == 1500 and b["onboarding_paid"] is False and b["onboarding_paid_at"] is None


def test_admin_can_renegotiate_fee_and_commission_later():
    admin = _terms_admin()
    shop = _make_shop(admin, "bargain")
    r = admin.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"onboarding_fee": 1000, "commission_pct": 4})
    assert r.status_code == 200, r.text
    b = _billing(shop)
    assert b["onboarding_fee"] == 1000 and b["fee_due"] == 1000 and b["commission_pct"] == 4
    # a fee that was already paid keeps its paid mark when the number is edited
    admin.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"onboarding_paid": True})
    admin.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"onboarding_fee": 1200})
    b = _billing(shop)
    assert b["onboarding_paid"] is True and b["fee_due"] == 0


def test_shop_with_no_fee_or_paid_at_creation_shows_nothing_due():
    admin = _terms_admin()
    free = _make_shop(admin, "nofee", onboarding_fee=0)
    assert _billing(free)["fee_due"] == 0
    blank = _make_shop(admin, "blankfee", onboarding_fee=None)
    assert _billing(blank)["fee_due"] == 0 and _billing(blank)["onboarding_fee"] in (None, 0)
    cash = _make_shop(admin, "cash", onboarding_paid=True)
    b = _billing(cash)
    assert b["fee_due"] == 0 and b["onboarding_paid"] is True and b["onboarding_fee"] == 1500


def test_admin_terms_input_is_checked_and_a_bad_edit_changes_nothing():
    admin = _terms_admin()
    ok_email = f"terms-bad-{secrets.token_hex(3)}@shop.example"
    for bad in (
        {"onboarding_fee": -1}, {"onboarding_fee": "abc"}, {"onboarding_fee": "nan"}, {"onboarding_fee": 100001},
        {"phone": "123"}, {"commission_pct": "nan"}, {"commission_pct": "abc"}, {"commission_pct": 51},
        {"onboarding_paid": "yes"},
    ):
        r = admin.post(f"{BASE}/api/admin/shops", json={"name": "Bad Terms", "owner_email": ok_email, **bad})
        assert r.status_code == 422, (bad, r.status_code, r.text)
    shop = _make_shop(admin, "badedit")
    url = f"{BASE}/api/admin/shops/{shop['id']}"
    for bad in ({"onboarding_fee": "nan"}, {"onboarding_fee": -5}, {"commission_pct": "nan"}, {"commission_pct": "abc"},
                {"phone": "12"}, {"onboarding_paid": 1}, {"name": ""}, {"address": ["x"]}):
        r = admin.patch(url, json={"commission_pct": 9, **bad} if "commission_pct" not in bad else bad)
        assert r.status_code == 422, (bad, r.status_code, r.text)
    row = _shop_row(admin, shop["id"])
    assert row["commission_pct"] == 3.5 and row["onboarding_fee"] == 1500, "a refused edit must not change anything"


def test_admin_can_fix_name_address_and_phone_later_and_text_is_tidied():
    admin = _terms_admin()
    shop = _make_shop(admin, "details")
    r = admin.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={
        "name": "  New   Name  Xerox ", "address": "  Plot 4,\n Station Road  ", "phone": "+91 91234-56789"})
    assert r.status_code == 200, r.text
    row = _shop_row(admin, shop["id"])
    assert row["name"] == "New Name Xerox" and row["address"] == "Plot 4, Station Road" and row["phone"] == "9123456789"
    assert row["slug"] == shop["slug"], "the shop's web address (and printed QR) must not change"


def test_owner_cannot_change_the_agreed_terms():
    admin = _terms_admin()
    shop = _make_shop(admin, "fixed")
    auth = _login(shop)
    r = requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=auth,
                       json={"commission_pct": 0, "onboarding_fee": 0, "onboarding_paid": True})
    assert r.status_code in (200, 403, 422)
    b = _billing(shop)
    assert b["commission_pct"] == 3.5 and b["fee_due"] == 1500 and b["onboarding_paid"] is False
    assert requests.patch(f"{BASE}/api/admin/shops/{shop['id']}", headers=auth, json={"onboarding_paid": True}).status_code in (401, 403)
    assert requests.get(f"{BASE}/api/admin/shops", headers=auth).status_code in (401, 403)


def test_billing_is_owner_only_and_each_shop_sees_only_its_own():
    admin = _terms_admin()
    a = _make_shop(admin, "iso-a", onboarding_fee=1100, commission_pct=2)
    b = _make_shop(admin, "iso-b", onboarding_fee=2200, commission_pct=6)
    assert _billing(a)["fee_due"] == 1100 and _billing(a)["commission_pct"] == 2
    assert _billing(b)["fee_due"] == 2200 and _billing(b)["commission_pct"] == 6
    assert requests.get(f"{BASE}/api/dashboard/billing").status_code in (401, 403)
    staff_email = f"staff-{secrets.token_hex(3)}@shop.example"
    r = admin.post(f"{BASE}/api/admin/shops/{a['id']}/users", json={"email": staff_email, "password": "staff-pass-77", "role": "staff"})
    assert r.status_code == 200, r.text
    staff = _login({"email": staff_email, "password": "staff-pass-77"})
    assert requests.get(f"{BASE}/api/dashboard/billing", headers=staff).status_code == 403
    assert requests.get(f"{BASE}/api/dashboard/billing/qr.svg", headers=staff).status_code == 403


def test_pay_qr_only_while_a_fee_is_due_and_a_upi_id_is_set():
    admin = _terms_admin()
    shop = _make_shop(admin, "qr")
    auth = _login(shop)
    q = requests.get(f"{BASE}/api/dashboard/billing/qr.svg", headers=auth)
    assert q.status_code == 200 and q.headers["content-type"].startswith("image/svg+xml") and b"<svg" in q.content
    assert requests.get(f"{BASE}/api/dashboard/billing/qr.svg").status_code in (401, 403)
    admin.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"onboarding_paid": True})
    assert requests.get(f"{BASE}/api/dashboard/billing/qr.svg", headers=auth).status_code == 404


def test_fee_due_is_not_shown_without_a_upi_id_to_pay_to():
    admin = _terms_admin()
    shop = _make_shop(admin, "noupi")
    assert admin.put(f"{BASE}/api/admin/platform", json={"upi_id": ""}).status_code == 200
    try:
        b = _billing(shop)
        assert b["fee_due"] == 1500 and not b["upi_id"]
        assert requests.get(f"{BASE}/api/dashboard/billing/qr.svg", headers=_login(shop)).status_code == 404
    finally:
        _open_signups(admin)


def test_approved_signup_counts_as_paid_and_shows_in_the_shops_list():
    admin = _terms_admin()
    body = _signup_body("terms-approve")
    slug = requests.post(f"{BASE}/api/join/signup", json=body).json()["slug"]
    pending = [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == slug][0]
    assert admin.post(f"{BASE}/api/admin/signups/{pending['id']}/approve").status_code == 200
    shop = {"email": body["email"], "password": body["password"]}
    b = _billing(shop)
    assert b["fee_due"] == 0 and b["onboarding_paid"] is True and b["onboarding_fee"] == 2000 and b["commission_pct"] == 5.0
    row = _shop_row(admin, pending["id"])
    assert row["onboarding_paid"] is True and row["phone"] == body["phone"]


def test_admin_and_owner_pages_have_the_new_fields_and_buttons():
    import pathlib
    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    html = (front / "admin.html").read_text(encoding="utf-8")
    js = (front / "admin.js").read_text(encoding="utf-8")
    for el in ("shopAddress", "shopPhone", "shopFee", "shopFeePaid", "shopCommPct", "ownerEmail"):
        assert f'id="{el}"' in html, el
    for token in ("onboarding_paid", "onboarding_fee", "address", "mark-paid", "save-details"):
        assert token in js, token
    dash = (front / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="billing-card"' in dash and "/api/dashboard/billing" in dash and "fee_due" in dash


# ---------------------------------------------------------------------------
# Terms and Conditions page, agreeing to it, and the "connect your shop PC" prompt
# ---------------------------------------------------------------------------

def test_terms_page_is_public_plain_and_covers_the_agreed_points():
    r = requests.get(f"{BASE}/terms")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    html = r.text
    for needle in ('id="shop-owners"', 'id="customers"', "Terms and Conditions", "Setup fee", "Commission", "UPI",
                   "24 hours", "pay the shop directly", "Telangana", "Last updated"):
        assert needle in html, needle
    assert "<script" not in html.lower(), "the terms page needs no JavaScript"
    assert requests.get(f"{BASE}/terms", allow_redirects=False).headers.get("X-Content-Type-Options") == "nosniff"


def test_signup_needs_the_agree_box_and_remembers_when_it_was_ticked():
    admin = _terms_admin()
    for bad in (None, False, "yes", 1, "true"):
        body = _signup_body("noagree")
        if bad is None:
            body.pop("accepted_terms")
        else:
            body["accepted_terms"] = bad
        r = requests.post(f"{BASE}/api/join/signup", json=body)
        assert r.status_code == 422 and "Terms" in r.json()["detail"], (bad, r.status_code, r.text)
    body = _signup_body("agree")
    r = requests.post(f"{BASE}/api/join/signup", json=body)
    assert r.status_code == 200, r.text
    pending = [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == r.json()["slug"]][0]
    assert admin.post(f"{BASE}/api/admin/signups/{pending['id']}/approve").status_code == 200
    row = _shop_row(admin, pending["id"])
    assert row["terms_accepted_at"], "the time the box was ticked must be stored"
    assert _billing({"email": body["email"], "password": body["password"]})["terms_accepted"] is True


def test_owner_agrees_to_the_terms_once_and_the_admin_can_see_it():
    admin = _terms_admin()
    shop = _make_shop(admin, "terms")
    assert _billing(shop)["terms_accepted"] is False
    assert _shop_row(admin, shop["id"])["terms_accepted_at"] is None
    auth = _login(shop)
    assert requests.post(f"{BASE}/api/dashboard/terms/accept").status_code in (401, 403)
    r = requests.post(f"{BASE}/api/dashboard/terms/accept", headers=auth)
    assert r.status_code == 200 and r.json()["accepted"] is True, r.text
    first = _shop_row(admin, shop["id"])["terms_accepted_at"]
    assert first and _billing(shop)["terms_accepted"] is True
    assert requests.post(f"{BASE}/api/dashboard/terms/accept", headers=auth).status_code == 200
    assert _shop_row(admin, shop["id"])["terms_accepted_at"] == first, "agreeing again must keep the first date"
    # staff cannot agree on the owner's behalf
    staff_email = f"terms-staff-{secrets.token_hex(3)}@shop.example"
    assert admin.post(f"{BASE}/api/admin/shops/{shop['id']}/users",
                      json={"email": staff_email, "password": "staff-pass-77", "role": "staff"}).status_code == 200
    staff = _login({"email": staff_email, "password": "staff-pass-77"})
    assert requests.post(f"{BASE}/api/dashboard/terms/accept", headers=staff).status_code == 403


def test_queue_tells_the_dashboard_if_the_shop_pc_was_ever_connected():
    admin = _terms_admin()
    shop = _make_shop(admin, "pc")
    auth = _login(shop)
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=auth).json()
    assert q["agent_online"] is False and q["agent_ever_connected"] is False
    hb = requests.post(f"{BASE}/api/jobs/heartbeat", json={"version": "1.0.0", "printer_names": ["HP LaserJet"]},
                       headers={"X-Api-Key": _pair(shop["pairing_code"])})
    assert hb.status_code == 200, hb.text
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=auth).json()
    assert q["agent_online"] is True and q["agent_ever_connected"] is True


def test_dashboard_join_and_admin_pages_have_the_terms_and_connect_prompt():
    import pathlib
    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    dash = (front / "dashboard.html").read_text(encoding="utf-8")
    for token in ('id="connect-banner"', 'class="cb-hand"', 'id="cb-btn"', "prefers-reduced-motion", "agent_ever_connected",
                  'id="terms-strip"', "/api/dashboard/terms/accept", 'href="/terms"'):
        assert token in dash, token
    join = (front / "join.html").read_text(encoding="utf-8")
    assert 'id="agree"' in join and "accepted_terms" in join and 'href="/terms"' in join
    assert "/terms" in (front / "admin.js").read_text(encoding="utf-8"), "the WhatsApp message should link the terms"


# ---------------------------------------------------------------------------
# One look for every page, a clean start page, Quick Print explained, no Auto-UPI box
# ---------------------------------------------------------------------------

def _front_dir():
    import pathlib
    return pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"


def test_one_shared_theme_file_is_served_and_every_page_uses_it():
    import re
    css = requests.get(f"{BASE}/static/theme.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css"), css.headers
    for token in ("--ink:", "--line:", "--bg:", "--accent:", "--green:", "--red:", "--radius:"):
        assert token in css.text, token
    for path in ("/", "/join", "/terms", "/dashboard", "/admin"):
        assert "/static/theme.css" in requests.get(f"{BASE}{path}").text, path
    front = _front_dir()
    assert "/static/theme.css" in (front / "index.html").read_text(encoding="utf-8")
    for name in ("portal.html", "dashboard.html", "index.html", "join.html", "terms.html"):
        page = (front / name).read_text(encoding="utf-8")
        assert not re.search(r":root\s*\{[^}]*#[0-9a-fA-F]{3,6}", page), f"{name} keeps its own copy of the colours"


def test_pages_use_no_colours_from_other_palettes():
    banned = {"#94A3B8", "#64748B", "#4F46E5", "#6D28D9", "#EDE9FE", "#F5F3FF", "#059669", "#1D4ED8"}
    import re
    front = _front_dir()
    for name in ("admin.html", "admin.js", "dashboard.html", "index.html", "portal.html", "join.html", "terms.html", "theme.css"):
        used = {h.upper() for h in re.findall(r"#[0-9a-fA-F]{6}\b", (front / name).read_text(encoding="utf-8"))}
        assert not (used & banned), (name, used & banned)


def test_home_page_is_a_clean_start_page_without_dev_logins():
    html = requests.get(f"{BASE}/").text
    for bad in ("admin123", "staff123", "printq.local", "varna.local", "LAN URL", "192.0.2", "Consumer Dashboard", "SaaS Control"):
        assert bad not in html, bad
    for good in ('href="/join"', 'href="/dashboard"', 'href="/terms"'):
        assert good in html, good


def test_owner_screens_have_no_auto_upi_box_no_portals_button_and_quick_print_explains_itself():
    front = _front_dir()
    dash = (front / "dashboard.html").read_text(encoding="utf-8")
    assert "Auto-UPI" not in dash and "set-api-key" not in dash and "set-webhook-url" not in dash
    assert "Portals" not in dash and "Portals" not in (front / "admin.html").read_text(encoding="utf-8")
    import re
    assert re.search(r'<button[^>]*id="qp-btn"', dash), "Quick Print must be a button that explains first"
    assert 'id="qp-dialog"' in dash and "only works on the shop PC" in dash and 'href="http://127.0.0.1:8766/"' in dash


def test_every_page_scales_to_the_screen_and_the_wide_ones_have_a_pc_layout():
    front = _front_dir()
    for name in ("portal.html", "dashboard.html", "index.html", "join.html", "terms.html", "admin.html"):
        page = (front / name).read_text(encoding="utf-8")
        assert 'name="viewport"' in page and "width=device-width" in page, name
        assert "@media" in page, name
    # the start page and the sign-up page use the width of a PC screen instead of one thin column
    for name in ("portal.html", "join.html"):
        assert "@media (min-width: 900px)" in (front / name).read_text(encoding="utf-8"), name
    dash = (front / "dashboard.html").read_text(encoding="utf-8")
    assert "calc((100% - 1140px) / 2" in dash, "header and tabs should line up with the page on wide screens"


def test_home_and_signup_pages_sell_the_real_benefit_and_never_promise_no_queue():
    """Varna's point: no files on WhatsApp and no saving customers' numbers. The queue stays, so never claim it goes away."""
    front = _front_dir()
    home = requests.get(f"{BASE}/").text
    assert "WhatsApp" in home and "number" in home and "queue" in home.lower()
    for promise in ("without waiting", "skip the queue", "skip the line", "no queue", "no waiting"):
        assert promise not in home.lower(), promise
    join = (front / "join.html").read_text(encoding="utf-8")
    assert "WhatsApp" in join and "saving customers" in join and "queue" in join.lower()


def test_files_of_a_finished_order_are_deleted_and_a_reprint_says_so():
    """H1: once an order is collected (and the undo period is over) its files are deleted; asking to print it
    again gives a clear 409 instead of a failed print. Before that the shop can still undo and reprint."""
    import io
    import pypdf
    from datetime import datetime, timedelta
    from app import cleanup
    from app.models import Job

    admin_tok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"}).json()["access_token"]
    admin_h = {"Authorization": f"Bearer {admin_tok}"}
    slug = f"finished-{secrets.token_hex(4)}"
    sc = requests.post(f"{BASE}/api/admin/shops", headers=admin_h, json={"name": "Finished Files", "slug": slug, "owner_email": f"{slug}@varna.local", "commission_pct": 5.0}).json()
    shop_tok = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": f"{slug}@varna.local", "password": sc["temp_password"]}).json()["access_token"]
    shop_h = {"Authorization": f"Bearer {shop_tok}"}

    buf = io.BytesIO()
    w = pypdf.PdfWriter()
    w.add_blank_page(595, 842)
    w.write(buf)
    up = requests.post(f"{BASE}/s/{slug}/upload-file", files={"file": ("doc.pdf", buf.getvalue(), "application/pdf")}).json()
    jf_id, jf_sec = up["job_file_id"], up["upload_secret"]
    for _ in range(25):
        if requests.get(f"{BASE}/s/{slug}/files/{jf_id}", params={"secret": jf_sec}).json()["upload_status"] == "ready":
            break
        time.sleep(0.1)
    job_res = requests.post(
        f"{BASE}/s/{slug}/jobs",
        json={"customer_name": "Finished", "customer_phone": "9876543299", "files": [{"job_file_id": jf_id, "upload_secret": jf_sec, "color_mode": "bw", "sides": "single", "paper_size": "A4", "copies": 1}]},
    )
    assert job_res.status_code == 200, job_res.text
    jid = job_res.json()["job_id"]

    def detail():
        return requests.get(f"{BASE}/api/dashboard/queue/{jid}", headers=shop_h).json()

    # Not finished yet: a sweep leaves the files alone
    cleanup.cleanup_finished_files()
    assert detail()["files"][0]["has_pdf"] is True and detail()["files_deleted"] is False

    # Collected, but inside the undo period: files stay and the shop can still reprint
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "collected"}).status_code == 200
    cleanup.cleanup_finished_files()
    assert detail()["files"][0]["has_pdf"] is True
    assert requests.post(f"{BASE}/api/dashboard/jobs/{jid}/reprint", headers=shop_h).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "collected"}).status_code == 200

    # Undo period over: the sweep deletes the files, the order stays
    with _Session() as db:
        db.query(Job).filter(Job.id == jid).update({"updated_at": datetime.utcnow() - timedelta(minutes=11)})
        db.commit()
    assert cleanup.cleanup_finished_files() >= 1
    d = detail()
    assert d["status"] == "collected" and d["files_deleted"] is True and d["files"][0]["has_pdf"] is False

    # Every way of printing it again says why it cannot
    for r in (
        requests.post(f"{BASE}/api/dashboard/jobs/{jid}/reprint", headers=shop_h),
        requests.post(f"{BASE}/api/dashboard/jobs/{jid}/print", headers=shop_h),
        requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=shop_h, json={"status": "queued"}),
        requests.patch(f"{BASE}/api/dashboard/queue/{jid}/status", headers=shop_h, json={"status": "queued"}),
    ):
        assert r.status_code == 409, r.text
        assert "deleted" in r.json()["detail"].lower() and "send it again" in r.json()["detail"].lower()
    assert detail()["status"] == "collected"   # nothing was changed by the refused requests


def test_dashboard_tells_the_owner_when_an_orders_files_are_deleted():
    """H1: the job window says the files were deleted and does not offer a reprint that cannot work."""
    import pathlib
    html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    assert "files_deleted" in html and "Files deleted" in html


# ---------------------------------------------------------------------------
# Audit H3: upload quotas and the free-disk floor on the public upload routes
# ---------------------------------------------------------------------------

def test_a_shops_daily_upload_quota_answers_429_and_other_shops_keep_working(monkeypatch):
    from app.config import settings
    from app import uploadguard
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 1)
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)    # every test client is 127.0.0.1: judge the shop alone
    shop, other = _new_shop("quota"), _new_shop("quota2")
    base = f"{BASE}/s/{shop['slug']}/upload-chunk"
    part = b"x" * (600 * 1024)

    uid = requests.post(f"{base}/init", json={"filename": "a.pdf", "total_size": len(part)}).json()["upload_id"]
    assert requests.put(f"{base}/{uid}/0", data=part).status_code == 200
    assert uploadguard.used_today("shop", shop["id"]) == len(part)
    requests.put(f"{base}/{uid}/0", data=part)                    # the same chunk sent again is not counted twice
    assert uploadguard.used_today("shop", shop["id"]) == len(part)

    # another 600 KB file no longer fits in 1 MB: refused at the start, before the phone sends anything
    r = requests.post(f"{base}/init", json={"filename": "b.pdf", "total_size": len(part)})
    assert r.status_code == 429, r.text
    assert r.headers["X-Upload-Limit"] == "quota" and int(r.headers["Retry-After"]) > 0
    assert "upload limit" in r.json()["detail"]
    # a client that lies about the size still cannot get past it: the bytes actually received are counted
    uid2 = requests.post(f"{base}/init", json={"filename": "c.pdf", "total_size": 1}).json()["upload_id"]
    r = requests.put(f"{base}/{uid2}/0", data=part)
    assert r.status_code == 429 and r.headers["X-Upload-Limit"] == "quota", (r.status_code, r.text)
    # a single-file upload is refused before its body is read
    pdf = b"%PDF-1.4 " + b"y" * (600 * 1024)
    r = requests.post(f"{BASE}/s/{shop['slug']}/upload-file", files={"file": ("d.pdf", pdf, "application/pdf")})
    assert r.status_code == 429 and r.headers["X-Upload-Limit"] == "quota", (r.status_code, r.text)

    # a different shop has its own quota
    assert requests.post(f"{BASE}/s/{other['slug']}/upload-file", files={"file": ("e.pdf", pdf, "application/pdf")}).status_code == 200
    # small files still fit in what is left of the quota (1 MB - 600 KB)
    assert requests.post(f"{BASE}/s/{shop['slug']}/upload-file", files={"file": ("f.pdf", b"%PDF-1.4 tiny", "application/pdf")}).status_code == 200


def test_a_single_upload_over_quota_is_deleted_again(monkeypatch):
    """When the real size does not fit (the declared size was wrong or missing), the stored file is removed and nothing is counted."""
    import io
    from fastapi import BackgroundTasks, HTTPException
    from types import SimpleNamespace
    from app.config import settings
    from app import uploadguard
    from app.routers import shop_public

    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 1)
    shop = _new_shop("quotadel")
    uploadguard.charge(shop["id"], "127.0.0.1", 1024 * 1024 - 100)       # 100 bytes of quota left
    upload = SimpleNamespace(filename="late.pdf", file=io.BytesIO(b"%PDF-1.4 " + b"z" * 5000))
    db = _Session()
    try:
        with pytest.raises(HTTPException) as err:
            shop_public._store_uploaded_file(shop["slug"], upload, db, BackgroundTasks(), "127.0.0.1")
    finally:
        db.close()
    assert err.value.status_code == 429
    assert uploadguard.used_today("shop", shop["id"]) == 1024 * 1024 - 100
    pending = os.path.join(os.path.abspath(os.environ["UPLOAD_DIR"]), f"shop_{shop['id']}", "pending")
    assert not os.path.isdir(pending) or os.listdir(pending) == []       # no file and no empty folder left behind


def test_low_disk_answers_503_while_existing_orders_stay_readable(monkeypatch):
    from app.config import settings
    ready = _up_pdf(2)                                          # an upload that already exists
    base = f"{BASE}/s/test-shop"
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 10 ** 9)  # a floor no disk can meet = a full disk

    pdf = b"%PDF-1.4 small"
    r = requests.post(f"{base}/upload-file", files={"file": ("n.pdf", pdf, "application/pdf")})
    assert r.status_code == 503 and r.headers["X-Upload-Limit"] == "disk" and r.headers.get("Retry-After"), (r.status_code, r.text)
    assert "try again" in r.json()["detail"]
    r = requests.post(f"{base}/upload-chunk/init", json={"filename": "n.pdf", "total_size": 10})
    assert r.status_code == 503 and r.headers["X-Upload-Limit"] == "disk"

    # what is already on the server is untouched: the file can be read, and an order can still be placed with it
    st = requests.get(f"{base}/files/{ready['job_file_id']}", params={"secret": ready["upload_secret"]})
    assert st.status_code == 200 and st.json()["upload_status"] == "ready"
    order = requests.post(f"{base}/jobs", json={
        "customer_name": "Disk Full", "customer_phone": "9876500001", "payment_method": "counter", "files": [ready],
    })
    assert order.status_code == 200, order.text
    assert requests.get(f"{base}/config").status_code == 200

    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 0)         # space is back: uploads work again
    assert requests.post(f"{base}/upload-file", files={"file": ("n.pdf", pdf, "application/pdf")}).status_code == 200


def test_a_full_disk_stops_a_chunked_upload_at_the_join_without_losing_the_parts(monkeypatch):
    from app.config import settings
    shop = _new_shop("diskjoin")
    base = f"{BASE}/s/{shop['slug']}/upload-chunk"
    import io, pypdf
    buf = io.BytesIO(); w = pypdf.PdfWriter(); w.add_blank_page(595, 842); w.write(buf)
    data = buf.getvalue()
    uid = requests.post(f"{base}/init", json={"filename": "j.pdf", "total_size": len(data)}).json()["upload_id"]
    assert requests.put(f"{base}/{uid}/0", data=data).status_code == 200

    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 10 ** 9)
    r = requests.put(f"{base}/{uid}/1", data=b"more")             # a chunk is refused too
    assert r.status_code == 503 and r.headers["X-Upload-Limit"] == "disk"
    r = requests.post(f"{base}/{uid}/complete", json={"total_chunks": 1})
    assert r.status_code == 503 and r.headers["X-Upload-Limit"] == "disk", (r.status_code, r.text)

    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 0)          # the parts were kept: finishing now just works
    r = requests.post(f"{base}/{uid}/complete", json={"total_chunks": 1})
    assert r.status_code == 200, r.text
    assert r.json()["job_file_id"]


def test_each_shop_has_its_own_file_size_limit_and_the_page_is_told_the_real_one(monkeypatch):
    from app.config import settings
    from app.models import Shop
    small, big = _new_shop("small"), _new_shop("big")
    db = _Session()
    try:
        db.query(Shop).filter(Shop.id == small["id"]).update({"max_file_size_mb": 1})
        db.query(Shop).filter(Shop.id == big["id"]).update({"max_file_size_mb": 900})
        db.commit()
    finally:
        db.close()
    assert requests.get(f"{BASE}/s/{small['slug']}/config").json()["max_file_size_mb"] == 1
    assert requests.get(f"{BASE}/s/{big['slug']}/config").json()["max_file_size_mb"] == settings.MAX_FILE_SIZE_MB   # capped by the ceiling
    # a new shop gets the 100 MB default
    fresh = _new_shop("fresh")
    assert requests.get(f"{BASE}/s/{fresh['slug']}/config").json()["max_file_size_mb"] == 100

    # 2 MB file to the 1 MB shop: refused up front from the declared size, with the usual message
    two_mb = b"%PDF-1.4 " + b"q" * (2 * 1024 * 1024)
    r = requests.post(f"{BASE}/s/{small['slug']}/upload-file", files={"file": ("big.pdf", two_mb, "application/pdf")})
    assert r.status_code == 400 and "max size of 1 MB" in r.json()["detail"], (r.status_code, r.text)
    r = requests.post(f"{BASE}/s/{small['slug']}/upload-chunk/init", json={"filename": "big.pdf", "total_size": len(two_mb)})
    assert r.status_code == 400 and "max size of 1 MB" in r.json()["detail"], (r.status_code, r.text)
    # a file that fits is fine
    r = requests.post(f"{BASE}/s/{small['slug']}/upload-file", files={"file": ("ok.pdf", b"%PDF-1.4 ok", "application/pdf")})
    assert r.status_code == 200, r.text


def test_the_upload_page_stops_retrying_when_the_server_says_quota_or_disk():
    import pathlib
    html = (pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "X-Upload-Limit" in html and "noRetry" in html


def test_burst_of_simultaneous_single_uploads_never_freezes_the_server(monkeypatch):
    """The quota and disk checks must not take a second database connection while the request holds one:
    with many uploads at once that would use up the connection pool and stall everything until the pool timeout."""
    import concurrent.futures as cf
    import io
    import pypdf
    from app.routers import shop_public

    # Converting 120 files is slow work that has nothing to do with this check, so skip it here.
    monkeypatch.setattr(shop_public, "process_job_file", lambda *a, **k: None)
    shop = _new_shop("burst2")
    buf = io.BytesIO(); w = pypdf.PdfWriter(); w.add_blank_page(595, 842); w.write(buf)
    pdf = buf.getvalue()

    def hit(i: int) -> int:
        return requests.post(f"{BASE}/s/{shop['slug']}/upload-file", files={"file": (f"b{i}.pdf", pdf, "application/pdf")}, timeout=25).status_code

    t0 = time.time()
    with cf.ThreadPoolExecutor(60) as ex:
        codes = list(ex.map(hit, range(120)))
    took = time.time() - t0
    assert set(codes) == {200}, {c: codes.count(c) for c in set(codes)}
    assert took < 40, f"server stalled: {took:.0f}s for 120 uploads"
    from app import uploadguard
    assert uploadguard.used_today("shop", shop["id"]) == 120 * len(pdf)      # every upload was counted exactly once


def test_h6_owner_dashboard_reports_an_update_for_an_older_shop_pc():
    """Audit H6: a shop PC running an older app version makes /api/dashboard/queue carry an update notice."""
    import zipfile
    from pathlib import Path
    from app.config import settings

    kept = Path(settings.UPLOAD_DIR) / "_shop_pc_app.zip"
    kept.parent.mkdir(parents=True, exist_ok=True)
    backup = kept.read_bytes() if kept.exists() else None
    login = requests.post(f"{BASE}/api/dashboard/auth/login", json={"email": "admin@varna.local", "password": "admin123"})
    owner_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    agent_h = {"X-Api-Key": TEST_API_KEY}
    sha = "cd" * 32
    try:
        with zipfile.ZipFile(kept, "w") as z:
            z.writestr("Varna-ShopPC/Varna.exe", b"MZ")
            z.writestr("Varna-ShopPC/VERSION.txt", f"version=9.9.0\r\nsha256={sha}\r\nbuilt=2026-12-22T10:00:00Z\r\n")
        beat = lambda v: requests.post(f"{BASE}/api/jobs/heartbeat", headers=agent_h, json={"version": v, "printer_names": ["HP LaserJet"]})
        assert beat("1.3.0").status_code == 200
        q = requests.get(f"{BASE}/api/dashboard/queue", headers=owner_h)
        assert q.json()["agent_update"] == {"latest": "9.9.0", "current": "1.3.0", "sha256": sha}
        # the same screen must not be answered 304 from a stale copy once the PC has updated
        etag = q.headers["etag"]
        assert beat("9.9.0").status_code == 200
        q2 = requests.get(f"{BASE}/api/dashboard/queue", headers={**owner_h, "If-None-Match": etag})
        assert q2.status_code == 200 and q2.json()["agent_update"] is None
    finally:
        if backup is None:
            kept.unlink(missing_ok=True)
        else:
            kept.write_bytes(backup)
        requests.post(f"{BASE}/api/jobs/heartbeat", headers=agent_h, json={"version": "1.1.0", "printer_names": ["HP LaserJet"]})


# ===========================================================================
# H2: shop keys are stored hashed, can be reset, and the UPI webhook has its own secret
# ===========================================================================

def _forget_bad_key_guesses():
    from app import ratelimit
    ratelimit._BUCKETS.pop(("bad_api_key", "127.0.0.1"), None)


def _raw_shop_row(shop_id: int) -> dict:
    from sqlalchemy import text
    db = _Session()
    try:
        row = db.execute(text("SELECT * FROM shops WHERE id = :i"), {"i": shop_id}).mappings().one()
        return dict(row)
    finally:
        db.close()


def _agent_gets(key: str) -> int:
    return requests.get(f"{BASE}/api/jobs", headers={"X-API-Key": key}).status_code


def test_h2_the_database_never_holds_a_shop_key_in_the_clear():
    import hashlib
    shop = _new_shop("h2-hash")
    row = _raw_shop_row(shop["id"])
    assert "api_key" not in row, "the plain-text column must be gone"
    assert row["api_key_hash"] == hashlib.sha256(shop["key"].encode()).hexdigest()
    assert row["api_key_prefix"] == shop["key"][:8] and row["api_key_set_at"] is not None
    assert shop["key"] not in repr(row)
    assert _agent_gets(shop["key"]) == 200


def test_h2_pairing_gives_the_pc_a_fresh_key_and_the_old_key_stops():
    shop = _new_shop("h2-pair")
    auth = _login(shop)
    code = lambda: requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=auth).json()["pairing_code"]
    first = _pair(code())
    assert len(first) == 64 and first != shop["key"]
    assert _agent_gets(first) == 200 and _agent_gets(shop["key"]) == 401
    second = _pair(code())
    assert second != first
    assert _agent_gets(second) == 200 and _agent_gets(first) == 401
    assert _raw_shop_row(shop["id"])["api_key_prefix"] == second[:8]
    _forget_bad_key_guesses()


def test_h2_reset_stops_the_old_key_at_once_is_logged_and_is_for_owners_only():
    from app.models import AuditLog
    shop = _new_shop("h2-reset")
    auth = _login(shop)
    staff = _staff_auth(shop)
    assert _agent_gets(shop["key"]) == 200
    assert requests.post(f"{BASE}/api/dashboard/shop/agent-key/reset", headers=staff).status_code == 403
    assert _agent_gets(shop["key"]) == 200, "staff must not be able to cut the shop PC off"
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-key/reset", headers=auth)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _agent_gets(shop["key"]) == 401
    row = _raw_shop_row(shop["id"])
    assert row["api_key_hash"] is None and row["api_key_prefix"] is None
    # the owner can see the PC is cut off, and a new code brings it back
    assert requests.get(f"{BASE}/api/dashboard/shop/settings", headers=auth).json()["agent_key"] == {"set": False, "prefix": None, "set_at": None}
    code = requests.post(f"{BASE}/api/dashboard/shop/pairing-code", headers=auth).json()["pairing_code"]
    assert _agent_gets(_pair(code)) == 200
    db = _Session()
    try:
        logged = db.query(AuditLog).filter(AuditLog.shop_id == shop["id"], AuditLog.action == "agent_key_reset").all()
        assert len(logged) == 1 and shop["key"] not in (logged[0].detail or "")
    finally:
        db.close()
    _forget_bad_key_guesses()


def test_h2_the_owner_sees_only_the_start_of_the_key():
    shop = _new_shop("h2-show")
    r = requests.get(f"{BASE}/api/dashboard/shop/settings", headers=_login(shop))
    info = r.json()["agent_key"]
    assert info["set"] is True and info["prefix"] == shop["key"][:8] and info["set_at"]
    assert shop["key"] not in r.text and "api_key" not in r.json()


def test_h2_the_upi_webhook_has_its_own_secret_that_cannot_call_agent_routes():
    import hashlib
    shop = _new_shop("h2-hook")
    auth = _login(shop)
    hook = f"{BASE}/api/upi-webhook/{shop['slug']}"
    body = {"raw_text": "A/C X1 credited by Rs 10.00 UTR 111122223333"}
    post = lambda secret=None, **h: requests.post(hook, json=body, headers=({"X-Webhook-Secret": secret} if secret else {}) | h)

    # no secret made yet: nothing opens the webhook, not even the PC key
    assert post(shop["key"]).status_code == 401
    assert post(**{"X-API-Key": shop["key"]}).status_code == 401

    made = requests.post(f"{BASE}/api/dashboard/shop/webhook-secret", headers=auth)
    assert made.status_code == 200, made.text
    secret = made.json()["secret"]
    assert len(secret) >= 32 and secret != shop["key"]
    assert post(secret).status_code == 200
    # the two secrets are not interchangeable
    assert _agent_gets(secret) == 401
    assert post(shop["key"]).status_code == 401
    # a new secret replaces the old one, and only a hash is stored
    newer = requests.post(f"{BASE}/api/dashboard/shop/webhook-secret", headers=auth).json()["secret"]
    assert newer != secret and post(secret).status_code == 401 and post(newer).status_code == 200
    row = _raw_shop_row(shop["id"])
    assert row["webhook_secret_hash"] == hashlib.sha256(newer.encode()).hexdigest() and newer not in repr(row)
    # resetting the PC key leaves the webhook alone
    requests.post(f"{BASE}/api/dashboard/shop/agent-key/reset", headers=auth)
    assert post(newer).status_code == 200
    # another shop's secret does not open this shop's webhook
    other = _new_shop("h2-hook2")
    other_secret = requests.post(f"{BASE}/api/dashboard/shop/webhook-secret", headers=_login(other)).json()["secret"]
    assert post(other_secret).status_code == 401
    _forget_bad_key_guesses()


def test_h2_the_seeded_test_shop_webhook_still_works_with_its_secret():
    r = requests.post(f"{BASE}/api/upi-webhook/test-shop", json={"raw_text": "nothing here"}, headers={"X-Webhook-Secret": TEST_WEBHOOK_SECRET})
    assert r.status_code == 200
    assert requests.post(f"{BASE}/api/upi-webhook/test-shop", json={"raw_text": "x"}, headers={"X-API-Key": TEST_API_KEY}).status_code == 401
    _forget_bad_key_guesses()


def test_h2_the_zip_carries_a_one_time_code_for_a_day_and_a_new_pc_pairs_with_it(app_zip):
    import configparser
    from datetime import datetime, timedelta
    shop = _new_shop("h2-zip")
    auth = _login(shop)

    def download_code():
        link = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth).json()["url"]
        ini = _read_zip(requests.get(BASE + link).content)["Varna-ShopPC/config.ini"].decode()
        cfg = configparser.ConfigParser()
        cfg.read_string(ini)
        assert shop["key"] not in ini and "api_key" not in cfg["server"]
        return cfg["server"]["pairing_code"]

    code = download_code()
    expires = _raw_shop_row(shop["id"])["pairing_code_expires_at"]
    expires = datetime.fromisoformat(expires) if isinstance(expires, str) else expires
    assert timedelta(hours=23) < expires - datetime.utcnow() <= timedelta(hours=24, minutes=1), "a downloaded app has a day to be opened"
    key = _pair(code)
    assert _agent_gets(key) == 200 and _agent_gets(shop["key"]) == 401
    assert requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": code}).status_code == 401, "one use only"
    # downloading again makes a new code and the earlier one stops (the newest download is the one to use)
    stale = download_code()
    fresh = download_code()
    assert stale != fresh and requests.post(f"{BASE}/api/jobs/pair", json={"pairing_code": stale}).status_code == 401
    assert _agent_gets(_pair(fresh)) == 200
    _forget_bad_key_guesses()


def test_h2_a_shop_made_by_the_admin_has_no_key_until_its_pc_pairs():
    import secrets as _s
    admin = _admin_session(_new_admin("h2"))
    r = admin.post(f"{BASE}/api/admin/shops", json={"name": "H2 Admin Shop", "owner_email": f"h2-{_s.token_hex(3)}@varna.local", "commission_pct": 5.0})
    assert r.status_code == 200, r.text
    made = r.json()
    assert "api_key" not in made and made["pairing_code"].startswith(f"PQ-{made['id']}-")
    row = _raw_shop_row(made["id"])
    assert row["api_key_hash"] is None
    key = _pair(made["pairing_code"])
    assert _agent_gets(key) == 200

    # the admin can cut the shop PC off, and owners cannot use the admin route
    owner_like = _new_shop("h2-notadmin")
    assert requests.post(f"{BASE}/api/admin/shops/{made['id']}/agent-key/reset", headers=_login(owner_like)).status_code in (401, 403)
    assert _agent_gets(key) == 200
    assert admin.post(f"{BASE}/api/admin/shops/{made['id']}/agent-key/reset").status_code == 200
    assert _agent_gets(key) == 401
    assert admin.post(f"{BASE}/api/admin/shops/999999/agent-key/reset").status_code == 404
    _forget_bad_key_guesses()


def test_h2_a_self_signup_shop_gets_no_key_until_its_pc_pairs():
    from app.models import Shop
    admin = _platform_admin()
    _open_signups(admin)
    body = _signup_body("h2key")
    r = requests.post(f"{BASE}/api/join/signup", json=body)
    assert r.status_code == 200, r.text
    db = _Session()
    try:
        shop_id = db.query(Shop).filter(Shop.slug == r.json()["slug"]).one().id
    finally:
        db.close()
    assert _raw_shop_row(shop_id)["api_key_hash"] is None
    pending = [s for s in admin.get(f"{BASE}/api/admin/signups").json() if s["slug"] == r.json()["slug"]][0]
    approved = admin.post(f"{BASE}/api/admin/signups/{pending['id']}/approve").json()
    key = _pair(approved["pairing_code"])
    assert _agent_gets(key) == 200
    _forget_bad_key_guesses()


def test_h2_an_app_that_cannot_pair_itself_is_never_handed_out_and_no_code_is_spent(monkeypatch, app_zip):
    """An app built before this change cannot read a pairing code and would stop with an error on the shop PC."""
    from app import agent_bundle
    shop = _new_shop("h2-old")
    auth = _login(shop)
    before = _raw_shop_row(shop["id"])["pairing_code_hash"]
    for version in ("1.3.0", None):             # an old release, and one built before VERSION.txt existed
        agent_bundle._cache_path().unlink(missing_ok=True)
        monkeypatch.setattr(agent_bundle, "_download", lambda url, dest, v=version: _fake_app_zip(dest, version=v))
        r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth)
        assert r.status_code == 503 and "being updated" in r.json()["detail"], (version, r.text)
    assert _raw_shop_row(shop["id"])["pairing_code_hash"] == before, "a refused download must not replace the shop's pairing code"


def test_h2_an_old_kept_copy_is_replaced_at_once_when_a_newer_release_exists(monkeypatch, app_zip):
    from app import agent_bundle
    shop = _new_shop("h2-newer")
    auth = _login(shop)
    monkeypatch.setattr(agent_bundle, "_download", lambda url, dest: _fake_app_zip(dest, version="1.3.0"))
    assert requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth).status_code == 503
    fetched = []

    def newer(url, dest):
        fetched.append(url)
        _fake_app_zip(dest, version="1.4.0")

    monkeypatch.setattr(agent_bundle, "_download", newer)
    r = requests.post(f"{BASE}/api/dashboard/shop/agent-download", headers=auth)
    assert r.status_code == 200 and len(fetched) == 1, "the release was rebuilt: no need to wait for the six-hour copy to expire"
    zipped = _read_zip(requests.get(BASE + r.json()["url"]).content)
    assert b"pairing_code" in zipped["Varna-ShopPC/config.ini"] and len(fetched) == 1


def test_h2_the_first_app_that_can_pair_is_the_one_the_server_asks_for():
    import re
    from pathlib import Path
    from app import agent_bundle, agent_release
    src = (Path(__file__).resolve().parents[2] / "agent" / "agent.py").read_text(encoding="utf-8")
    version = re.search(r'^AGENT_VERSION = "([0-9.]+)"', src, re.M).group(1)
    assert not agent_release.is_older(version, agent_bundle.MIN_PAIRING_APP_VERSION), "agent.py must be at least the version the server requires"
    assert "def ensure_paired" in src


# ===========================================================================
# T2: tenant isolation. Shop A can never read, change or even confirm the existence of what belongs to shop B.
#
# One shop PC key, one owner login or one shop address belongs to ONE shop. These tests give shop A every kind of
# credential and then reach for shop B's orders, files, printers, prices and passwords through EVERY route that takes
# an id (or that lists things). Each attempt must be refused, and shop B's rows must come out exactly as they went in.
# A guard test also fails when somebody adds a route and forgets to put it in this net.
# ===========================================================================

_T2_B_PHONE = "9876500011"

# Routes that take an id (or another shop's address) are listed in _T2_ATTACKS further down.

# Routes with no id that only show or change the logged-in shop's own things: checked for "nothing of B in the answer"
# (lists) and "B unchanged after A uses them" (own actions), plus "must be logged in" for all of them.
_T2_LISTS = {
    ("GET", "/api/dashboard/queue"), ("GET", "/api/dashboard/printers"), ("GET", "/api/dashboard/pricing/rules"),
    ("GET", "/api/dashboard/pricing/binding"), ("GET", "/api/dashboard/pricing/paper"), ("GET", "/api/dashboard/shop/settings"),
    ("GET", "/api/dashboard/reports/today"), ("GET", "/api/dashboard/reports/daily"), ("GET", "/api/dashboard/commission"),
    ("GET", "/api/dashboard/billing"), ("GET", "/api/dashboard/billing/qr.svg"), ("GET", "/api/dashboard/agent/status"),
    ("GET", "/api/dashboard/shop/qr-data"), ("GET", "/api/dashboard/delivery"), ("GET", "/api/jobs"), ("POST", "/api/jobs/heartbeat"),
    ("POST", "/s/{shop_slug}/my-orders"), ("GET", "/s/{shop_slug}/config"),
}
_T2_OWN_ACTIONS = {
    ("POST", "/api/account/change-password"), ("PATCH", "/api/dashboard/shop/settings"),
    ("POST", "/api/dashboard/pricing/rules"), ("POST", "/api/dashboard/pricing/binding"), ("POST", "/api/dashboard/pricing/paper"),
    ("POST", "/api/dashboard/shop/agent-download"), ("POST", "/api/dashboard/shop/agent-key/reset"),
    ("POST", "/api/dashboard/shop/pairing-code"), ("POST", "/api/dashboard/shop/webhook-secret"), ("POST", "/api/dashboard/terms/accept"),
    ("PATCH", "/api/dashboard/delivery"), ("POST", "/api/dashboard/delivery/places"),
}
# Public by design: they carry no shop's private data, or they are how somebody logs in / signs up / pairs with a one-time code.
_T2_PUBLIC = {
    ("GET", "/health"), ("GET", "/api/network-info"), ("GET", "/api/agent/release"), ("GET", "/api/join/info"),
    ("GET", "/api/join/qr.svg"), ("POST", "/api/join/signup"), ("GET", "/api/shop/{shop_slug}/qr.png"),
    ("GET", "/s/{shop_slug}/push-key"), ("POST", "/s/{shop_slug}/upload-file"), ("POST", "/s/{shop_slug}/upload-chunk/init"),
    ("POST", "/api/dashboard/auth/login"), ("POST", "/api/admin/login"), ("POST", "/api/admin/logout"),
    ("POST", "/api/jobs/pair"),
}
_T2_ADMIN_PREFIX = "/api/admin/"      # platform admin only: every route here is swept with shop credentials
# Delivery riders have their own table and token. Every route here is swept with shop credentials (and none) below, and
# must refuse them, except the two a rider uses BEFORE he has a token.
_T2_RIDER_PREFIX = "/api/rider/"
_T2_RIDER_PUBLIC = {("POST", "/api/rider/signup"), ("POST", "/api/rider/login")}


def _t2_spec_routes() -> set:
    from app.main import app
    return {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}


def _t2_dash(w, path, body=None):
    return f"{BASE}/api/dashboard{path}", w["a_auth"], body


def _t2_agent(w, path, body=None):
    return f"{BASE}/api/jobs{path}", {"X-API-Key": w["A"]["key"]}, body


def _t2_front(w, path, body=None, headers=None):
    return f"{BASE}/s/{w['A']['slug']}{path}", dict(headers or {}), body


def _t2_thumb_sig(file_id):
    from app.auth import sign_file_token
    sig, exp = sign_file_token(file_id)
    return f"sig={sig}&exp={exp}"


def _t2_download_sig(shop_id):
    from app.auth import sign_agent_download
    sig, exp = sign_agent_download(shop_id)
    return f"exp={exp}&sig={sig}"


# (method, path as in the OpenAPI spec, builder(world) -> (url, headers, json body), statuses that count as "refused")
# "b" is shop B's stuff; the credentials are always shop A's. 404 = "no such thing" (it must not even confirm it exists).
_T2_ATTACKS = [
    # --- owner dashboard: A's login, B's ids ---
    ("PATCH", "/api/dashboard/jobs/{job_id}/status", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/status", {"status": "cancelled"}), (404,)),
    ("PATCH", "/api/dashboard/jobs/{job_id}/priority", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/priority", {"priority": 2}), (404,)),
    ("PATCH", "/api/dashboard/jobs/{job_id}/payment", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/payment", {"payment_status": "paid"}), (404,)),
    ("PATCH", "/api/dashboard/jobs/{job_id}/delivery", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/delivery", {"action": "out"}), (404,)),
    ("POST", "/api/dashboard/jobs/{job_id}/print", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/print"), (404,)),
    ("POST", "/api/dashboard/jobs/{job_id}/reprint", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/reprint"), (404,)),
    ("GET", "/api/dashboard/jobs/{job_id}/files/{file_id}/pdf", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/files/{w['b']['public_id']}/pdf"), (404,)),
    ("GET", "/api/dashboard/jobs/{job_id}/files/{file_id}/pdf", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/files/{w['b']['file_id']}/pdf"), (404,)),
    ("GET", "/api/dashboard/jobs/{job_id}/files/{file_id}/pdf", lambda w: _t2_dash(w, f"/jobs/{w['a']['job_id']}/files/{w['b']['public_id']}/pdf"), (404,)),   # A's own order, B's file
    ("PATCH", "/api/dashboard/jobs/{job_id}/files/{file_id}/printer", lambda w: _t2_dash(w, f"/jobs/{w['b']['job_id']}/files/{w['b']['file_id']}/printer", {"printer_id": None}), (404,)),
    ("PATCH", "/api/dashboard/jobs/{job_id}/files/{file_id}/printer", lambda w: _t2_dash(w, f"/jobs/{w['a']['job_id']}/files/{w['b']['file_id']}/printer", {"printer_id": None}), (404,)),   # A's order, B's file
    ("PATCH", "/api/dashboard/jobs/{job_id}/files/{file_id}/printer", lambda w: _t2_dash(w, f"/jobs/{w['a']['job_id']}/files/{w['a']['file_id']}/printer", {"printer_id": w["b"]["printer_id"]}), (404,)),   # A's file, B's printer
    ("PATCH", "/api/dashboard/queue/{job_id}/status", lambda w: _t2_dash(w, f"/queue/{w['b']['job_id']}/status", {"status": "cancelled"}), (404,)),
    ("GET", "/api/dashboard/queue/{job_id}", lambda w: _t2_dash(w, f"/queue/{w['b']['job_id']}"), (404,)),
    ("PATCH", "/api/dashboard/printers/{printer_id}", lambda w: _t2_dash(w, f"/printers/{w['b']['printer_id']}", {"display_name": "Hacked", "is_enabled": False}), (404,)),
    ("PUT", "/api/dashboard/pricing/rules/{rule_id}", lambda w: _t2_dash(w, f"/pricing/rules/{w['b']['rule_id']}", {"price_per_page": 0.01, "is_active": False}), (404,)),
    ("DELETE", "/api/dashboard/pricing/rules/{rule_id}", lambda w: _t2_dash(w, f"/pricing/rules/{w['b']['rule_id']}"), (404,)),
    ("PUT", "/api/dashboard/pricing/binding/{opt_id}", lambda w: _t2_dash(w, f"/pricing/binding/{w['b']['binding_id']}", {"name": "Hacked", "price": 0, "is_active": False}), (404,)),
    ("DELETE", "/api/dashboard/pricing/binding/{opt_id}", lambda w: _t2_dash(w, f"/pricing/binding/{w['b']['binding_id']}"), (404,)),
    ("PUT", "/api/dashboard/pricing/paper/{opt_id}", lambda w: _t2_dash(w, f"/pricing/paper/{w['b']['paper_id']}", {"name": "Hacked", "is_active": False}), (404,)),
    ("DELETE", "/api/dashboard/pricing/paper/{opt_id}", lambda w: _t2_dash(w, f"/pricing/paper/{w['b']['paper_id']}"), (404,)),
    ("PUT", "/api/dashboard/delivery/places/{place_id}", lambda w: _t2_dash(w, f"/delivery/places/{w['b']['place_id']}", {"name": "Hacked", "fee": 0, "is_active": False}), (404,)),
    ("DELETE", "/api/dashboard/delivery/places/{place_id}", lambda w: _t2_dash(w, f"/delivery/places/{w['b']['place_id']}"), (404,)),
    # --- the shop PC: A's key, B's ids ---
    ("GET", "/api/jobs/{job_id}", lambda w: _t2_agent(w, f"/{w['b']['job_id']}"), (404,)),
    ("PATCH", "/api/jobs/{job_id}/status", lambda w: _t2_agent(w, f"/{w['b']['job_id']}/status", {"status": "printed"}), (404,)),
    ("GET", "/api/jobs/{job_id}/files/{file_id}/pdf", lambda w: _t2_agent(w, f"/{w['b']['job_id']}/files/{w['b']['file_id']}/pdf"), (404,)),
    ("GET", "/api/jobs/{job_id}/files/{file_id}/pdf", lambda w: _t2_agent(w, f"/{w['a']['job_id']}/files/{w['b']['file_id']}/pdf"), (404,)),     # A's order, B's file
    # --- a customer on A's page, holding B's order number, file or upload ---
    ("GET", "/s/{shop_slug}/jobs/{token}/status", lambda w: _t2_front(w, f"/jobs/{w['b']['token']}/status"), (404,)),
    ("GET", "/s/{shop_slug}/jobs/{token}/upi-qr.svg", lambda w: _t2_front(w, f"/jobs/{w['b']['token']}/upi-qr.svg"), (404,)),
    ("POST", "/s/{shop_slug}/jobs/{token}/notify-me", lambda w: _t2_front(w, f"/jobs/{w['b']['token']}/notify-me", {"phone": _T2_B_PHONE, "subscription": {"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}}}), (404,)),
    ("POST", "/s/{shop_slug}/jobs/{token}/pay-intent", lambda w: _t2_front(w, f"/jobs/{w['b']['token']}/pay-intent", {"phone": _T2_B_PHONE, "method": "cash"}), (404,)),
    ("POST", "/s/{shop_slug}/jobs/{token}/pay-intent", lambda w: _t2_front(w, f"/jobs/{w['a']['token']}/pay-intent", {"phone": _T2_B_PHONE, "method": "cash"}), (403,)),   # same order number in both shops, B's phone
    ("GET", "/s/{shop_slug}/files/{job_file_id}", lambda w: _t2_front(w, f"/files/{w['b']['public_id']}?secret={w['b']['secret']}"), (404,)),
    ("GET", "/s/{shop_slug}/files/{job_file_id}", lambda w: _t2_front(w, f"/files/{w['orphan']['job_file_id']}", headers={"X-Upload-Secret": w["orphan"]["upload_secret"]}), (404,)),
    ("GET", "/s/{shop_slug}/files/{job_file_id}/thumbnail", lambda w: _t2_front(w, f"/files/{w['b']['public_id']}/thumbnail?{_t2_thumb_sig(w['b']['file_id'])}"), (403, 404)),
    ("POST", "/s/{shop_slug}/jobs", lambda w: _t2_front(w, "/jobs", {"customer_name": "Thief", "customer_phone": "9000000000", "files": [{**w["orphan"]}]}), (404,)),
    ("POST", "/s/{shop_slug}/price-preview", lambda w: _t2_front(w, "/price-preview", {"files": [{**w["orphan"]}]}), (404,)),
    ("GET", "/s/{shop_slug}/upload-chunk/{upload_id}/status", lambda w: _t2_front(w, f"/upload-chunk/{w['b']['upload_id']}/status"), (403, 404)),
    ("PUT", "/s/{shop_slug}/upload-chunk/{upload_id}/{chunk_index}", lambda w: _t2_front(w, f"/upload-chunk/{w['b']['upload_id']}/0", None), (403, 404)),
    ("POST", "/s/{shop_slug}/upload-chunk/{upload_id}/complete", lambda w: _t2_front(w, f"/upload-chunk/{w['b']['upload_id']}/complete", {"total_chunks": 1}), (403, 404)),
    # --- links and webhooks that name a shop ---
    ("GET", "/api/agent/download/{shop_id}", lambda w: (f"{BASE}/api/agent/download/{w['B']['id']}?{_t2_download_sig(w['A']['id'])}", {}, None), (403,)),
    ("POST", "/api/upi-webhook/{shop_slug}", lambda w: (f"{BASE}/api/upi-webhook/{w['B']['slug']}", {"X-Webhook-Secret": w["a_webhook_secret"]}, {"raw_text": "Rs 10 credited UTR 111122223333"}), (401,)),
    ("POST", "/api/upi-webhook/{shop_slug}", lambda w: (f"{BASE}/api/upi-webhook/{w['B']['slug']}", {"X-Webhook-Secret": w["A"]["key"]}, {"raw_text": "Rs 10 credited UTR 111122223334"}), (401,)),
]


def _t2_attack(method, builder, w):
    url, headers, body = builder(w)
    if method == "PUT" and "/upload-chunk/" in url:
        return requests.put(url, data=b"x", headers=headers, timeout=15)
    return requests.request(method, url, headers=headers, json=body, timeout=15)


def _t2_snapshot(w) -> dict:
    """Every column of every row that belongs to shop B (any table with a shop_id), plus B's files and half-done uploads on disk."""
    from app.database import Base
    from app.models import Job, JobFile, UploadUsage

    bid = w["B"]["id"]
    db = _Session()
    try:
        snap = {}
        for mapper in sorted(Base.registry.mappers, key=lambda m: m.class_.__name__):
            cls = mapper.class_
            if cls is UploadUsage:
                q = db.query(cls).filter(cls.scope == "shop", cls.key == str(bid))
            elif cls.__name__ == "Shop":
                q = db.query(cls).filter(cls.id == bid)
            elif hasattr(cls, "shop_id"):
                q = db.query(cls).filter(cls.shop_id == bid)
            else:
                continue
            cols = [c.key for c in mapper.column_attrs]
            snap[cls.__name__] = sorted(
                [tuple(repr(getattr(r, c)) for c in cols) for r in q.all()]
            )
        b_job_ids = [j.id for j in db.query(Job).filter(Job.shop_id == bid).all()]
        files = db.query(JobFile).filter((JobFile.job_id.in_(b_job_ids)) | (JobFile.shop_id == bid)).all()
        snap["files_on_disk"] = sorted(
            (f.id, f.stored_path, os.path.exists(os.path.join(os.path.abspath(os.environ["UPLOAD_DIR"]), f.stored_path or "-")))
            for f in files
        )
        chunk_dir = os.path.join(os.path.abspath(os.environ["UPLOAD_DIR"]), "_chunks", w["b"]["upload_id"])
        snap["half_done_upload"] = sorted(os.listdir(chunk_dir)) if os.path.isdir(chunk_dir) else None
        return snap
    finally:
        db.close()


def _t2_diff(before: dict, after: dict) -> list[str]:
    return [f"{k}: {before.get(k)!r} -> {after.get(k)!r}" for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]


def _t2_post_job(shop: dict, name: str, phone: str, pages: int = 1) -> dict:
    f = _up_pdf(pages, slug=shop["slug"])
    r = requests.post(f"{BASE}/s/{shop['slug']}/jobs", json={"customer_name": name, "customer_phone": phone, "files": [f]})
    assert r.status_code == 200, r.text
    job = r.json()
    file_id = requests.get(f"{BASE}/api/jobs/{job['job_id']}", headers={"X-API-Key": shop["key"]}).json()["files"][0]["id"]
    return {"job_id": job["job_id"], "token": job["token"], "file_id": file_id, "public_id": f["job_file_id"], "secret": f["upload_secret"]}


@pytest.fixture(scope="module")
def t2():
    """Two shops that each own one of everything: printers, prices, options, orders with files, a half-done upload, secrets."""
    A, B = _new_shop("t2a"), _new_shop("t2b")
    a_auth, b_auth = _login(A), _login(B)
    laser = {"ok": True, "faults": [], "color": False, "a3": False, "duplex": True}
    assert _hb(A, [{"name": "Alpha Only Laser", **laser}]).status_code == 200
    assert _hb(B, [{"name": "Bravo Only Laser", **laser}, {"name": "Bravo Only Colour", **laser, "color": True}]).status_code == 200
    a_settings = requests.patch(f"{BASE}/api/dashboard/shop/settings", json={"upi_id": "alpha@okaxis"}, headers=a_auth)
    assert a_settings.status_code == 200, a_settings.text

    def post(auth, path, body):
        r = requests.post(f"{BASE}/api/dashboard{path}", json=body, headers=auth)
        assert r.status_code == 200, r.text
        return r.json()

    post(a_auth, "/pricing/binding", {"name": "Alpha Comb", "price": 20})
    b_rule = post(b_auth, "/pricing/rules", {"color_mode": "color", "sides": "double", "paper_size": "A3", "price_per_page": 33.33})
    b_bind = post(b_auth, "/pricing/binding", {"name": "Bravo Spiral", "price": 41})
    b_paper = post(b_auth, "/pricing/paper", {"name": "Bravo Silk", "gsm": 130})
    b_place = post(b_auth, "/delivery/places", {"name": "Bravo Hostel", "fee": 15})
    a_secret = post(a_auth, "/shop/webhook-secret", {})["secret"]
    b_secret = post(b_auth, "/shop/webhook-secret", {})["secret"]

    a_job = _t2_post_job(A, "Alpha Customer", "9876500001")
    b_jobs = [_t2_post_job(B, f"Bravo Customer {i}", _T2_B_PHONE) for i in range(3)]
    b_job = b_jobs[-1]
    assert b_job["token"] != a_job["token"], "B's third order number must not exist in shop A, or the cross-shop checks prove nothing"
    orphan = _up_pdf(1, slug=B["slug"])                    # an uploaded file of B that no order uses yet
    init = requests.post(f"{BASE}/s/{B['slug']}/upload-chunk/init", json={"filename": "bravo.pdf", "total_size": 1000})
    assert init.status_code == 200, init.text

    printers = {p["os_name"]: p["id"] for p in _dash_printers(B, b_auth).values()}
    return {
        "A": A, "B": B, "a_auth": a_auth, "b_auth": b_auth,
        "a_webhook_secret": a_secret, "b_webhook_secret": b_secret,
        "a": a_job,
        "b": {**b_job, "upload_id": init.json()["upload_id"], "printer_id": printers["Bravo Only Laser"],
              "rule_id": b_rule["id"], "binding_id": b_bind["id"], "paper_id": b_paper["id"], "place_id": b_place["id"]},
        "b_all_tokens": [j["token"] for j in b_jobs],
        "orphan": orphan,
    }


def test_t2_every_route_is_part_of_the_isolation_net():
    """Add a route and forget this file, and THIS test fails. That is how a missing shop filter gets noticed before a shop owner does."""
    spec = _t2_spec_routes()
    attacked = {(m, p) for m, p, _b, _s in _T2_ATTACKS}
    known = attacked | _T2_LISTS | _T2_OWN_ACTIONS | _T2_PUBLIC
    unclassified = sorted(r for r in spec if r not in known and not r[1].startswith((_T2_ADMIN_PREFIX, _T2_RIDER_PREFIX)))
    assert not unclassified, (
        "New route(s) with no tenant-isolation test: " + ", ".join(f"{m} {p}" for m, p in unclassified)
        + ". If it takes an id or another shop's address, add an attack to _T2_ATTACKS (A's credentials, B's id, must be refused); "
          "if it only shows or changes the logged-in shop's own things, add it to _T2_LISTS or _T2_OWN_ACTIONS; "
          "if it is public on purpose, add it to _T2_PUBLIC with a reason."
    )
    stale = sorted(r for r in known if r not in spec)
    assert not stale, f"These routes are listed in the isolation net but no longer exist: {stale}"
    overlap = (attacked & _T2_LISTS) | (attacked & _T2_OWN_ACTIONS) | (attacked & _T2_PUBLIC) | (_T2_LISTS & _T2_OWN_ACTIONS) | (_T2_LISTS & _T2_PUBLIC) | (_T2_OWN_ACTIONS & _T2_PUBLIC)
    assert not overlap, f"Each route belongs in one group only: {sorted(overlap)}"
    assert len(attacked) >= 30, "the attack table lost routes"


def test_t2_attacks_with_b_ids_are_refused_and_b_is_untouched(t2):
    before = _t2_snapshot(t2)
    assert any(before[k] for k in ("Job", "JobFile", "ShopPrinter", "PricingRule", "BindingOption", "PaperOption", "User")), "the snapshot is empty, so it would prove nothing"
    problems = []
    for method, template, builder, refused in _T2_ATTACKS:
        r = _t2_attack(method, builder, t2)
        if r.status_code not in refused:
            problems.append(f"{method} {template}: expected {refused}, got {r.status_code}: {r.text[:160]}")
    assert not problems, "Shop A got through to shop B:\n" + "\n".join(problems)
    changed = _t2_diff(before, _t2_snapshot(t2))
    assert not changed, "Refused, but shop B's data changed anyway:\n" + "\n".join(changed)
    # B's own owner can still do all of it (so a blanket 404 is not what made the checks above pass)
    jid, rid = t2["b"]["job_id"], t2["b"]["rule_id"]
    assert requests.get(f"{BASE}/api/dashboard/queue/{jid}", headers=t2["b_auth"]).status_code == 200
    assert requests.put(f"{BASE}/api/dashboard/pricing/rules/{rid}", json={"price_per_page": 33.33}, headers=t2["b_auth"]).status_code == 200
    assert requests.get(f"{BASE}/api/jobs/{jid}", headers={"X-API-Key": t2["B"]["key"]}).status_code == 200
    assert requests.get(f"{BASE}/s/{t2['B']['slug']}/jobs/{t2['b']['token']}/status").status_code == 200
    assert requests.get(f"{BASE}/s/{t2['B']['slug']}/files/{t2['b']['public_id']}", params={"secret": t2["b"]["secret"]}).status_code == 200


def _t2_list_calls(w):
    """Everything shop A can ask for that is NOT about one particular id: (method, path in the spec, url, headers, json)."""
    a, key, front = w["a_auth"], {"X-API-Key": w["A"]["key"]}, f"{BASE}/s/{w['A']['slug']}"
    calls = [("GET", f"/api/dashboard{p}", f"{BASE}/api/dashboard{p}", a, None) for p in (
        "/queue", "/printers", "/pricing/rules", "/pricing/binding", "/pricing/paper", "/shop/settings", "/reports/today",
        "/reports/daily", "/commission", "/billing", "/billing/qr.svg", "/agent/status", "/shop/qr-data", "/delivery")]
    calls += [
        ("GET", "/api/jobs", f"{BASE}/api/jobs", key, None),
        ("POST", "/api/jobs/heartbeat", f"{BASE}/api/jobs/heartbeat", key,
         {"version": "test", "printer_names": [], "printers": [{"name": "Alpha Only Laser", "ok": True, "faults": []}]}),
        ("POST", "/s/{shop_slug}/my-orders", f"{front}/my-orders", {}, {"orders": [{"token": t, "phone": _T2_B_PHONE} for t in w["b_all_tokens"]]}),
        ("GET", "/s/{shop_slug}/config", f"{front}/config", {}, None),
    ]
    return calls


def test_t2_nothing_of_shop_b_appears_in_anything_shop_a_can_list(t2):
    calls = _t2_list_calls(t2)
    assert {(m, p) for m, p, *_ in calls} == _T2_LISTS, "the list calls and _T2_LISTS must name the same routes"
    before = _t2_snapshot(t2)
    B = t2["B"]
    markers = ["bravo", B["slug"], B["email"], _T2_B_PHONE, B["key"], t2["b"]["public_id"], t2["b"]["secret"], t2["b_webhook_secret"]]
    seen, problems = "", []
    for method, path, url, headers, body in calls:
        r = requests.request(method, url, headers=headers, json=body, timeout=15)
        if r.status_code >= 500:
            problems.append(f"{method} {path}: server error {r.status_code}")
        text = r.text.lower()
        seen += "\n" + text
        problems += [f"{method} {path} shows shop B's {m!r}" for m in markers if m.lower() in text]
    assert not problems, "\n".join(problems)
    # not vacuous: A does see its own things, and the order numbers B's customers hold do not open anything in A's shop
    assert "alpha customer" in seen and "alpha only laser" in seen
    mine = requests.post(f"{BASE}/s/{t2['A']['slug']}/my-orders", json={"orders": [{"token": t, "phone": _T2_B_PHONE} for t in t2["b_all_tokens"]]})
    assert mine.status_code == 200 and mine.json() == {"orders": []}, mine.text
    changed = _t2_diff(before, _t2_snapshot(t2))
    assert not changed, "Shop A only listed things, yet shop B changed:\n" + "\n".join(changed)


def test_t2_a_shops_own_credentials_open_no_admin_route(t2):
    """The platform-admin routes take a shop id, so a shop owner or a shop PC that could use one could rewrite ANY shop."""
    import re
    spec = _t2_spec_routes()
    probe = ("GET", "/api/admin/session")       # the admin page's quiet "am I signed in?" check: always 200, and must say no to a shop
    admin = sorted(r for r in spec if r[1].startswith(_T2_ADMIN_PREFIX) and r not in {("POST", "/api/admin/login"), ("POST", "/api/admin/logout"), probe})
    assert probe in spec and len(admin) >= 12, admin
    before = _t2_snapshot(t2)
    owner_token = t2["a_auth"]["Authorization"].split(" ", 1)[1]
    who = {
        "nobody": {},
        "the owner of shop A": t2["a_auth"],
        "the shop PC of shop A": {"X-API-Key": t2["A"]["key"]},
        # the admin page keeps its login in a cookie: an owner's token put there must not be taken for an admin's
        "the owner of shop A, as the admin cookie": {"Cookie": f"varna_admin_session={owner_token}", "X-Requested-With": "Varna"},
    }
    problems = []
    for method, path in admin:
        url = BASE + re.sub(r"\{[^}]+\}", str(t2["B"]["id"]), path)
        for name, headers in who.items():
            r = requests.request(method, url, headers=headers, json=None if method == "GET" else {}, timeout=15)
            if r.status_code not in (401, 403):
                problems.append(f"{method} {path} as {name}: {r.status_code} {r.text[:120]}")
    for name, headers in who.items():
        r = requests.get(f"{BASE}/api/admin/session", headers=headers, timeout=15)
        if r.status_code != 200 or r.json() != {"logged_in": False}:
            problems.append(f"GET /api/admin/session as {name}: {r.status_code} {r.text[:120]}")
    assert not problems, "Admin routes opened for a shop:\n" + "\n".join(problems)
    changed = _t2_diff(before, _t2_snapshot(t2))
    assert not changed, "Shop B changed:\n" + "\n".join(changed)


def test_t2_a_shops_own_credentials_open_no_rider_route(t2):
    """A rider's wallet and UPI ID are his own. No shop owner, shop PC or admin cookie may open a rider route; the only
    public ones are signing up and signing in (they need no token)."""
    import re
    spec = _t2_spec_routes()
    assert _T2_RIDER_PUBLIC <= spec, "a public rider route was renamed or removed: update _T2_RIDER_PUBLIC"
    riders = sorted(r for r in spec if r[1].startswith(_T2_RIDER_PREFIX) and r not in _T2_RIDER_PUBLIC)
    assert len(riders) >= 5, riders
    before = _t2_snapshot(t2)
    owner_token = t2["a_auth"]["Authorization"].split(" ", 1)[1]
    who = {
        "nobody": {},
        "the owner of shop A": t2["a_auth"],
        "the shop PC of shop A": {"X-API-Key": t2["A"]["key"]},
        "the owner of shop A, as the admin cookie": {"Cookie": f"varna_admin_session={owner_token}", "X-Requested-With": "Varna"},
    }
    problems = []
    for method, path in riders:
        url = BASE + re.sub(r"\{[^}]+\}", "1", path)
        for name, headers in who.items():
            r = requests.request(method, url, headers=headers, json=None if method == "GET" else {}, timeout=15)
            if r.status_code not in (401, 403):
                problems.append(f"{method} {path} as {name}: {r.status_code} {r.text[:120]}")
    assert not problems, "Rider routes opened for someone who is not a rider:\n" + "\n".join(problems)
    changed = _t2_diff(before, _t2_snapshot(t2))
    assert not changed, "Shop B changed:\n" + "\n".join(changed)


def test_t2_a_visitor_who_is_not_logged_in_cannot_even_tell_which_orders_exist(t2):
    """Login is checked BEFORE anything is looked up: with B's real ids but no credentials the answer is always 'log in', never 404 or data."""
    import re
    b = t2["b"]
    ids = {"job_id": b["job_id"], "file_id": b["file_id"], "printer_id": b["printer_id"], "rule_id": b["rule_id"],
           "opt_id": b["binding_id"], "place_id": b["place_id"], "shop_id": t2["B"]["id"]}
    spec = _t2_spec_routes()
    needs_login = sorted(
        r for r in spec
        if (r[1].startswith("/api/dashboard/") and r[1] != "/api/dashboard/auth/login") or r[1] == "/api/account/change-password"
        or (r[1].startswith("/api/jobs") and r[1] != "/api/jobs/pair")
    )
    assert len(needs_login) >= 40, len(needs_login)
    problems = []
    for method, path in needs_login:
        url = BASE + re.sub(r"\{([^}]+)\}", lambda m: str(ids[m.group(1)]), path)
        r = requests.request(method, url, json=None if method == "GET" else {}, timeout=15)
        # the shop PC routes ask for the key header first, so a request with no key at all is a 422 there
        if r.status_code not in (401, 403, 422) or (r.status_code == 422 and not path.startswith("/api/jobs")):
            problems.append(f"{method} {path}: {r.status_code} {r.text[:100]}")
    assert not problems, "\n".join(problems)


def test_t2_what_one_shop_does_with_its_own_settings_never_changes_another_shop(t2, app_zip):
    """Every 'my own shop' action (settings, prices, keys, secrets, password) run by shop C leaves shop B and shop A exactly as they were."""
    C = _new_shop("t2c")
    c_auth = _login(C)
    before = _t2_snapshot(t2)
    D = f"{BASE}/api/dashboard"
    actions = [
        ("PATCH", "/api/dashboard/shop/settings", f"{D}/shop/settings", {"upi_id": "charlie@okaxis"}),
        ("POST", "/api/dashboard/pricing/rules", f"{D}/pricing/rules", {"color_mode": "color", "sides": "single", "paper_size": "A3", "price_per_page": 9}),
        ("POST", "/api/dashboard/pricing/binding", f"{D}/pricing/binding", {"name": "Charlie Comb", "price": 12}),
        ("POST", "/api/dashboard/pricing/paper", f"{D}/pricing/paper", {"name": "Charlie Card", "gsm": 200}),
        ("POST", "/api/dashboard/delivery/places", f"{D}/delivery/places", {"name": "Charlie Gate", "fee": 5}),
        ("PATCH", "/api/dashboard/delivery", f"{D}/delivery", {"on": False}),
        ("POST", "/api/dashboard/terms/accept", f"{D}/terms/accept", {}),
        ("POST", "/api/dashboard/shop/pairing-code", f"{D}/shop/pairing-code", {}),
        ("POST", "/api/dashboard/shop/agent-download", f"{D}/shop/agent-download", {}),
        ("POST", "/api/dashboard/shop/webhook-secret", f"{D}/shop/webhook-secret", {}),
        ("POST", "/api/dashboard/shop/agent-key/reset", f"{D}/shop/agent-key/reset", {}),
        ("POST", "/api/account/change-password", f"{BASE}/api/account/change-password", {"current_password": C["password"], "new_password": "Charlie-new-pass-77"}),
    ]
    assert {(m, p) for m, p, *_ in actions} == _T2_OWN_ACTIONS, "the actions run here and _T2_OWN_ACTIONS must name the same routes"
    for method, path, url, body in actions:
        r = requests.request(method, url, json=body, headers=c_auth, timeout=15)
        assert r.status_code == 200, (method, path, r.status_code, r.text)
    changed = _t2_diff(before, _t2_snapshot(t2))
    assert not changed, "Shop C changed shop B:\n" + "\n".join(changed)
    # and shop B and shop A still work with the keys and secrets they already had
    assert _hb(t2["B"]).status_code == 200 and _hb(t2["A"]).status_code == 200
    ok = requests.post(f"{BASE}/api/upi-webhook/{t2['B']['slug']}", headers={"X-Webhook-Secret": t2["b_webhook_secret"]}, json={"raw_text": "Rs 5 credited UTR 777788889999"})
    assert ok.status_code == 200, ok.text
    assert requests.get(f"{BASE}/api/dashboard/queue", headers=t2["b_auth"]).status_code == 200
    assert requests.get(f"{BASE}/api/dashboard/queue", headers=t2["a_auth"]).status_code == 200


def test_t2_a_chunk_sent_to_another_shops_upload_is_refused_and_not_charged_to_that_shop(t2):
    """Found by the isolation net: the daily upload quota used to be charged to the upload's OWNER before the shop in the address was checked."""
    from app.models import UploadUsage

    def used(shop_id: int) -> int:
        db = _Session()
        try:
            row = db.query(UploadUsage).filter(UploadUsage.scope == "shop", UploadUsage.key == str(shop_id)).first()
            return int(row.bytes_used) if row else 0
        finally:
            db.close()

    B, A, upload_id = t2["B"], t2["A"], t2["b"]["upload_id"]
    start = used(B["id"])
    stranger = requests.put(f"{BASE}/s/{A['slug']}/upload-chunk/{upload_id}/0", data=b"x" * 5000, timeout=15)
    nobody = requests.put(f"{BASE}/s/no-such-shop-t2/upload-chunk/{upload_id}/0", data=b"x" * 5000, timeout=15)
    assert stranger.status_code == 403, stranger.text
    assert nobody.status_code == 404, nobody.text
    assert used(B["id"]) == start, "shop B was charged for bytes it never sent"
    # B's own phone still uploads to B's own session, and that is charged to B as before
    mine = requests.put(f"{BASE}/s/{B['slug']}/upload-chunk/{upload_id}/0", data=b"y" * 700, timeout=15)
    assert mine.status_code == 200, mine.text
    assert used(B["id"]) == start + 700



# ---------------------------------------------------------------------------
# Delivery, stage 1a: the owner's delivery switch, delivery places with fees, and the admin's approval per shop
# ---------------------------------------------------------------------------

def _new_staff(shop: dict) -> dict:
    """A counter-staff login (not the owner) for the same shop."""
    import secrets
    from app.models import User
    from app.auth import hash_password
    email = f"staff-{secrets.token_hex(3)}@varna.local"
    db = _Session()
    try:
        db.add(User(email=email, hashed_password=hash_password("pw12345678"), role="staff", shop_id=shop["id"], is_active=True))
        db.commit()
    finally:
        db.close()
    return {"email": email, "password": "pw12345678"}


def _dlv(auth, method="GET", path="", **kw):
    return requests.request(method, f"{BASE}/api/dashboard/delivery{path}", headers=auth, timeout=15, **kw)


def _approve_delivery(shop: dict, allowed=True):
    """The platform admin approves (or takes away) delivery for one shop."""
    admin = _new_admin("dlv")
    s = _admin_session(admin)
    r = s.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"delivery_allowed": allowed}, timeout=15)
    assert r.status_code == 200, r.text
    return s, r.json()


def test_delivery_starts_off_and_only_the_admin_can_approve_it_for_a_shop():
    shop = _new_shop("dlv-approve")
    auth = _login(shop)
    r = _dlv(auth)
    assert r.status_code == 200 and r.json() == {"allowed": False, "on": False, "places": []}, r.text
    # the owner cannot approve himself, whatever he sends
    for body in ({"delivery_allowed": True}, {"allowed": True}):
        _dlv(auth, "PATCH", json=body)
        requests.patch(f"{BASE}/api/dashboard/shop/settings", headers=auth, json=body, timeout=15)
    assert _dlv(auth).json()["allowed"] is False
    # switching on before the approval is refused in plain words
    r = _dlv(auth, "PATCH", json={"on": True})
    assert r.status_code == 403 and "Varna" in r.json()["detail"] and "not" in r.json()["detail"].lower(), r.text
    assert _dlv(auth).json()["on"] is False
    # the admin approves
    _approve_delivery(shop)
    assert _dlv(auth).json()["allowed"] is True and _dlv(auth).json()["on"] is False, "approval alone does not start delivery"


def test_the_delivery_switch_needs_at_least_one_active_place_and_turning_it_off_always_works():
    shop = _new_shop("dlv-switch")
    auth = _login(shop)
    _approve_delivery(shop)
    r = _dlv(auth, "PATCH", json={"on": True})
    assert r.status_code == 422 and "place" in r.json()["detail"].lower(), r.text
    place = _dlv(auth, "POST", "/places", json={"name": "Boys Hostel", "fee": 20}).json()
    assert _dlv(auth, "PATCH", json={"on": True}).json()["on"] is True
    assert _dlv(auth).json()["places"] == [{"id": place["id"], "name": "Boys Hostel", "fee": 20.0, "is_active": True}]
    assert _dlv(auth, "PATCH", json={"on": False}).json()["on"] is False
    assert _dlv(auth, "PATCH", json={"on": False}).status_code == 200, "off twice is fine"
    for bad in ("yes", 1, None, [True], {"x": 1}):
        r = _dlv(auth, "PATCH", json={"on": bad})
        assert r.status_code == 422, (bad, r.text)
    assert _dlv(auth, "PATCH", json={}).status_code == 422


def test_places_are_owner_only_and_private_to_their_shop():
    a, b = _new_shop("dlv-iso-a"), _new_shop("dlv-iso-b")
    auth_a, auth_b = _login(a), _login(b)
    staff_a = {"Authorization": f"Bearer {requests.post(f'{BASE}/api/dashboard/auth/login', json=_new_staff(a), timeout=15).json()['access_token']}"}
    mine = _dlv(auth_a, "POST", "/places", json={"name": "Main Gate", "fee": 10}).json()
    # shop B sees nothing of A, and cannot change or delete it
    assert _dlv(auth_b).json()["places"] == []
    assert _dlv(auth_b, "PUT", f"/places/{mine['id']}", json={"fee": 0}).status_code == 404
    assert _dlv(auth_b, "DELETE", f"/places/{mine['id']}").status_code == 404
    assert _dlv(auth_a).json()["places"][0]["fee"] == 10.0, "A's place is untouched"
    # counter staff may look, never change
    assert _dlv(staff_a).status_code == 200 and len(_dlv(staff_a).json()["places"]) == 1
    assert _dlv(staff_a, "POST", "/places", json={"name": "x", "fee": 1}).status_code == 403
    assert _dlv(staff_a, "PUT", f"/places/{mine['id']}", json={"fee": 0}).status_code == 403
    assert _dlv(staff_a, "DELETE", f"/places/{mine['id']}").status_code == 403
    assert _dlv(staff_a, "PATCH", json={"on": False}).status_code == 403
    # nobody signed out
    for method, path, body in (("GET", "", None), ("PATCH", "", {"on": False}), ("POST", "/places", {"name": "x", "fee": 1}),
                               ("PUT", f"/places/{mine['id']}", {"fee": 1}), ("DELETE", f"/places/{mine['id']}", None)):
        r = requests.request(method, f"{BASE}/api/dashboard/delivery{path}", json=body, timeout=15)
        assert r.status_code == 401, (method, path, r.status_code)


def test_delivery_place_names_and_fees_are_checked_before_anything_is_saved():
    shop = _new_shop("dlv-valid")
    auth = _login(shop)
    post = lambda **b: _dlv(auth, "POST", "/places", json=b)  # noqa: E731
    for bad in ({"name": "", "fee": 10}, {"name": "   ", "fee": 10}, {"name": "x" * 61, "fee": 10}, {"name": 5, "fee": 10}, {"name": None, "fee": 10}, {"fee": 10},
                {"name": "Gate", "fee": -1}, {"name": "Gate", "fee": 501}, {"name": "Gate", "fee": "abc"}, {"name": "Gate", "fee": True},
                {"name": "Gate", "fee": "Infinity"}, {"name": "Gate", "fee": "nan"}, {"name": "Gate"}, {"name": "Gate", "fee": None}):
        assert post(**bad).status_code == 422, bad
    assert _dlv(auth).json()["places"] == [], "a refused place leaves nothing behind"
    ok = post(name="  Girls\x00 Hostel  ", fee="12.345")
    assert ok.status_code == 200 and ok.json()["name"] == "Girls Hostel" and ok.json()["fee"] == 12.35, ok.text
    assert post(name="girls hostel", fee=5).status_code == 409, "the same place twice, even in other letters"
    assert post(name="Free Gate", fee=0).json()["fee"] == 0.0, "free delivery to a place is allowed"
    other = _new_shop("dlv-valid-2")
    assert _dlv(_login(other), "POST", "/places", json={"name": "Girls Hostel", "fee": 5}).status_code == 200, "another shop may use the same name"
    place = ok.json()
    r = _dlv(auth, "PUT", f"/places/{place['id']}", json={"name": "Free Gate", "fee": 9})
    assert r.status_code == 409, "renaming onto an existing place"
    r = _dlv(auth, "PUT", f"/places/{place['id']}", json={"fee": 600})
    assert r.status_code == 422 and _dlv(auth).json()["places"][0]["fee"] == 12.35
    r = _dlv(auth, "PUT", f"/places/{place['id']}", json={"fee": 15, "is_active": False})
    assert r.status_code == 200 and r.json()["fee"] == 15.0 and r.json()["is_active"] is False
    assert _dlv(auth, "PUT", "/places/999999", json={"fee": 1}).status_code == 404
    assert _dlv(auth, "DELETE", "/places/999999").status_code == 404


def test_a_shop_cannot_have_more_than_30_delivery_places():
    shop = _new_shop("dlv-cap")
    auth = _login(shop)
    for i in range(30):
        assert _dlv(auth, "POST", "/places", json={"name": f"Hostel {i}", "fee": 10}).status_code == 200
    r = _dlv(auth, "POST", "/places", json={"name": "One too many", "fee": 10})
    assert r.status_code == 422 and "30" in r.json()["detail"], r.text


def test_delivery_switches_itself_off_when_the_last_active_place_goes():
    """A shop must never be left offering delivery to nowhere."""
    shop = _new_shop("dlv-last")
    auth = _login(shop)
    _approve_delivery(shop)
    p1 = _dlv(auth, "POST", "/places", json={"name": "Gate", "fee": 10}).json()
    p2 = _dlv(auth, "POST", "/places", json={"name": "Hostel", "fee": 20}).json()
    assert _dlv(auth, "PATCH", json={"on": True}).json()["on"] is True
    assert _dlv(auth, "PUT", f"/places/{p1['id']}", json={"is_active": False}).status_code == 200
    assert _dlv(auth).json()["on"] is True, "one active place is left"
    r = _dlv(auth, "DELETE", f"/places/{p2['id']}")
    assert r.status_code == 200 and r.json()["delivery_on"] is False, r.text
    assert _dlv(auth).json()["on"] is False
    # and the same when the last place is only hidden
    assert _dlv(auth, "PUT", f"/places/{p1['id']}", json={"is_active": True}).status_code == 200
    assert _dlv(auth, "PATCH", json={"on": True}).json()["on"] is True
    r = _dlv(auth, "PUT", f"/places/{p1['id']}", json={"is_active": False})
    assert r.status_code == 200 and r.json()["delivery_on"] is False, r.text


def test_when_the_admin_takes_delivery_away_it_is_switched_off_at_once():
    shop = _new_shop("dlv-revoke")
    auth = _login(shop)
    s, _ = _approve_delivery(shop)
    _dlv(auth, "POST", "/places", json={"name": "Gate", "fee": 10})
    assert _dlv(auth, "PATCH", json={"on": True}).json()["on"] is True
    r = s.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"delivery_allowed": False}, timeout=15)
    assert r.status_code == 200 and r.json()["delivery_allowed"] is False and r.json()["delivery_on"] is False, r.text
    got = _dlv(auth).json()
    assert got["allowed"] is False and got["on"] is False and len(got["places"]) == 1, "the places are kept for when it is approved again"
    assert s.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"delivery_allowed": "yes"}, timeout=15).status_code == 422
    assert s.patch(f"{BASE}/api/admin/shops/{shop['id']}", json={"delivery_allowed": None}, timeout=15).status_code == 422


def test_the_admin_shop_list_shows_who_may_deliver_and_who_does():
    shop, other = _new_shop("dlv-list"), _new_shop("dlv-list-2")
    auth = _login(shop)
    s, _ = _approve_delivery(shop)
    _dlv(auth, "POST", "/places", json={"name": "Gate", "fee": 10})
    _dlv(auth, "PATCH", json={"on": True})
    rows = {r["id"]: r for r in s.get(f"{BASE}/api/admin/shops", timeout=15).json()}
    assert rows[shop["id"]]["delivery_allowed"] is True and rows[shop["id"]]["delivery_on"] is True
    assert rows[other["id"]]["delivery_allowed"] is False and rows[other["id"]]["delivery_on"] is False
    # a shop owner has no way to reach the admin routes
    assert requests.patch(f"{BASE}/api/admin/shops/{other['id']}", headers=_login(other), json={"delivery_allowed": True}, timeout=15).status_code in (401, 403)
    assert _dlv(_login(other)).json()["allowed"] is False


def test_the_dashboard_and_admin_pages_have_the_delivery_controls_in_plain_words():
    import pathlib
    front = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
    dash = (front / "dashboard.html").read_text(encoding="utf-8")
    for needle in ('id="deliveryCard"', 'id="deliveryToggle"', 'id="placeName"', 'id="placeFee"', 'id="placeList"', "/api/dashboard/delivery"):
        assert needle in dash, f"dashboard.html needs {needle}"
    assert "Ask Varna to switch delivery on" in dash, "what an owner sees until the admin has approved delivery"
    assert "Add at least one place" in dash
    admin_js = (front / "admin.js").read_text(encoding="utf-8")
    assert "delivery_allowed" in admin_js and "delivery_on" in admin_js
    assert "Delivery" in (front / "admin.html").read_text(encoding="utf-8") + admin_js


# ===========================================================================
# Delivery stage 1b: the customer orders for delivery, pays by UPI FIRST, and only then does the order print
# ===========================================================================

def _delivery_shop(tag: str, places=(("Boys Hostel", 15), ("Main Gate", 0))):
    """A shop that is fully ready for delivery: approved by the admin, UPI set, PC online, places listed, switch on."""
    shop = _new_shop(tag)
    auth = _login(shop)
    assert _hb(shop, [{"name": "Laser", "ok": True, "faults": [], "color": False, "a3": False, "duplex": True}]).status_code == 200
    r = requests.patch(f"{BASE}/api/dashboard/shop/settings", json={"upi_id": "campus@okaxis"}, headers=auth, timeout=15)
    assert r.status_code == 200, r.text
    _approve_delivery(shop)
    ids = {}
    for name, fee in places:
        r = _dlv(auth, "POST", "/places", json={"name": name, "fee": fee})
        assert r.status_code == 200, r.text
        ids[name] = r.json()["id"]
    r = _dlv(auth, "PATCH", json={"on": True})
    assert r.status_code == 200, r.text
    return {"shop": shop, "auth": auth, "places": ids}


def _dlv_order(shop: dict, delivery, *, name="Dee Livery", phone="9876512345", pages=1, payment_method="counter", ready=None):
    """Place an order: a delivery one, or a pick-up one when `delivery` is None. `ready` reuses an already uploaded file."""
    f = ready or _up_pdf(pages, slug=shop["slug"])
    body = {"customer_name": name, "customer_phone": phone, "payment_method": payment_method, "files": [f]}
    if delivery is not None:
        body["delivery"] = delivery
    return requests.post(f"{BASE}/s/{shop['slug']}/jobs", json=body, timeout=15)


def _db_job(job_id: int):
    from app.models import Job
    db = _Session()
    try:
        j = db.query(Job).filter(Job.id == job_id).first()
        return {c.name: getattr(j, c.name) for c in Job.__table__.columns} if j else None
    finally:
        db.close()


def _agent_queued_ids(shop: dict) -> list[int]:
    r = requests.get(f"{BASE}/api/jobs", params={"status": "queued"}, headers={"X-API-Key": shop["key"]}, timeout=15)
    assert r.status_code == 200, r.text
    return [j["id"] for j in r.json()]


def test_delivery_shows_on_the_customer_page_only_when_everything_is_ready():
    from datetime import datetime, timedelta
    from app.models import AgentHeartbeat, Shop
    d = _delivery_shop("dcfg")
    shop, auth = d["shop"], d["auth"]
    cfg = lambda: requests.get(f"{BASE}/s/{shop['slug']}/config", timeout=15).json()["delivery"]

    ready = cfg()
    assert ready["available"] is True, ready
    assert set(ready) == {"available", "places"}, "nothing else about the shop's delivery is public"
    assert [(p["name"], p["fee"]) for p in ready["places"]] == [("Boys Hostel", 15.0), ("Main Gate", 0.0)]
    assert all(set(p) == {"id", "name", "fee"} for p in ready["places"])

    def db_set(**changes):
        db = _Session()
        try:
            db.query(Shop).filter(Shop.id == shop["id"]).update(changes)
            db.commit()
        finally:
            db.close()

    def offline():
        db = _Session()
        try:
            db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop["id"]).update({"last_seen": datetime.utcnow() - timedelta(minutes=5)})
            db.commit()
        finally:
            db.close()

    unavailable = {"available": False, "places": []}
    offline();                                   assert cfg() == unavailable, "the shop PC is off: nobody should pay for a print that cannot start"
    assert _hb(shop).status_code == 200;         assert cfg()["available"] is True
    db_set(open=False);                          assert cfg() == unavailable, "closed shop"
    db_set(open=True);                           assert cfg()["available"] is True
    db_set(upi_id=None);                         assert cfg() == unavailable, "no UPI id, nowhere to pay first"
    db_set(upi_id="campus@okaxis");              assert cfg()["available"] is True
    assert _dlv(auth, "PATCH", json={"on": False}).status_code == 200
    assert cfg() == unavailable, "the owner switched delivery off"
    assert _dlv(auth, "PATCH", json={"on": True}).status_code == 200
    # a place the owner turned off is not offered, the others still are
    gate = d["places"]["Main Gate"]
    assert _dlv(auth, "PUT", f"/places/{gate}", json={"is_active": False}).status_code == 200
    assert [p["name"] for p in cfg()["places"]] == ["Boys Hostel"]
    _approve_delivery(shop, False)
    assert cfg() == unavailable, "the admin took delivery away"


def test_a_delivery_order_waits_for_payment_and_cannot_reach_the_printer_until_it_is_paid():
    d = _delivery_shop("dpay")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    r = _dlv_order(shop, {"place_id": boys, "room": "Block C, room 214"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "awaiting_payment" and out["is_delivery"] is True and out["payment_status"] == "unpaid"
    assert out["total_price"] == 1.5 and out["delivery_fee"] == 15.0 and out["amount_due"] == 16.5, out
    job_id = out["job_id"]
    row = _db_job(job_id)
    assert (row["is_delivery"], row["delivery_place"], row["delivery_room"], row["delivery_fee"]) == (True, "Boys Hostel", "Block C, room 214", 15.0)
    assert row["payment_method"] == "upi", "delivery is always paid by UPI first, whatever the page sent"
    assert row["commission_amount"] == round(1.5 * 5.0 / 100, 2), "commission is on the print amount only, never on the delivery fee"

    # nothing can print it yet: not the shop PC's list, not the heartbeat count
    assert job_id not in _agent_queued_ids(shop)
    assert _hb(shop).json()["pending_jobs"] == 0
    # the owner sees it, waiting, with where it goes
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=auth, timeout=15).json()["jobs"]
    mine = next(j for j in q if j["id"] == job_id)
    assert (mine["status"], mine["is_delivery"], mine["delivery_place"], mine["delivery_room"], mine["delivery_fee"], mine["amount_due"]) == \
        ("awaiting_payment", True, "Boys Hostel", "Block C, room 214", 15.0, 16.5)

    # the owner sees the money arrive and taps "Payment received": now, and only now, it is queued for printing
    pay = requests.patch(f"{BASE}/api/dashboard/jobs/{job_id}/payment", headers=auth, json={"payment_status": "paid", "payment_method": "upi"}, timeout=15)
    assert pay.status_code == 200, pay.text
    assert pay.json()["status"] == "queued" and pay.json()["payment_status"] == "paid"
    assert job_id in _agent_queued_ids(shop)
    assert _hb(shop).json()["pending_jobs"] == 1
    again = requests.patch(f"{BASE}/api/dashboard/jobs/{job_id}/payment", headers=auth, json={"payment_status": "paid", "payment_method": "upi"}, timeout=15)
    assert again.status_code == 200 and again.json()["status"] == "queued"
    assert _agent_queued_ids(shop).count(job_id) == 1


def test_what_the_customer_claims_never_sends_a_delivery_order_to_the_printer():
    d = _delivery_shop("dclaim")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    out = _dlv_order(shop, {"place_id": boys, "room": "Hostel B 12"}, phone="9876500111").json()
    url = f"{BASE}/s/{shop['slug']}/jobs/{out['token']}/pay-intent"
    cash = requests.post(url, json={"method": "cash", "phone": "9876500111"}, timeout=15)
    assert cash.status_code == 409 and "UPI" in cash.json()["detail"], "no cash on delivery"
    wrong = requests.post(url, json={"method": "upi", "phone": "9000000000"}, timeout=15)
    assert wrong.status_code == 403
    claim = requests.post(url, json={"method": "upi", "phone": "9876500111", "utr": "123456789012"}, timeout=15)
    assert claim.status_code == 200 and claim.json()["payment_status"] == "verifying"
    row = _db_job(out["job_id"])
    assert row["status"] == "awaiting_payment", "'I paid' is a claim: the owner or the bank SMS must confirm it"
    assert out["job_id"] not in _agent_queued_ids(shop)
    # the owner confirms it
    ok = requests.patch(f"{BASE}/api/dashboard/jobs/{out['job_id']}/payment", headers=auth, json={"payment_status": "paid"}, timeout=15)
    assert ok.status_code == 200 and ok.json()["status"] == "queued"


def test_the_bank_sms_pays_a_delivery_order_by_the_full_amount_and_releases_it():
    d = _delivery_shop("dsms")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    secret = requests.post(f"{BASE}/api/dashboard/shop/webhook-secret", headers=auth, json={}, timeout=15).json()["secret"]
    out = _dlv_order(shop, {"place_id": boys, "room": "Block D 4"}).json()
    hook = lambda amount: requests.post(
        f"{BASE}/api/upi-webhook/{shop['slug']}", headers={"X-Webhook-Secret": secret}, timeout=15,
        json={"amount": amount, "note": out["token"], "raw_text": f"Rs.{amount:.2f} credited via UPI Ref 4455667788{int(amount)}"})
    short = hook(1.5)                                   # only the print part: the delivery fee is missing
    assert short.status_code == 200 and short.json()["matched"] is False, short.text
    assert _db_job(out["job_id"])["status"] == "awaiting_payment"
    full = hook(16.5)
    assert full.status_code == 200 and full.json()["matched"] is True, full.text
    row = _db_job(out["job_id"])
    assert (row["payment_status"], row["status"], row["payment_method"]) == ("paid", "queued", "upi")
    assert out["job_id"] in _agent_queued_ids(shop)


def test_a_paid_delivery_order_whose_files_are_already_deleted_is_not_sent_to_the_printer():
    from app.models import JobFile
    d = _delivery_shop("dgone")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    secret = requests.post(f"{BASE}/api/dashboard/shop/webhook-secret", headers=auth, json={}, timeout=15).json()["secret"]

    def forget_files(job_id):
        db = _Session()
        try:
            db.query(JobFile).filter(JobFile.job_id == job_id).update({"stored_path": "", "pdf_path": None})
            db.commit()
        finally:
            db.close()

    # the owner taps Payment received: refused in plain words, nothing half-saved
    a = _dlv_order(shop, {"place_id": boys, "room": "Block A 1"}).json()
    forget_files(a["job_id"])
    r = requests.patch(f"{BASE}/api/dashboard/jobs/{a['job_id']}/payment", headers=auth, json={"payment_status": "paid"}, timeout=15)
    assert r.status_code == 409 and "deleted" in r.json()["detail"].lower(), r.text
    row = _db_job(a["job_id"])
    assert (row["status"], row["payment_status"]) == ("awaiting_payment", "unpaid")
    # the bank SMS cannot be refused: the money is recorded as paid, but the order is NOT released to the printer
    b = _dlv_order(shop, {"place_id": boys, "room": "Block A 2"}).json()
    forget_files(b["job_id"])
    hook = requests.post(f"{BASE}/api/upi-webhook/{shop['slug']}", headers={"X-Webhook-Secret": secret}, timeout=15,
                         json={"amount": 16.5, "note": b["token"], "raw_text": "Rs.16.50 credited via UPI Ref 998877665544"})
    assert hook.status_code == 200 and hook.json()["matched"] is True
    row = _db_job(b["job_id"])
    assert (row["payment_status"], row["status"]) == ("paid", "awaiting_payment")
    assert b["job_id"] not in _agent_queued_ids(shop)


def test_a_delivery_order_is_checked_before_anything_is_saved():
    d = _delivery_shop("dchk")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    other = _delivery_shop("dchk2")
    foreign_place = other["places"]["Boys Hostel"]
    file = _up_pdf(1, slug=shop["slug"])               # ONE upload, tried again after every refusal: it must stay free
    from app.models import Job
    def count():
        db = _Session()
        try:
            return db.query(Job).filter(Job.shop_id == shop["id"]).count()
        finally:
            db.close()
    ok_room = "Block C 214"
    bad = [
        ({"place_id": boys}, 422),                                         # no room
        ({"place_id": boys, "room": ""}, 422),
        ({"place_id": boys, "room": "  \u0000 "}, 422),
        ({"place_id": boys, "room": "ab"}, 422),                           # too short to find anybody
        ({"place_id": boys, "room": "x" * 121}, 422),
        ({"place_id": boys, "room": 12345}, 422),
        ({"room": ok_room}, 422),                                          # no place
        ({"place_id": True, "room": ok_room}, 422),
        ({"place_id": "abc", "room": ok_room}, 422),
        ({"place_id": 10 ** 9, "room": ok_room}, 422),                     # no such place
        ({"place_id": foreign_place, "room": ok_room}, 422),               # another shop's place
        ("not-an-object", 422),
    ]
    for delivery, code in bad:
        r = _dlv_order(shop, delivery, ready=file)
        assert r.status_code == code, (delivery, r.status_code, r.text)
        assert count() == 0, f"{delivery!r} left an order behind"
    # a bad phone number: the delivery person must be able to call
    assert _dlv_order(shop, {"place_id": boys, "room": ok_room}, phone="12345", ready=file).status_code == 422
    assert count() == 0
    # a place the owner turned off
    gate = d["places"]["Main Gate"]
    assert _dlv(auth, "PUT", f"/places/{gate}", json={"is_active": False}).status_code == 200
    off = _dlv_order(shop, {"place_id": gate, "room": ok_room}, ready=file)
    assert off.status_code == 422 and "place" in off.json()["detail"].lower(), off.text
    assert count() == 0
    # delivery is not on: plain words, and pick-up still works with the very same file
    assert _dlv(auth, "PATCH", json={"on": False}).status_code == 200
    r = _dlv_order(shop, {"place_id": boys, "room": ok_room}, ready=file)
    assert r.status_code == 409 and "pick" in r.json()["detail"].lower(), r.text
    pick = _dlv_order(shop, None, ready=file)
    assert pick.status_code == 200 and pick.json()["status"] == "queued", pick.text


def test_delivery_room_is_cleaned_and_the_fee_is_what_the_customer_saw_when_ordering():
    d = _delivery_shop("dfee")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    out = _dlv_order(shop, {"place_id": boys, "room": "  Block\u0000 C \n  room   12 "}).json()
    assert _db_job(out["job_id"])["delivery_room"] == "Block C room 12"
    assert _dlv(auth, "PUT", f"/places/{boys}", json={"fee": 40}).status_code == 200      # the owner raises the fee later
    assert _dlv(auth, "PUT", f"/places/{boys}", json={"name": "Renamed"}).status_code == 200
    row = _db_job(out["job_id"])
    assert (row["delivery_fee"], row["delivery_place"]) == (15.0, "Boys Hostel"), "an order keeps the fee and place name the customer agreed to"
    status = requests.get(f"{BASE}/s/{shop['slug']}/jobs/{out['token']}/status", timeout=15).json()
    assert status["amount_due"] == 16.5 and status["delivery_fee"] == 15.0


def test_pickup_orders_are_unchanged_even_when_the_shop_delivers():
    d = _delivery_shop("dpick")
    shop = d["shop"]
    r = _dlv_order(shop, None)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "queued" and out["is_delivery"] is False and out["delivery_fee"] == 0.0 and out["amount_due"] == out["total_price"]
    assert out["job_id"] in _agent_queued_ids(shop)
    assert _db_job(out["job_id"])["delivery_room"] is None


def test_what_the_customer_can_see_about_a_delivery_order_has_no_address_or_phone():
    d = _delivery_shop("dpriv")
    shop, boys = d["shop"], d["places"]["Boys Hostel"]
    out = _dlv_order(shop, {"place_id": boys, "room": "Secret Block 9"}, phone="9876544444").json()
    status = requests.get(f"{BASE}/s/{shop['slug']}/jobs/{out['token']}/status", timeout=15)
    assert status.status_code == 200
    body = status.json()
    assert body["is_delivery"] is True and body["delivery_place"] == "Boys Hostel" and body["amount_due"] == 16.5
    assert "Secret Block 9" not in status.text and "9876544444" not in status.text and "delivery_room" not in body
    mine = requests.post(f"{BASE}/s/{shop['slug']}/my-orders", json={"orders": [{"token": out["token"], "phone": "9876544444"}]}, timeout=15).json()["orders"][0]
    assert mine["is_delivery"] is True and mine["delivery_place"] == "Boys Hostel" and mine["amount_due"] == 16.5 and mine["delivery_fee"] == 15.0


def test_orders_waiting_for_payment_are_listed_with_the_active_orders():
    d = _delivery_shop("dq")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    old = _dlv_order(shop, None).json()
    assert requests.patch(f"{BASE}/api/dashboard/queue/{old['job_id']}/status", headers=auth, json={"status": "collected"}, timeout=15).status_code == 200
    new = _dlv_order(shop, {"place_id": boys, "room": "Block E 3"}).json()
    assert new["status"] == "awaiting_payment", new
    ids = [j["id"] for j in requests.get(f"{BASE}/api/dashboard/queue", headers=auth, timeout=15).json()["jobs"]]
    assert ids.index(new["job_id"]) < ids.index(old["job_id"]), "an order the shop is waiting on must not hide below finished ones"


def test_the_customer_and_owner_pages_know_about_delivery_and_say_it_in_telugu_and_hindi():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend"
    page = (root / "index.html").read_text(encoding="utf-8")
    words = (root / "i18n.js").read_text(encoding="utf-8")
    dash = (root / "dashboard.html").read_text(encoding="utf-8")
    for el in ('id="delivery-box"', 'id="delivery-place"', 'id="delivery-room"', 'name="receive-mode"', "C.delivery", "payload.delivery"):
        assert el in page, el
    for text in (
        "Pick up at the shop", "Deliver to me", "Where should we deliver?", "Choose a place", "Room, block or landmark",
        "Delivery fee", "Waiting for your payment", "Pay first. Your print starts as soon as the shop sees your payment.",
        "Delivery to", "Keep this token. We will bring your prints to you.",
    ):
        assert f"'{text}':" in words, text
        assert text in page, text
    # what the server says when it refuses a delivery order is shown as it is, so it must be translated too
    for text in (
        "Delivery is not available right now. You can still order for pick-up.",
        "That delivery place is not available any more. Please choose another place.",
        "Please tell us your room, block or landmark (3 to 120 characters).",
        "Please enter a valid 10-digit phone number so the delivery person can call you.",
        "Delivery orders are paid by UPI before printing.",
    ):
        assert f"'{text}':" in words, text
    for el in ("Payment received", "Waiting for payment", "delivery_place", "delivery_room", "amount_due", "awaiting_payment"):
        assert el in dash, el


# ===========================================================================
# Delivery stage 1c: handover code, out for delivery -> delivered, safety nets, expiry, privacy, closing report
# ===========================================================================

def _dlv_paid_ready(d, *, room="Block C 12", phone="9876500222", name="Rita"):
    """A delivery order that is paid and printed (status ready): the shop is about to take it out."""
    out = _dlv_order(d["shop"], {"place_id": d["places"]["Boys Hostel"], "room": room}, name=name, phone=phone).json()
    jid = out["job_id"]
    pay = requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/payment", headers=d["auth"], json={"payment_status": "paid", "payment_method": "upi"}, timeout=15)
    assert pay.status_code == 200, pay.text
    ready = requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/status", headers=d["auth"], json={"status": "ready"}, timeout=15)
    assert ready.status_code == 200, ready.text
    return {"id": jid, "token": out["token"], "phone": phone}


def _deliver(d, jid, **body):
    return requests.patch(f"{BASE}/api/dashboard/jobs/{jid}/delivery", headers=d["auth"], json=body, timeout=15)


def _my_order(shop: dict, token: str, phone: str) -> list:
    r = requests.post(f"{BASE}/s/{shop['slug']}/my-orders", json={"orders": [{"token": token, "phone": phone}]}, timeout=15)
    assert r.status_code == 200, r.text
    return r.json()["orders"]


def _ledger_rows(job_id: int) -> list:
    from app.models import CommissionLedger
    db = _Session()
    try:
        return [(r.gross_amount, r.commission_amount, r.status) for r in db.query(CommissionLedger).filter(CommissionLedger.job_id == job_id).all()]
    finally:
        db.close()


def _db_update_job(job_id: int, **changes):
    from app.models import Job
    db = _Session()
    try:
        db.query(Job).filter(Job.id == job_id).update(changes)
        db.commit()
    finally:
        db.close()


def test_a_delivery_order_has_a_handover_code_that_only_its_customer_can_see():
    d = _delivery_shop("hcode")
    shop = d["shop"]
    o = _dlv_paid_ready(d)
    code = _db_job(o["id"])["delivery_code"]
    assert code and len(code) == 4 and code.isdigit(), code
    # the customer, who knows the phone number of the order
    mine = _my_order(shop, o["token"], o["phone"])
    assert len(mine) == 1 and mine[0]["delivery_code"] == code
    assert _my_order(shop, o["token"], "9000000000") == [], "someone who only guessed the token gets nothing"
    # nobody else ever sees it: the public tracker, the owner's lists and details, the shop PC app
    pub = requests.get(f"{BASE}/s/{shop['slug']}/jobs/{o['token']}/status", timeout=15).json()
    assert "delivery_code" not in pub and "delivery_room" not in pub
    q = requests.get(f"{BASE}/api/dashboard/queue", headers=d["auth"], timeout=15).json()["jobs"]
    assert all("delivery_code" not in j for j in q)
    det = requests.get(f"{BASE}/api/dashboard/queue/{o['id']}", headers=d["auth"], timeout=15).json()
    assert "delivery_code" not in det
    agent_view = requests.get(f"{BASE}/api/jobs/{o['id']}", headers={"X-API-Key": shop["key"]}, timeout=15).json()
    assert "delivery_code" not in agent_view and "delivery_room" not in agent_view
    # a pick-up order has no code at all
    pickup = _dlv_order(shop, None, phone="9876500333").json()
    assert _db_job(pickup["job_id"])["delivery_code"] is None
    assert _my_order(shop, pickup["token"], "9876500333")[0]["delivery_code"] is None


def test_the_owner_takes_a_printed_delivery_out_and_marks_it_delivered_with_the_customers_code():
    d = _delivery_shop("hflow")
    o = _dlv_paid_ready(d)
    code = _db_job(o["id"])["delivery_code"]
    wrong = "0000" if code != "0000" else "1111"

    out = _deliver(d, o["id"], action="out")
    assert out.status_code == 200 and out.json()["status"] == "out_for_delivery", out.text
    assert "delivery_code" not in out.json(), "the owner must not be able to read the code, only to type what the customer says"
    assert _deliver(d, o["id"], action="out").json()["status"] == "out_for_delivery", "tapping twice does no harm"

    for body in ({"action": "delivered", "code": wrong}, {"action": "delivered"}, {"action": "delivered", "code": "12"}, {"action": "delivered", "code": 1234}):
        r = _deliver(d, o["id"], **body)
        assert r.status_code == 422, (body, r.text)
        assert _db_job(o["id"])["status"] == "out_for_delivery", "a wrong code changes nothing"
    assert _ledger_rows(o["id"]) == [], "no commission before it is really delivered"

    done = _deliver(d, o["id"], action="delivered", code=code)
    assert done.status_code == 200 and done.json()["status"] == "collected", done.text
    assert _ledger_rows(o["id"]) == [(1.5, round(1.5 * 5.0 / 100, 2), "pending")], "commission on the print amount only, once"
    again = _deliver(d, o["id"], action="delivered", code=code)
    assert again.status_code == 200 and again.json()["status"] == "collected"
    assert len(_ledger_rows(o["id"])) == 1, "delivering twice must not earn commission twice"
    # the customer's page says delivered
    assert _my_order(d["shop"], o["token"], o["phone"])[0]["status"] == "collected"


def test_the_delivery_buttons_refuse_what_makes_no_sense():
    d = _delivery_shop("hrules")
    shop = d["shop"]
    boys = d["places"]["Boys Hostel"]
    # waiting for payment: nothing to take out
    waiting = _dlv_order(shop, {"place_id": boys, "room": "Block A 1"}).json()
    assert _deliver(d, waiting["job_id"], action="out").status_code == 409
    assert _deliver(d, waiting["job_id"], action="delivered", skip_code=True).status_code == 409
    assert _db_job(waiting["job_id"])["status"] == "awaiting_payment"
    # paid but not printed yet
    queued = _dlv_order(shop, {"place_id": boys, "room": "Block A 2"}).json()
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{queued['job_id']}/payment", headers=d["auth"], json={"payment_status": "paid"}, timeout=15).status_code == 200
    refused = _deliver(d, queued["job_id"], action="out")
    assert refused.status_code == 409 and "print" in refused.json()["detail"].lower()
    # a pick-up order is not a delivery
    pickup = _dlv_order(shop, None, phone="9876500444").json()
    assert _deliver(d, pickup["job_id"], action="out").status_code == 409
    # an order the shop forced through without payment can never be marked delivered
    forced = _dlv_order(shop, {"place_id": boys, "room": "Block A 3"}).json()
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{forced['job_id']}/status", headers=d["auth"], json={"status": "ready"}, timeout=15).status_code == 200
    unpaid = _deliver(d, forced["job_id"], action="delivered", skip_code=True)
    assert unpaid.status_code == 409 and "payment" in unpaid.json()["detail"].lower()
    # a cancelled order cannot be delivered
    o = _dlv_paid_ready(d, room="Block A 4", phone="9876500555")
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{o['id']}/status", headers=d["auth"], json={"status": "cancelled"}, timeout=15).status_code == 200
    assert _deliver(d, o["id"], action="out").status_code == 409
    # junk
    ok = _dlv_paid_ready(d, room="Block A 5", phone="9876500666")
    assert _deliver(d, ok["id"], action="fly").status_code == 422
    assert _deliver(d, ok["id"]).status_code == 422
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{ok['id']}/delivery", json={"action": "out"}, timeout=15).status_code == 401
    # when the customer cannot find the code the owner can still hand over, straight from "ready"
    done = _deliver(d, ok["id"], action="delivered", skip_code=True)
    assert done.status_code == 200 and done.json()["status"] == "collected"
    # taking it back out of "out for delivery" (a wrong tap) works through the normal status buttons
    back = _dlv_paid_ready(d, room="Block A 6", phone="9876500777")
    assert _deliver(d, back["id"], action="out").status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{back['id']}/status", headers=d["auth"], json={"status": "ready"}, timeout=15).json()["status"] == "ready"
    assert requests.patch(f"{BASE}/api/dashboard/queue/{back['id']}/status", headers=d["auth"], json={"status": "out_for_delivery"}, timeout=15).status_code == 200


def test_the_shop_pc_app_can_never_mark_a_delivery_order_collected():
    d = _delivery_shop("hagent")
    shop = d["shop"]
    o = _dlv_paid_ready(d)
    key = {"X-API-Key": shop["key"]}
    seen = requests.get(f"{BASE}/api/jobs/{o['id']}", headers=key, timeout=15).json()
    assert seen["is_delivery"] is True and "delivery_room" not in seen
    auto = requests.patch(f"{BASE}/api/jobs/{o['id']}/status", headers=key, json={"status": "collected", "agent_note": "Auto-collected by Varna Agent"}, timeout=15)
    assert auto.status_code == 200 and auto.json()["status"] == "ready", "old shop PC apps still try this: it is ignored, not an error"
    assert _db_job(o["id"])["status"] == "ready"
    assert _ledger_rows(o["id"]) == []
    # a pick-up order is collected by the shop PC as always
    pickup = _dlv_order(shop, None, phone="9876500888").json()
    plain = requests.patch(f"{BASE}/api/jobs/{pickup['job_id']}/status", headers=key, json={"status": "collected"}, timeout=15)
    assert plain.status_code == 200 and plain.json()["status"] == "collected"


def test_the_customer_is_buzzed_when_the_delivery_leaves_and_never_told_to_collect(monkeypatch):
    import json as _json
    from types import SimpleNamespace
    from app import push
    sent = []
    monkeypatch.setattr(push, "webpush", lambda **kw: sent.append(_json.loads(kw["data"])))

    class _Inline:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(push.threading, "Thread", _Inline)
    shop = SimpleNamespace(name="Campus Print", slug="campus")
    sub = lambda lang: _json.dumps({"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {"p256dh": "a", "auth": "b"}, "lang": lang})
    job = lambda status, delivery, lang="en": SimpleNamespace(status=status, is_delivery=delivery, push_subscription=sub(lang), token="A-007")

    push.notify_ready(job("ready", False), shop, "printed")
    assert len(sent) == 1 and "collect" in sent[0]["body"].lower(), "pick-up orders: buzz when ready, as before"
    sent.clear()
    push.notify_ready(job("ready", True), shop, "printed")
    assert sent == [], "a printed delivery is not 'ready to collect': nothing to tell the customer yet"
    push.notify_ready(job("out_for_delivery", True), shop, "ready")
    assert len(sent) == 1
    assert "collect" not in sent[0]["body"].lower() and "A-007" in sent[0]["body"] and "way" in sent[0]["title"].lower(), sent
    sent.clear()
    push.notify_ready(job("out_for_delivery", True), shop, "out_for_delivery")
    assert sent == [], "no second buzz for the same change"
    for lang in ("te", "hi"):
        push.notify_ready(job("out_for_delivery", True, lang), shop, "ready")
    assert len(sent) == 2 and all(m["title"] and m["title"] != push._MESSAGES["en"][0] for m in sent)
    assert not any("way" in m["title"].lower() for m in sent), "the Telugu and Hindi buzz are really translated"


def test_delivery_orders_nobody_pays_for_are_cancelled_after_two_hours_and_their_files_go():
    from datetime import datetime, timedelta
    from app import cleanup
    from app.models import AuditLog
    d = _delivery_shop("hexp")
    shop, boys = d["shop"], d["places"]["Boys Hostel"]
    old = datetime.utcnow() - timedelta(hours=3)

    def order(room, phone):
        return _dlv_order(shop, {"place_id": boys, "room": room}, phone=phone).json()

    fresh = order("Block B 1", "9876501001")
    stale = order("Block B 2", "9876501002")
    claimed = order("Block B 3", "9876501003")
    paid = order("Block B 4", "9876501004")
    pickup = _dlv_order(shop, None, phone="9876501005").json()
    assert requests.post(f"{BASE}/s/{shop['slug']}/jobs/{claimed['token']}/pay-intent", json={"method": "upi", "phone": "9876501003", "utr": "123456789012"}, timeout=15).status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{paid['job_id']}/payment", headers=d["auth"], json={"payment_status": "paid"}, timeout=15).status_code == 200
    _db_update_job(fresh["job_id"], created_at=datetime.utcnow() - timedelta(minutes=100))
    for o in (stale, claimed, paid, pickup):
        _db_update_job(o["job_id"], created_at=old)

    assert cleanup.expire_unpaid_delivery_orders() >= 1
    status = lambda o: _db_job(o["job_id"])["status"]
    assert status(stale) == "cancelled"
    assert status(fresh) == "awaiting_payment", "still inside the two hours"
    assert status(claimed) == "awaiting_payment", "the customer says they paid: the owner decides, we never cancel that"
    assert status(paid) == "queued"
    assert status(pickup) != "cancelled", "pick-up orders are never touched"
    assert cleanup.expire_unpaid_delivery_orders() == 0, "nothing left to cancel"

    db = _Session()
    try:
        notes = [r.detail for r in db.query(AuditLog).filter(AuditLog.job_id == stale["job_id"], AuditLog.action == "status_change")]
    finally:
        db.close()
    assert any("not paid in time" in (n or "") for n in notes), notes
    # the customer's page says why
    assert requests.get(f"{BASE}/s/{shop['slug']}/jobs/{stale['token']}/status", timeout=15).json()["status"] == "cancelled"
    # its files do not wait for the 24-hour sweep: the normal finished-order sweep takes them
    _db_update_job(stale["job_id"], updated_at=datetime.utcnow() - timedelta(minutes=11))
    cleanup.cleanup_finished_files()
    from app.cleanup import files_deleted
    db = _Session()
    try:
        assert files_deleted(db, stale["job_id"]) is True
        assert files_deleted(db, fresh["job_id"]) is False
    finally:
        db.close()


def test_the_room_and_code_are_wiped_a_day_after_the_delivery_is_over():
    from datetime import datetime, timedelta
    from app import cleanup
    d = _delivery_shop("hpurge")
    longago = datetime.utcnow() - timedelta(hours=25)
    delivered = _dlv_paid_ready(d, room="Block P 1", phone="9876502001")
    recent = _dlv_paid_ready(d, room="Block P 2", phone="9876502002")
    on_way = _dlv_paid_ready(d, room="Block P 3", phone="9876502003")
    cancelled = _dlv_paid_ready(d, room="Block P 4", phone="9876502004")
    assert _deliver(d, delivered["id"], action="delivered", skip_code=True).status_code == 200
    assert _deliver(d, recent["id"], action="delivered", skip_code=True).status_code == 200
    assert _deliver(d, on_way["id"], action="out").status_code == 200
    assert requests.patch(f"{BASE}/api/dashboard/jobs/{cancelled['id']}/status", headers=d["auth"], json={"status": "cancelled"}, timeout=15).status_code == 200
    for o in (delivered, on_way, cancelled):
        _db_update_job(o["id"], updated_at=longago)

    assert cleanup.purge_delivery_details() >= 2
    gone = lambda o: (_db_job(o["id"])["delivery_room"], _db_job(o["id"])["delivery_code"])
    assert gone(delivered) == (None, None) and gone(cancelled) == (None, None)
    assert gone(recent)[0] == "Block P 2" and gone(recent)[1], "the customer may still need it today"
    assert gone(on_way)[0] == "Block P 3" and gone(on_way)[1], "still on its way: the address is still needed, however old"
    row = _db_job(delivered["id"])
    assert row["delivery_place"] == "Boys Hostel" and row["delivery_fee"] == 15.0, "the place and fee are not personal and the books need them"
    assert cleanup.purge_delivery_details() == 0
    # the customer's order list still works and still says delivered
    assert _my_order(d["shop"], delivered["token"], delivered["phone"])[0]["status"] == "collected"
    assert _my_order(d["shop"], delivered["token"], delivered["phone"])[0]["delivery_code"] is None


def test_the_background_sweep_runs_the_delivery_clean_up():
    import inspect
    from app import main
    src = inspect.getsource(main._start_cleanup_scheduler)
    assert "expire_unpaid_delivery_orders" in src and "purge_delivery_details" in src


def test_the_closing_report_counts_what_the_customer_really_paid_and_shows_the_delivery_fees():
    d = _delivery_shop("hrep")
    shop, auth, boys = d["shop"], d["auth"], d["places"]["Boys Hostel"]
    o = _dlv_paid_ready(d)                                        # print 1.50 + delivery 15.00, paid by UPI
    waiting = _dlv_order(shop, {"place_id": boys, "room": "Block R 9"}, phone="9876503001").json()   # 16.50 still to come
    pickup = _dlv_order(shop, None, phone="9876503002").json()                                       # 1.50, unpaid, as before
    today = requests.get(f"{BASE}/api/dashboard/reports/today", headers=auth, timeout=15).json()
    assert today["upi"] == {"count": 1, "amount": 16.5}, today
    assert today["delivery_fees"] == {"count": 1, "amount": 15.0}, today
    assert today["unpaid"]["count"] == 2 and today["unpaid"]["amount"] == 18.0, today
    by_token = {x["token"]: x for x in today["unpaid"]["orders"]}
    assert by_token[waiting["token"]]["amount_due"] == 16.5 and by_token[pickup["token"]]["amount_due"] == 1.5
    daily = requests.get(f"{BASE}/api/dashboard/reports/daily?days=1", headers=auth, timeout=15).json()
    row = daily[-1]
    assert row["upi"] == 16.5 and row["delivery_fees"] == 15.0 and row["unpaid"] == 18.0 and row["revenue"] == 34.5, row


def test_the_owner_and_customer_pages_have_the_delivery_steps_and_say_them_in_telugu_and_hindi():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend"
    page = (root / "index.html").read_text(encoding="utf-8")
    words = (root / "i18n.js").read_text(encoding="utf-8")
    dash = (root / "dashboard.html").read_text(encoding="utf-8")
    for el in ("delivery_code", "out_for_delivery", "On its way to you", "Your handover code"):
        assert el in page, el
    for text in (
        "On its way to you",
        "Your handover code",
        "Tell this code to the delivery person when you get your prints.",
        "This order was cancelled. If you already paid, please talk to the shop.",
    ):
        assert f"'{text}':" in words, text
        assert text in page, text
    for el in ('id="delivery-board"', "out_for_delivery", "Out for delivery", "Delivered", "skip_code", "/delivery", "delivery_fees", "amount_due"):
        assert el in dash, el
    # delivery orders are never answered with the pick-up WhatsApp text ("ready for pickup")
    assert "j.is_delivery" in dash[dash.index("function buildWaUrl"):dash.index("function maybeOpenOwnerWhatsapp")]
