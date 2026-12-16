"""A shop owner double-clicks PrintQ.exe once: it must start with Windows, say it is connected, and never nag."""
import configparser

import pytest

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag


class _Reply:
    def __init__(self, status=200):
        self.status_code = status
        self.ok = status < 400

    def json(self):
        return {}


@pytest.fixture
def pc(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text("[server]\nurl = https://shop.example.com\napi_key = KEY\n\n[agent]\nseparator_page = true\n", encoding="utf-8")
    monkeypatch.setattr(ag, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.sys, "frozen", True, raising=False)
    monkeypatch.setattr(ag, "_welcome_done", False)
    monkeypatch.setattr(ag, "_bad_key_warned", False)
    seen = {"boxes": [], "autostart": 0}
    monkeypatch.setattr(ag, "show_message", lambda title, text: seen["boxes"].append((title, text)))
    monkeypatch.setattr(ag, "install_autostart", lambda: seen.__setitem__("autostart", seen["autostart"] + 1))
    monkeypatch.setattr(ag, "discover_printers", lambda force=False: [])
    monkeypatch.setattr(ag, "build_printers_payload", lambda health: [])
    monkeypatch.setattr(ag, "_last_heartbeat", 0.0)
    return cfg_path, seen


def test_first_connection_sets_up_start_with_windows_and_says_so_once(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag, "api_post_response", lambda path, data: _Reply(200))
    ag.maybe_heartbeat(force=True)
    assert seen["autostart"] == 1 and len(seen["boxes"]) == 1
    assert "connected" in seen["boxes"][0][1].lower()
    cfg = configparser.ConfigParser()
    cfg.read(cfg_path)
    assert cfg["agent"]["welcomed"] == "true" and cfg["server"]["api_key"] == "KEY"     # the rest of the file is kept
    # next heartbeat, and even a restart (flag is in config.ini), stay quiet
    monkeypatch.setattr(ag, "_last_heartbeat", 0.0)
    ag.maybe_heartbeat(force=True)
    monkeypatch.setattr(ag, "_welcome_done", False)
    ag.maybe_heartbeat(force=True)
    assert seen["autostart"] == 1 and len(seen["boxes"]) == 1


def test_no_pop_up_when_the_server_cannot_be_reached(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag, "api_post_response", lambda path, data: None)
    ag.maybe_heartbeat(force=True)
    assert seen["boxes"] == [] and seen["autostart"] == 0


def test_a_refused_key_tells_the_owner_to_download_the_app_again_once(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag, "api_post_response", lambda path, data: _Reply(401))
    ag.maybe_heartbeat(force=True)
    monkeypatch.setattr(ag, "_last_heartbeat", 0.0)
    ag.maybe_heartbeat(force=True)
    assert len(seen["boxes"]) == 1 and "download" in seen["boxes"][0][1].lower()
    assert seen["autostart"] == 0


def test_developers_running_the_python_script_get_no_pop_ups_or_start_up_changes(pc, monkeypatch):
    cfg_path, seen = pc
    monkeypatch.setattr(ag.sys, "frozen", False, raising=False)
    monkeypatch.setattr(ag, "api_post_response", lambda path, data: _Reply(200))
    ag.maybe_heartbeat(force=True)
    assert seen["boxes"] == [] and seen["autostart"] == 0


def test_files_named_in_config_are_kept_next_to_it_not_where_windows_happens_to_start_the_app(monkeypatch, tmp_path):
    """Start-up tasks begin in C:\\Windows\\System32; a relative ./cache or ./agent.log must not end up there."""
    monkeypatch.setattr(ag, "CONFIG_FILE", tmp_path / "config.ini")
    assert ag._beside_config("./cache") == tmp_path / "cache"
    assert ag._beside_config("agent.log") == tmp_path / "agent.log"
    absolute = tmp_path / "elsewhere" / "state.db"
    assert ag._beside_config(str(absolute)) == absolute


def test_app_opened_without_shop_settings_tells_the_owner_what_to_do(monkeypatch, tmp_path):
    """The raw app from GitHub has no config.ini; with no black window the owner would see nothing at all."""
    boxes = []
    monkeypatch.setattr(ag, "CONFIG_FILE", tmp_path / "missing.ini")
    monkeypatch.setattr(ag.platform, "system", lambda: "Windows")
    monkeypatch.setattr(ag.sys, "frozen", True, raising=False)
    monkeypatch.setattr(ag.sys, "argv", ["PrintQ.exe"])
    monkeypatch.setattr(ag, "_native_message", lambda title, text: boxes.append(text))
    with pytest.raises(SystemExit):
        ag.load_config()
    assert len(boxes) == 1 and "download" in boxes[0].lower()
