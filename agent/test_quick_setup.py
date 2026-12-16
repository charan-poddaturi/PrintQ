"""One-line shop PC setup: `PrintQAgent.exe --setup --server URL --code CODE` asks nothing."""
import configparser

import pytest

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag


@pytest.fixture
def quick(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.ini"
    monkeypatch.setattr(ag, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: [{"name": "HP LaserJet", "virtual": False}])
    monkeypatch.setattr(ag, "find_sumatra", lambda: None)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("quick setup must not ask anything"))
    seen = {"autostart": 0, "paired": []}

    def fake_pair(url, code):
        seen["paired"].append((url, code))
        return "KEY-FROM-SERVER"

    monkeypatch.setattr(ag, "pair_with_code", fake_pair)
    monkeypatch.setattr(ag, "install_autostart", lambda: seen.__setitem__("autostart", seen["autostart"] + 1))
    monkeypatch.setattr(ag, "IS_WINDOWS", True)

    def run(*argv):
        monkeypatch.setattr(ag.sys, "argv", ["agent.py", *argv])
        return ag.run_setup_wizard()

    return run, cfg_path, seen


def test_code_and_server_set_everything_up_without_questions(quick):
    run, cfg_path, seen = quick
    rc = run("--setup", "--server", "https://shop.example.com/", "--code", "PQ-3-ABCD-EFGH")
    assert rc == 0
    assert seen["paired"] == [("https://shop.example.com", "PQ-3-ABCD-EFGH")]
    cfg = configparser.ConfigParser()
    cfg.read(cfg_path)
    assert cfg["server"]["url"] == "https://shop.example.com" and cfg["server"]["api_key"] == "KEY-FROM-SERVER"
    assert cfg["agent"]["separator_page"] == "true"
    assert cfg["agent"]["auto_whatsapp"] == "false"
    assert cfg["agent"]["auto_collect_seconds"] == "1800"
    assert seen["autostart"] == 1          # starts by itself when Windows starts


def test_code_without_server_address_stops_with_a_clear_message(quick, capsys):
    run, cfg_path, seen = quick
    rc = run("--setup", "--code", "PQ-3-ABCD-EFGH")
    assert rc == 1 and not cfg_path.exists() and seen["paired"] == []
    assert "--server" in capsys.readouterr().out


def test_wrong_or_expired_code_is_explained_and_nothing_is_saved(quick, monkeypatch, capsys):
    run, cfg_path, seen = quick

    def refuse(url, code):
        raise RuntimeError("Pairing failed (400): expired")

    monkeypatch.setattr(ag, "pair_with_code", refuse)
    rc = run("--setup", "--server", "https://shop.example.com", "--code", "PQ-3-OLD")
    assert rc == 1 and not cfg_path.exists() and seen["autostart"] == 0
    assert "new code" in capsys.readouterr().out.lower()


def test_unreachable_server_is_explained(quick, monkeypatch, capsys):
    run, cfg_path, seen = quick
    import requests

    def down(url, code):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(ag, "pair_with_code", down)
    rc = run("--setup", "--server", "https://shop.example.com", "--code", "PQ-3-X")
    assert rc == 1 and not cfg_path.exists()
    assert "internet" in capsys.readouterr().out.lower()


def test_autostart_uses_the_windowless_app_so_no_black_window_can_be_closed(monkeypatch, tmp_path):
    """Windows start-up must run PrintQAgentBackground.exe when it sits next to the app."""
    (tmp_path / "PrintQAgent.exe").write_bytes(b"x")
    (tmp_path / "PrintQAgentBackground.exe").write_bytes(b"x")
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.sys, "frozen", True, raising=False)
    monkeypatch.setattr(ag.sys, "executable", str(tmp_path / "PrintQAgent.exe"))
    ran = []

    class _Ok:
        returncode = 0

    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or _Ok())
    ag.install_autostart()
    assert "PrintQAgentBackground.exe" in ran[0][-1]


def test_autostart_falls_back_to_the_normal_app_when_there_is_no_windowless_one(monkeypatch, tmp_path):
    (tmp_path / "PrintQAgent.exe").write_bytes(b"x")
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.sys, "frozen", True, raising=False)
    monkeypatch.setattr(ag.sys, "executable", str(tmp_path / "PrintQAgent.exe"))
    ran = []

    class _Ok:
        returncode = 0

    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or _Ok())
    ag.install_autostart()
    assert ran[0][-1].strip('"').endswith("PrintQAgent.exe")
