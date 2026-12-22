"""Shop PC app updates (audit H6, the part that needs no database change): the server learns the newest app version from
VERSION.txt inside the released zip, tells owners whose PC runs an older one, publishes the SHA-256, and explains the
Windows "Run anyway" box in plain words. Throw-away folders only; no live server and no network.
"""
import os
import re
import zipfile
from pathlib import Path

import pytest
import yaml

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import agent_bundle, agent_release
from app.config import settings

REPO = Path(__file__).resolve().parents[2]
SHA = "ab" * 32


def _make_zip(path: Path, version="1.4.0", sha=SHA, folder="PrintQ-ShopPC/", text=None):
    if text is None:   # the Windows build writes CRLF line ends
        text = "\r\n".join([f"version={version}", f"sha256={sha}", "built=2026-12-22T10:00:00Z"]) + "\r\n"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{folder}PrintQ.exe", b"MZ")
        if text is not False:
            z.writestr(f"{folder}VERSION.txt", text)
    return path


@pytest.fixture()
def kept_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    return tmp_path / "_shop_pc_app.zip"


def test_the_newest_version_is_read_from_the_kept_zip(kept_zip):
    _make_zip(kept_zip)
    assert agent_release.latest_release() == {"version": "1.4.0", "sha256": SHA, "built": "2026-12-22T10:00:00Z"}


@pytest.mark.parametrize("make", [
    lambda p: None,                                                  # no app kept yet
    lambda p: _make_zip(p, text=False),                              # a release built before VERSION.txt existed
    lambda p: _make_zip(p, version="latest"),                        # garbage
    lambda p: _make_zip(p, version="1.4.0; rm -rf /"),
    lambda p: _make_zip(p, text="sha256=" + SHA),                    # no version line
    lambda p: p.write_bytes(b"this is not a zip"),
])
def test_an_unknown_or_broken_release_means_no_notice_and_no_crash(kept_zip, make):
    make(kept_zip)
    assert agent_release.latest_release() is None
    assert agent_release.update_for("1.0.0") is None


def test_a_bad_checksum_line_is_ignored_but_the_version_still_counts(kept_zip):
    _make_zip(kept_zip, sha="not-a-checksum")
    assert agent_release.latest_release()["version"] == "1.4.0"
    assert agent_release.latest_release()["sha256"] is None


def test_a_replaced_zip_is_read_again(kept_zip):
    _make_zip(kept_zip, version="1.4.0")
    assert agent_release.latest_release()["version"] == "1.4.0"
    _make_zip(kept_zip, version="1.5.0")
    os.utime(kept_zip, (kept_zip.stat().st_atime + 10, kept_zip.stat().st_mtime + 10))
    assert agent_release.latest_release()["version"] == "1.5.0"


def test_only_a_pc_with_an_older_version_gets_the_notice(kept_zip):
    _make_zip(kept_zip, version="1.10.0")
    note = agent_release.update_for("1.9.0")
    assert note == {"latest": "1.10.0", "current": "1.9.0", "sha256": SHA}, "1.10 is newer than 1.9 (numbers, not text)"
    assert agent_release.update_for("1.10.0") is None
    assert agent_release.update_for("1.11.0") is None, "a PC that is ahead of the release is left alone"
    assert agent_release.update_for("1.10") is None, "same version written shorter"
    for unknown in (None, "", "dev", "1.x"):
        assert agent_release.update_for(unknown) is None


def test_version_numbers_compare_as_numbers():
    assert agent_release.parse_version("1.3.0") == (1, 3, 0)
    assert agent_release.parse_version(" 1.3 ") == (1, 3)
    assert agent_release.parse_version("1.3.0-beta") is None
    assert agent_release.is_older("1.3.0", "1.10.0") and not agent_release.is_older("1.10.0", "1.3.0")


def test_the_server_only_goes_to_fetch_the_app_on_a_real_server(monkeypatch):
    calls = []
    monkeypatch.setattr(agent_bundle, "base_zip", lambda: calls.append(1))
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert agent_release.refresh() is False and not calls, "tests and dev machines must never download the app"
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert agent_release.refresh() is True and calls == [1]

    def boom():
        raise agent_bundle.AppNotReady("github is down")
    monkeypatch.setattr(agent_bundle, "base_zip", boom)
    assert agent_release.refresh() is False, "an unreachable GitHub must never break the server"


def test_two_workers_never_write_the_same_partial_download():
    src = (REPO / "backend" / "app" / "agent_bundle.py").read_text(encoding="utf-8")
    assert "getpid()" in src, "each process needs its own .part file"


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app)


def test_the_release_endpoint_publishes_version_and_checksum(client, kept_zip):
    assert client.get("/api/agent/release").json() == {"version": None, "sha256": None, "built": None}
    _make_zip(kept_zip)
    r = client.get("/api/agent/release")
    assert r.status_code == 200 and r.json() == {"version": "1.4.0", "sha256": SHA, "built": "2026-12-22T10:00:00Z"}
    assert "no-cache" in r.headers["cache-control"]


def test_the_run_anyway_guide_is_served_and_plain(client):
    r = client.get("/run-anyway")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    html = r.text
    for needle in ("Windows protected your PC", "More info", "Run anyway", "certutil -hashfile PrintQ.exe SHA256",
                   "/api/agent/release", "Ctrl+Shift+Esc", "End task"):
        assert needle in html, needle
    assert "/static/theme.css" in html
    assert not re.search(r'(src|href)="https?://', html), "no outside files: the page must work on a slow shop connection"


def test_the_dashboard_tells_the_owner_and_links_the_guide():
    html = (REPO / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    for needle in ("agent_update", "/run-anyway", "pcState.update"):
        assert needle in html, needle


def test_the_build_workflow_puts_the_version_and_checksums_in_the_release():
    text = (REPO / ".github" / "workflows" / "shop-pc-app.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    steps = "\n".join(str(s.get("run", "")) for s in wf["jobs"]["build"]["steps"])
    assert "VERSION.txt" in steps and "Get-FileHash" in steps and "SHA-256" in steps
    pattern = re.search(r"-Pattern '(\^AGENT_VERSION[^']*)'", steps).group(1)
    agent_src = (REPO / "agent" / "agent.py").read_text(encoding="utf-8")
    m = re.search(pattern, agent_src, re.M)
    assert m, "the workflow's pattern must find AGENT_VERSION in agent/agent.py"
    assert agent_release.parse_version(m.group(1)) is not None
    # VERSION.txt must be written before the zip is made, or it would not be inside
    assert steps.index("VERSION.txt") < steps.index("Compress-Archive")
