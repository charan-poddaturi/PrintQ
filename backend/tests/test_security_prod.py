"""Production-mode checks: the server is started as a separate process with APP_ENV=production."""
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

BACKEND = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def prod_server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("prod")
    port = _free_port()
    env = {
        **os.environ,
        "APP_ENV": "production",
        "SECRET_KEY": secrets.token_hex(32),
        "DATABASE_URL": f"sqlite:///{tmp / 'prod.db'}",
        "UPLOAD_DIR": str(tmp / "uploads"),
        "BASE_URL": "https://shop.example",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=BACKEND, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                if requests.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.25)
        else:
            proc.terminate()
            pytest.fail("production server did not start: " + proc.stdout.read().decode(errors="replace")[-2000:])
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def test_api_docs_are_hidden_in_production(prod_server):
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        r = requests.get(f"{prod_server}{path}", allow_redirects=False)
        assert r.status_code == 404, (path, r.status_code)
    # the public landing page must not advertise them either
    assert "/docs" not in requests.get(f"{prod_server}/").text


def test_https_sites_get_hsts_and_plain_http_does_not(prod_server):
    r = requests.get(f"{prod_server}/health", headers={"X-Forwarded-Proto": "https"})
    hsts = r.headers.get("Strict-Transport-Security", "")
    assert hsts.startswith("max-age=") and int(hsts.split("=")[1].split(";")[0]) >= 15552000, hsts
    assert "includeSubDomains" not in hsts and "preload" not in hsts   # one site only: do not bind other subdomains
    assert "Strict-Transport-Security" not in requests.get(f"{prod_server}/health").headers


def test_production_still_protects_admin_api_and_hides_cors(prod_server):
    assert requests.get(f"{prod_server}/api/admin/shops").status_code == 401
    r = requests.options(
        f"{prod_server}/api/admin/shops",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}
