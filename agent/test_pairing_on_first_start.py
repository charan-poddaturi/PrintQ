"""A downloaded shop PC app has no key inside, only a one-time pairing code (audit A2). On its first start it trades the
code for its own key, saves the key, and removes the code. Every failure is explained in plain words, and the owner is told
to download again when the code is no use any more."""
import configparser
import os
import subprocess
import sys
from pathlib import Path

import pytest

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag

AGENT_DIR = Path(__file__).resolve().parent
KEY = "f" * 64
CODE = "PQ-7-ABCD-2345"


def _write(path, server_extra="", agent=True):
    text = f"[server]\nurl = https://shop.example.com\n{server_extra}"
    if agent:
        text += "\n[agent]\nseparator_page = true\nwelcomed = false\n"
    path.write_text(text, encoding="utf-8")


def _read(path):
    cfg = configparser.ConfigParser()
    cfg.read(path, encoding="utf-8")
    return cfg


@pytest.fixture
def pc(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.ini"
    _write(cfg_path, f"pairing_code = {CODE}\n")
    monkeypatch.setattr(ag, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(ag, "API_KEY", "")
    monkeypatch.setattr(ag, "HEADERS", {"X-API-Key": ""})
    monkeypatch.setattr(ag, "SERVER_URL", "https://shop.example.com")
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.sys, "frozen", True, raising=False)
    seen = {"boxes": [], "pair": [], "sleeps": []}
    monkeypatch.setattr(ag, "_native_message", lambda title, text: seen["boxes"].append((title, text)))
    monkeypatch.setattr(ag.time, "sleep", lambda s: seen["sleeps"].append(s))

    def pair_ok(url, code):
        seen["pair"].append((url, code))
        return KEY

    monkeypatch.setattr(ag, "pair_with_code", pair_ok)
    return cfg_path, seen


def test_a_fresh_install_pairs_saves_its_key_and_drops_the_code(pc):
    cfg_path, seen = pc
    assert ag.ensure_paired() is True
    assert seen["pair"] == [("https://shop.example.com", CODE)]
    cfg = _read(cfg_path)
    assert cfg["server"]["api_key"] == KEY and "pairing_code" not in cfg["server"]
    assert cfg["server"]["url"] == "https://shop.example.com" and cfg["agent"]["separator_page"] == "true"   # the rest is kept
    assert ag.API_KEY == KEY and ag.HEADERS["X-API-Key"] == KEY
    assert not list(cfg_path.parent.glob("*.tmp")), "no half-written file left behind"
    assert seen["boxes"] == [], "success is quiet: the welcome box comes with the first connection"


def test_an_app_that_already_has_a_key_does_not_pair_again(pc, monkeypatch):
    cfg_path, seen = pc
    _write(cfg_path, "api_key = OLD\n")
    before = cfg_path.read_text(encoding="utf-8")
    monkeypatch.setattr(ag, "API_KEY", "OLD")
    assert ag.ensure_paired() is True
    assert seen["pair"] == [] and cfg_path.read_text(encoding="utf-8") == before


def test_a_pairing_code_next_to_a_key_is_ignored(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag, "API_KEY", "OLD")
    assert ag.ensure_paired() is True
    assert seen["pair"] == []


def test_a_slow_connection_is_retried_a_few_times(pc, monkeypatch):
    cfg_path, seen = pc
    calls = []

    def flaky(url, code):
        calls.append(code)
        if len(calls) < 3:
            raise ag.requests.ConnectionError("no network yet")
        return KEY

    monkeypatch.setattr(ag, "pair_with_code", flaky)
    assert ag.ensure_paired() is True
    assert len(calls) == 3 and len(seen["sleeps"]) == 2 and seen["boxes"] == []
    assert _read(cfg_path)["server"]["api_key"] == KEY


def test_no_internet_says_so_and_keeps_the_code_for_next_time(pc, monkeypatch):
    cfg_path, seen = pc

    def down(url, code):
        raise ag.requests.ConnectionError("down")

    monkeypatch.setattr(ag, "pair_with_code", down)
    assert ag.ensure_paired() is False
    assert len(seen["boxes"]) == 1 and "internet" in seen["boxes"][0][1].lower()
    cfg = _read(cfg_path)
    assert cfg["server"]["pairing_code"] == CODE and "api_key" not in cfg["server"], "the code is not burned by a bad connection"


def test_a_used_or_expired_code_tells_the_owner_to_download_again(pc, monkeypatch):
    cfg_path, seen = pc
    calls = []

    def refused(url, code):
        calls.append(code)
        raise ag.PairingRefused(401, "Invalid or expired pairing code")

    monkeypatch.setattr(ag, "pair_with_code", refused)
    assert ag.ensure_paired() is False
    assert len(calls) == 1, "a refused code is not tried again"
    title, text = seen["boxes"][0]
    assert "download" in text.lower() and "shop pc" in text.lower()


def test_too_many_tries_says_to_wait(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag, "pair_with_code", lambda u, c: (_ for _ in ()).throw(ag.PairingRefused(429, "slow down")))
    assert ag.ensure_paired() is False
    assert "wait" in seen["boxes"][0][1].lower()


def test_a_server_error_is_retried_and_then_reported_without_burning_the_code(pc, monkeypatch):
    cfg_path, seen = pc
    calls = []
    monkeypatch.setattr(ag, "pair_with_code", lambda u, c: calls.append(c) or (_ for _ in ()).throw(ag.PairingRefused(502, "bad gateway")))
    assert ag.ensure_paired() is False
    assert len(calls) > 1 and _read(cfg_path)["server"]["pairing_code"] == CODE
    assert "few minutes" in seen["boxes"][0][1].lower()


def test_no_key_and_no_code_says_to_download_again(pc):
    cfg_path, seen = pc
    _write(cfg_path)
    assert ag.ensure_paired() is False
    assert seen["pair"] == [] and "download" in seen["boxes"][0][1].lower()


def test_a_folder_that_cannot_be_written_is_reported_before_the_code_is_used(pc, monkeypatch):
    cfg_path, seen = pc
    real_open = open

    def no_tmp(path, *a, **kw):
        if str(path).endswith(".tmp"):
            raise PermissionError("read-only folder")
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", no_tmp)
    assert ag.ensure_paired() is False
    monkeypatch.undo()
    assert seen["pair"] == [], "the one-time code must not be spent when the key could not be saved"
    assert "folder" in seen["boxes"][0][1].lower()


def test_the_app_never_starts_polling_without_a_key(pc, monkeypatch):
    monkeypatch.setattr(ag, "ensure_paired", lambda: False)
    with pytest.raises(SystemExit):
        ag.run()


def test_a_refused_code_carries_its_status_and_still_counts_as_the_old_error(monkeypatch):
    class R:
        ok, status_code, text = False, 401, '{"detail":"Invalid or expired pairing code"}'

    monkeypatch.setattr(ag.requests, "post", lambda *a, **k: R())
    with pytest.raises(ag.PairingRefused) as e:
        ag.pair_with_code("https://x.example", CODE)
    assert e.value.status == 401 and isinstance(e.value, RuntimeError) and "Pairing failed (401)" in str(e.value)


def test_the_app_starts_up_from_a_config_that_has_a_code_and_no_key(tmp_path):
    cfg = tmp_path / "config.ini"
    _write(cfg, f"pairing_code = {CODE}\n")
    out = subprocess.run(
        [sys.executable, "-c", "import agent; print(repr(agent.API_KEY), agent.HEADERS)"],
        cwd=str(AGENT_DIR), env=dict(os.environ, VARNA_CONFIG=str(cfg)), capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().startswith("'' {'X-API-Key': ''}")


def _config_file_the_app_picks(tmp_path, **env):
    base = {k: v for k, v in os.environ.items() if k not in ("VARNA_CONFIG", "PRINTQ_CONFIG")}
    out = subprocess.run(
        [sys.executable, "-c", "import agent; print(agent.CONFIG_FILE)"],
        cwd=str(AGENT_DIR), env=dict(base, **env), capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_the_settings_file_can_be_pointed_to_by_the_new_name_and_the_old_name_still_works(tmp_path):
    new_cfg, old_cfg = tmp_path / "new.ini", tmp_path / "old.ini"
    _write(new_cfg, f"pairing_code = {CODE}\n")
    _write(old_cfg, f"pairing_code = {CODE}\n")
    assert _config_file_the_app_picks(tmp_path, VARNA_CONFIG=str(new_cfg)) == str(new_cfg)
    assert _config_file_the_app_picks(tmp_path, PRINTQ_CONFIG=str(old_cfg)) == str(old_cfg), "a shop PC set up before the rename keeps working"
    assert _config_file_the_app_picks(tmp_path, VARNA_CONFIG=str(new_cfg), PRINTQ_CONFIG=str(old_cfg)) == str(new_cfg), "the new name wins"


def test_the_bad_key_notice_covers_a_reset_key(pc, monkeypatch):
    monkeypatch.setattr(ag, "_bad_key_warned", False)
    shown = []
    monkeypatch.setattr(ag, "show_message", lambda title, text: shown.append(text))
    ag.on_bad_key()
    assert "reset" in shown[0].lower() and "download" in shown[0].lower()
