"""Ops scripts: .env loading, alert delivery without exported variables, cron install, VPS setup.

These run the real bash scripts against stub `docker`/`curl`/`crontab` binaries, so no Docker,
network or cron is needed. Skipped automatically where bash is unavailable.
"""
import os
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="Linux server scripts: run on Linux, WSL or CI (Windows bash cannot run them)",
)


def _stub(dirpath: Path, name: str, body: str) -> None:
    f = dirpath / name
    f.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


@pytest.fixture()
def sandbox(tmp_path):
    """A copy of the repo's scripts + a stub PATH. Returns (root, env, log_path)."""
    root = tmp_path / "printq"
    (root / "scripts").mkdir(parents=True)
    for name in ("lib_env.sh", "backup.sh", "restore_test.sh", "install_cron.sh", "upgrade.sh"):
        shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
    shutil.copy(REPO / "vps_setup.sh", root / "vps_setup.sh")
    shutil.copy(REPO / "docker-compose.yml", root / "docker-compose.yml")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "calls.log"
    cron = tmp_path / "crontab.txt"
    _stub(stubs, "docker", f"""
        echo "docker $*" >> "{log}"
        if [ -n "${{STUB_DOCKER_FAIL:-}}" ]; then exit 1; fi
        exit 0
    """)
    _stub(stubs, "curl", f"""
        echo "curl $*" >> "{log}"
        case "$*" in *ifconfig.me*) echo 203.0.113.9;; esac
        exit 0
    """)
    _stub(stubs, "crontab", f"""
        if [ "$1" = "-l" ]; then [ -f "{cron}" ] && cat "{cron}"; exit 0; fi
        cp "$1" "{cron}"
    """)
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM", "ALERT_WEBHOOK", "ADMIN_", "DOMAIN", "OFFSITE"))}
    env = {**base, "PATH": f"{stubs}:{base['PATH']}", "HOME": str(tmp_path)}
    return root, env, log, cron


def _run(cmd, cwd, env, **kw):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=60, **kw)


def test_compose_passes_alert_and_admin_vars():
    cfg = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    for svc in ("api", "worker"):
        env = "\n".join(cfg["services"][svc]["environment"])
        for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ALERT_WEBHOOK_URL"):
            assert f"{var}=${{{var}:-}}" in env, f"{var} never reaches the {svc} container"
    mig = cfg["services"]["migrate"]
    assert "seed.py" in str(mig["command"]), "nothing creates the first admin on a fresh server"
    menv = "\n".join(mig["environment"])
    assert "ADMIN_EMAIL=" in menv and "ADMIN_PASSWORD=" in menv


def test_load_dotenv_is_safe_and_does_not_override(sandbox):
    root, env, _, _ = sandbox
    (root / ".env").write_bytes(
        b"# comment\r\nPLAIN=abc\r\nSPACES=hello world & more $HOME\r\nQUOTED=\"in quotes\"\r\n"
        b"export EXPORTED=1\r\nEVIL=$(touch pwned.txt)\r\nALREADY=from-file\r\nnot a pair\r\n"
    )
    probe = ('source ./scripts/lib_env.sh; load_dotenv ./.env; '
             'for v in PLAIN SPACES QUOTED EXPORTED EVIL ALREADY; do printf "%s=%s\\n" "$v" "${!v}"; done')
    r = _run(["bash", "-c", probe], root, {**env, "ALREADY": "from-shell"})
    out = dict(line.split("=", 1) for line in r.stdout.splitlines())
    assert out["PLAIN"] == "abc" and out["QUOTED"] == "in quotes" and out["EXPORTED"] == "1"
    assert out["SPACES"] == "hello world & more $HOME", "value must stay literal"
    assert out["EVIL"] == "$(touch pwned.txt)" and not (root / "pwned.txt").exists(), "must never execute .env content"
    assert out["ALREADY"] == "from-shell", "exported variables must win over the file"


def test_backup_failure_alert_works_with_no_exported_variables(sandbox):
    root, env, log, _ = sandbox
    (root / ".env").write_text("TELEGRAM_BOT_TOKEN=111:secret\nTELEGRAM_CHAT_ID=42\nALERT_WEBHOOK_URL=https://hook.example/x\n")
    r = _run(["bash", str(root / "scripts" / "backup.sh")], "/", {**env, "STUB_DOCKER_FAIL": "1"})  # cron-like: wrong cwd, no env
    assert r.returncode == 1
    calls = log.read_text()
    assert "api.telegram.org/bot111:secret/sendMessage" in calls, calls
    assert "hook.example/x" in calls, calls
    assert "backup FAILED" in r.stderr


def test_database_backups_are_private_to_the_server_owner(sandbox):
    """Backups hold password hashes, shop keys and customer phone numbers: nobody else on the machine may read them."""
    root, env, _, _ = sandbox
    (root / ".env").write_text("")
    (root / "backups").mkdir()
    (root / "backups" / "printq_old.sql.gz").write_text("old")   # a backup made by an earlier version of the script
    (root / "backups" / "printq_old.sql.gz").chmod(0o644)
    (root / "backups").chmod(0o755)
    previous = os.umask(0o022)
    try:
        r = _run(["bash", str(root / "scripts" / "backup.sh")], root, env)
    finally:
        os.umask(previous)
    assert r.returncode == 0, r.stderr
    folder = root / "backups"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    files = sorted(folder.glob("printq_*"))
    assert len(files) >= 3, files
    assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files), [(f.name, oct(f.stat().st_mode)) for f in files]


