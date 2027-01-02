"""The Windows app has no window of its own (Varna.exe is built with --noconsole). Every program it starts
(PowerShell to list printers, schtasks, SumatraPDF) would flash a black console box on the shop PC unless it is
told not to open one. These tests keep that from coming back."""
import ast
from pathlib import Path

import pytest

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag

CREATE_NO_WINDOW = 0x08000000


class _Done:
    returncode = 0
    stdout = "Microsoft Print to PDF\nHP LaserJet\n"
    stderr = ""


def test_on_windows_a_child_program_never_gets_a_console_window(monkeypatch):
    seen = []
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)) or _Done())
    ag._run(["schtasks", "/Query"], capture_output=True, timeout=5)
    cmd, kw = seen[0]
    assert cmd == ["schtasks", "/Query"]
    assert kw["creationflags"] & CREATE_NO_WINDOW
    assert kw["capture_output"] is True and kw["timeout"] == 5     # everything else is passed on untouched


def test_off_windows_nothing_extra_is_passed(monkeypatch):
    seen = []
    monkeypatch.setattr(ag, "IS_WINDOWS", False)
    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)) or _Done())
    ag._run(["lpstat", "-a"], capture_output=True)
    assert "creationflags" not in seen[0][1]        # the flag does not exist on Linux or macOS


def test_the_printer_scan_does_not_flash_a_window(monkeypatch):
    """The scan runs PowerShell every five minutes: the flashing black box a shop owner would see."""
    seen = []
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)) or _Done())
    names = ag._scan_printer_names()
    assert names == ["Microsoft Print to PDF", "HP LaserJet"]
    assert seen and seen[0][0][0] == "powershell"
    assert seen[0][1]["creationflags"] & CREATE_NO_WINDOW


def test_sumatra_printing_and_autostart_do_not_flash_a_window(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)) or _Done())
    ag._forget_autostart("VarnaAgent")
    ag.install_autostart()
    assert seen, "expected schtasks to be called"
    for cmd, kw in seen:
        assert kw.get("creationflags", 0) & CREATE_NO_WINDOW, f"{cmd[0]} would open a console window"


def _calls_that_start_programs():
    """Every place agent.py starts another program, found by reading the source (not by running it)."""
    tree = ast.parse(Path(ag.__file__).read_text(encoding="utf-8"))
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.Call):
            continue
        f = fn.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            name = f"{f.value.id}.{f.attr}"
            if name in ("subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
                        "subprocess.check_output", "os.system", "os.popen"):
                found.append((name, fn.lineno))
    return found


def test_no_part_of_the_app_starts_a_program_except_through_the_hidden_window_helper():
    calls = _calls_that_start_programs()
    # the only direct call allowed is the one inside the helper itself
    assert [c for c in calls if c[0] != "subprocess.run"] == [], calls
    assert len([c for c in calls if c[0] == "subprocess.run"]) == 1, (
        "start programs with _run(...), which hides the console window on Windows; found direct calls at lines "
        + ", ".join(str(n) for _, n in calls))