def test_restore_test_alerts_when_no_backup_exists(sandbox):
    root, env, log, _ = sandbox
    (root / ".env").write_text("TELEGRAM_BOT_TOKEN=111:secret\nTELEGRAM_CHAT_ID=42\n")
    r = _run(["bash", str(root / "scripts" / "restore_test.sh")], "/", env)
    assert r.returncode == 1
    assert "api.telegram.org/bot111:secret" in log.read_text(), "silent failure: nobody would know backups stopped"


def test_install_cron_is_idempotent_and_removable(sandbox):
    root, env, _, cron = sandbox
    for _ in range(2):
        r = _run(["bash", str(root / "scripts" / "install_cron.sh")], root, env)
        assert r.returncode == 0, r.stderr
    lines = [l for l in cron.read_text().splitlines() if "printq-managed" in l]
    assert len(lines) == 2 and "backup.sh" in lines[0] and "restore_test.sh" in lines[1]
    assert str(root) in lines[0], "cron must cd into the install folder"
    r = _run(["bash", str(root / "scripts" / "install_cron.sh"), "--remove"], root, env)
    assert r.returncode == 0 and "printq-managed" not in cron.read_text()


def test_vps_setup_first_run_creates_working_env_and_prints_login_once(sandbox):
    root, env, log, cron = sandbox
    e = {**env, "DOMAIN": "print.test.in", "ADMIN_EMAIL": "owner@test.in", "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42"}
    r = _run(["bash", str(root / "vps_setup.sh")], root, e, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    envfile = (root / ".env").read_text()
    kv = dict(l.split("=", 1) for l in envfile.splitlines() if "=" in l)
    assert kv["ADMIN_EMAIL"] == "owner@test.in" and kv["ENABLE_SEED"] == "false"
    assert kv["BASE_URL"] == "https://print.test.in" and kv["SITE_ADDRESS"] == "print.test.in"
    assert len(kv["SECRET_KEY"]) == 64 and len(kv["POSTGRES_PASSWORD"]) == 32 and len(kv["ADMIN_PASSWORD"]) >= 16
    assert oct((root / ".env").stat().st_mode & 0o777) == "0o600"
    assert f"Password   : {kv['ADMIN_PASSWORD']}" in r.stdout
    assert "admin@printq.local" not in r.stdout and "admin123" not in r.stdout, "stale demo credentials"
    assert "docker compose up -d --build" in log.read_text()
    assert cron.read_text().count("printq-managed") == 2
    assert "Phone alerts: ON" in r.stdout
    # second run: nothing regenerated, password not printed again
    r2 = _run(["bash", str(root / "vps_setup.sh")], root, e, stdin=subprocess.DEVNULL)
    assert r2.returncode == 0 and (root / ".env").read_text() == envfile
    assert kv["ADMIN_PASSWORD"] not in r2.stdout
    assert cron.read_text().count("printq-managed") == 2


def test_vps_setup_requires_an_admin_email_when_unattended(sandbox):
    root, env, _, _ = sandbox
    r = _run(["bash", str(root / "vps_setup.sh")], root, {**env, "DOMAIN": "print.test.in"}, stdin=subprocess.DEVNULL)
    assert r.returncode != 0 and "ADMIN_EMAIL" in r.stdout
    assert not (root / ".env").exists() or "ADMIN_EMAIL=owner" not in (root / ".env").read_text()


def test_upgrade_stays_on_the_branch_the_server_is_on(sandbox):
    """With no argument, upgrade.sh must update the current branch, never jump to an old default."""
    root, env, log, _ = sandbox
    (root / ".env").write_text("POSTGRES_PASSWORD=x\n")
    _stub(Path(env["PATH"].split(":")[0]), "git", f"""
        echo "git $*" >> "{log}"
        if [ "$1" = "rev-parse" ]; then echo multi-printer; fi
        exit 0
    """)
    r = _run(["bash", str(root / "scripts" / "upgrade.sh"), "--first-install"], root, env)
    assert r.returncode == 0, r.stderr + r.stdout
    calls = log.read_text()
    assert "git fetch origin multi-printer" in calls, calls
    assert "git checkout multi-printer" in calls, calls
    assert "slow-network" not in calls, calls
    # an explicit branch still wins
    log.write_text("")
    r = _run(["bash", str(root / "scripts" / "upgrade.sh"), "--first-install", "main"], root, env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "git checkout main" in log.read_text()


def test_server_scripts_are_executable_in_git():
    """A fresh Linux clone only gets the executable bit if git stores it; cron and docs run these directly."""
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs a git checkout")
    out = subprocess.run(["git", "ls-files", "-s", "vps_setup.sh", "scripts"], cwd=REPO,
                         capture_output=True, text=True, timeout=30).stdout
    modes = {line.split("\t")[1]: line.split()[0] for line in out.splitlines() if line.endswith(".sh")}
    assert modes, "no scripts found"
    bad = sorted(p for p, m in modes.items() if m != "100755")
    assert not bad, f"not executable in git (a fresh server clone cannot run them): {bad}"
