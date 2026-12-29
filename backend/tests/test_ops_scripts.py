"""Ops scripts: .env loading, alert delivery without exported variables, cron install, VPS setup,
encrypted backups (audit H5) and the restore drill.

These run the real bash scripts against stub `docker`/`curl`/`crontab`/`rsync`/`rclone` binaries, so no
Docker, network or cron is needed. The encryption tests use the real `age` tool (Ubuntu: apt install age)
and are skipped where it is missing. Skipped automatically where bash is unavailable.
"""
import os
import re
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


FAKE_DUMP = (
    "-- PostgreSQL database dump\n"
    "CREATE TABLE public.shops (id integer, name text);\n"
    "COPY public.shops (id, name) FROM stdin;\n1\tAlpha Prints\n2\tBeta Copy\n\\.\n"
    "COPY public.jobs (id, customer_phone) FROM stdin;\n1\t9876500001-SECRET\n2\t9876500002-SECRET\n3\t9876500003-SECRET\n\\.\n"
    "COPY public.commission_ledger (id) FROM stdin;\n\\.\n"
    "COPY public.alembic_version (version_num) FROM stdin;\nc8d9e0f1a2b3\n\\.\n"
    "-- PostgreSQL database dump complete\n"
)
FAKE_ROWS = {"shops": 2, "jobs": 3, "commission_ledger": 0, "alembic_version": 1}

# `docker compose exec -T db <tool> ...` served by a tiny fake database: pg_dump prints FAKE_DUMP, psql keeps the
# SQL fed to it and answers COUNT(*) queries from that SQL, so a restore that loses rows is visible.
DOCKER_STUB = r'''
import os, re, sys, pathlib
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write("docker " + " ".join(args) + "\n")
if os.environ.get("STUB_DOCKER_FAIL"):
    sys.exit(1)
state = pathlib.Path(os.environ["STUB_STATE"])
rest = [a for a in args if a != "-T"]
if rest[:3] != ["compose", "exec", "db"]:
    sys.exit(0)
tool, rest = rest[3], rest[4:]
dump = (state / "live_dump.sql").read_text() if (state / "live_dump.sql").exists() else os.environ["STUB_DEFAULT_DUMP"]
if tool == "pg_dump":
    sys.stdout.write(dump)
elif tool == "psql":
    sql = rest[rest.index("-c") + 1] if "-c" in rest else None
    if sql is None:
        (state / "restored.sql").write_text(sys.stdin.read())
    elif "COUNT(*)" in sql:
        text = (state / "restored.sql").read_text()
        counts, cur = {}, None
        for line in text.splitlines():
            m = re.match(r"COPY public\.(\w+) ", line)
            if m:
                cur = m.group(1); counts[cur] = 0
            elif line == "\\." :
                cur = None
            elif cur:
                counts[cur] += 1
        drop, drop_table = int(os.environ.get("STUB_DROP_ROWS", "0")), os.environ.get("STUB_DROP_TABLE", "shops")
        for t in re.findall(r'FROM "public"\."(\w+)"', sql):
            print(f"{t}={max(counts.get(t, 0) - (drop if t == drop_table else 0), 0)}")
'''

# rsync / rclone: push copies files into STUB_OFFSITE_DIR, pull (`copyto` / a remote source) copies one back.
OFFSITE_STUB = r'''
import os, shutil, sys, pathlib
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(name + " " + " ".join(args) + "\n")
box = pathlib.Path(os.environ["STUB_OFFSITE_DIR"])
if os.environ.get("STUB_OFFSITE_FAIL"):
    sys.exit(1)
paths = [a for a in args if not a.startswith("-") and a not in ("copy", "copyto")]
if name == "rclone" and args[0] == "copyto":
    src = box / pathlib.PurePosixPath(args[1].split(":", 1)[1]).name
    if not src.exists():
        sys.exit(3)
    shutil.copy(src, args[2]); sys.exit(0)
if name == "rsync" and ":" in paths[0]:
    src = box / pathlib.PurePosixPath(paths[0].split(":", 1)[1]).name
    if not src.exists():
        sys.exit(23)
    shutil.copy(src, paths[-1]); sys.exit(0)
for p in paths[:-1]:
    shutil.copy(p, box / pathlib.Path(p).name)
'''


def _py_stub(dirpath: Path, name: str, body: str) -> None:
    f = dirpath / name
    f.write_text(f"#!{sys.executable}\n" + body)
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


@pytest.fixture()
def sandbox(tmp_path):
    """A copy of the repo's scripts + a stub PATH. Returns (root, env, log_path)."""
    root = tmp_path / "printq"
    (root / "scripts").mkdir(parents=True)
    for name in ("lib_env.sh", "backup.sh", "backup_key.sh", "restore_test.sh", "install_cron.sh", "upgrade.sh"):
        shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
    shutil.copy(REPO / "vps_setup.sh", root / "vps_setup.sh")
    shutil.copy(REPO / "docker-compose.yml", root / "docker-compose.yml")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "calls.log"
    cron = tmp_path / "crontab.txt"
    state = tmp_path / "state"
    state.mkdir()
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    _py_stub(stubs, "docker", DOCKER_STUB)
    _py_stub(stubs, "rsync", OFFSITE_STUB)
    _py_stub(stubs, "rclone", OFFSITE_STUB)
    _stub(stubs, "apt-get", f"""
        echo "apt-get $*" >> "{log}"
        exit 0
    """)
    _stub(stubs, "sudo", f"""
        echo "sudo $*" >> "{log}"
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
            if not k.startswith(("TELEGRAM", "ALERT_WEBHOOK", "ADMIN_", "DOMAIN", "OFFSITE", "BACKUP_", "STUB_"))}
    base["STUB_DEFAULT_DUMP"] = FAKE_DUMP
    env = {**base, "PATH": f"{stubs}:{base['PATH']}", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "STUB_STATE": str(state), "STUB_OFFSITE_DIR": str(offsite)}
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
    assert len(lines) == 3, lines
    assert "backup.sh" in lines[0] and lines[0].startswith("15 3 * * *")
    assert "restore_test.sh --check" in lines[1] and lines[1].startswith("0 4 * * *"), "daily freshness check"
    assert "restore_test.sh" in lines[2] and "--check" not in lines[2] and lines[2].split()[2:5] == ["1", "*", "*"], "monthly restore drill"
    assert all(str(root) in l for l in lines), "cron must cd into the install folder"
    r = _run(["bash", str(root / "scripts" / "install_cron.sh"), "--remove"], root, env)
    assert r.returncode == 0 and "printq-managed" not in cron.read_text()


def _run_in_terminal(cmd, cwd, env, rows=42, cols=120):
    """Run a command the way an owner does over SSH: with a real terminal attached (tests normally have none).
    bash looks at the terminal and overwrites its special variables LINES and COLUMNS with its size."""
    import fcntl
    import pty
    import struct
    import termios

    pid, fd = pty.fork()
    if pid == 0:                                              # child: this is the terminal's other end
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.chdir(cwd)
            os.execvpe(cmd[0], cmd, env)
        finally:
            os._exit(127)
    out = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), out.decode(errors="replace").replace("\r", "")


_CRON_FIELD = re.compile(r"^(\*|\d+)(/\d+)?(,\d+)*$")


def _assert_cron_accepts(text):
    """What cron's own parser insists on: every line is a comment, a NAME=value line, or five valid time fields and a command.
    (The stub crontab used by the tests copies the file without looking at it; the real one refused it: 'bad hour'.)"""
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", line):
            continue
        parts = line.split(None, 5)
        assert len(parts) == 6, f"line {n} is not 'minute hour day month weekday command': {line!r}"
        assert all(_CRON_FIELD.match(f) for f in parts[:5]), f"line {n} has a bad time field: {line!r}"


def test_install_cron_works_from_a_real_terminal_not_only_in_tests(sandbox):
    """The owner runs this over SSH, with a terminal. The three cron lines used to be kept in a variable called LINES: bash replaced
    it with the terminal's height, the crontab began with a line saying just '42', cron refused it ('bad hour') and the backups were
    never scheduled on the real server (and the upgrade only printed a warning)."""
    root, env, _, cron = sandbox
    code, out = _run_in_terminal(["bash", str(root / "scripts" / "install_cron.sh")], str(root), env)
    assert code == 0, out
    text = cron.read_text()
    _assert_cron_accepts(text)
    lines = [l for l in text.splitlines() if "printq-managed" in l]
    assert len(lines) == 3 and lines[0].startswith("15 3 * * *") and lines[1].startswith("0 4 * * *") and lines[2].startswith("45 3 1 * *"), text


def test_install_cron_prints_the_same_lines_with_or_without_a_terminal(sandbox):
    root, env, _, _ = sandbox
    plain = _run(["bash", str(root / "scripts" / "install_cron.sh"), "--print"], root, env).stdout
    code, out = _run_in_terminal(["bash", str(root / "scripts" / "install_cron.sh"), "--print"], str(root), env)
    assert code == 0 and out == plain, out


def test_upgrade_refreshes_the_backup_schedule_from_a_real_terminal(sandbox):
    root, env, log, cron = sandbox
    (root / ".env").write_text("POSTGRES_PASSWORD=x\n")
    _stub(Path(env["PATH"].split(":")[0]), "git", f"""
        echo "git $*" >> "{log}"
        if [ "$1" = "rev-parse" ]; then echo main; fi
        exit 0
    """)
    code, out = _run_in_terminal(["bash", str(root / "scripts" / "upgrade.sh"), "--first-install"], str(root), env)
    assert code == 0, out
    assert "could not refresh the backup schedule" not in out, out
    _assert_cron_accepts(cron.read_text())
    assert "printq-managed" in cron.read_text()


def test_no_script_uses_a_variable_name_that_bash_itself_changes():
    """LINES, COLUMNS, RANDOM, SECONDS, PWD ... are set by bash on its own; a script that keeps its own data in one gets surprises
    that only show up on the real server."""
    special = ("LINES", "COLUMNS", "RANDOM", "SECONDS", "LINENO", "PWD", "OLDPWD", "SHLVL", "UID", "EUID", "PPID", "HISTSIZE", "IFS")
    bad = []
    for path in list((REPO / "scripts").glob("*.sh")) + [REPO / "vps_setup.sh"]:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = re.match(r"^\s*(?:export\s+|local\s+|readonly\s+)?([A-Z_][A-Z0-9_]*)\+?=", line)
            if m and m.group(1) in special and not (m.group(1) == "IFS"):
                bad.append(f"{path.name}:{n}: {line.strip()[:80]}")
    assert not bad, "bash changes these names by itself:\n" + "\n".join(bad)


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
    assert "admin@printq.local" not in r.stdout and "admin@varna.local" not in r.stdout and "admin123" not in r.stdout, "stale demo credentials"
    assert "docker compose up -d --build" in log.read_text()
    assert cron.read_text().count("printq-managed") == 3
    assert "Phone alerts: ON" in r.stdout
    # second run: nothing regenerated, password not printed again
    r2 = _run(["bash", str(root / "vps_setup.sh")], root, e, stdin=subprocess.DEVNULL)
    assert r2.returncode == 0 and (root / ".env").read_text() == envfile
    assert kv["ADMIN_PASSWORD"] not in r2.stdout
    assert cron.read_text().count("printq-managed") == 3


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


# --------------------------------------------------------------------------------------------------
# Audit H5: encrypted backups, encrypted-only off-server copies, restore drill
# --------------------------------------------------------------------------------------------------
needs_age = pytest.mark.skipif(shutil.which("age") is None or shutil.which("age-keygen") is None,
                               reason="needs the age tool (Ubuntu/WSL: sudo apt install age)")
SECRET = "9876500001-SECRET"   # appears in FAKE_DUMP: must never be readable in a file on or off the server


def _keypair(tmp: Path, name="key"):
    ident = tmp / f"{name}.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)
    pub = re.search(r"public key: (age1\w+)", ident.read_text()).group(1)
    return pub, ident


def _setenv(root: Path, **kv):
    f = root / ".env"
    old = f.read_text() if f.exists() else ""
    f.write_text(old + "".join(f"{k}={v}\n" for k, v in kv.items()))


def _backup(root, env, **kw):
    return _run(["bash", str(root / "scripts" / "backup.sh")], root, env, **kw)


def _latest(root: Path, suffix=".age"):
    return sorted(p for p in (root / "backups").glob(f"printq_*.sql.gz{suffix}"))[-1]


def _all_bytes(*folders: Path) -> bytes:
    return b"".join(p.read_bytes() for d in folders for p in d.rglob("*") if p.is_file())


@needs_age
def test_backup_is_encrypted_and_no_readable_copy_stays_on_the_server(sandbox, tmp_path):
    root, env, _, _ = sandbox
    pub, ident = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub)
    r = _backup(root, env)
    assert r.returncode == 0, r.stderr
    files = sorted((root / "backups").glob("printq_*"))
    assert [f.name.split(".", 1)[1] for f in files] == ["sql.gz.age", "sql.gz.age.sha256"], files
    assert SECRET.encode() not in _all_bytes(root / "backups"), "plain text found in the backups folder"
    assert not list((root / "backups").glob("*.tmp")) and not list((root / "backups").glob("*.sql"))
    plain = subprocess.run(f"age -d -i {ident} {files[0]} | gunzip", shell=True, capture_output=True, text=True)
    assert plain.stdout == FAKE_DUMP, plain.stderr
    # the checksum file is portable: it verifies from inside the folder (as it would on an off-server copy)
    assert _run(["sha256sum", "-c", files[1].name], root / "backups", env).returncode == 0
    assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)


@needs_age
def test_only_encrypted_files_go_off_server(sandbox, tmp_path):
    root, env, log, _ = sandbox
    pub, ident = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub, OFFSITE_SSH_TARGET="backup@box.example:/srv/pq/", OFFSITE_RCLONE_TARGET="r2:pq/prod")
    r = _backup(root, env)
    assert r.returncode == 0, r.stderr
    sent = sorted(p.name for p in Path(env["STUB_OFFSITE_DIR"]).iterdir())
    name = _latest(root).name
    assert sent == [name, name + ".sha256"], sent
    assert SECRET.encode() not in _all_bytes(Path(env["STUB_OFFSITE_DIR"]))
    calls = log.read_text()
    assert "rsync" in calls and "rclone copy" in calls, "every configured target must receive the copy"
    got = Path(env["STUB_OFFSITE_DIR"]) / name
    assert subprocess.run(f"age -d -i {ident} {got} | gunzip", shell=True, capture_output=True, text=True).stdout == FAKE_DUMP


def test_nothing_goes_off_server_without_an_encryption_key(sandbox):
    root, env, log, _ = sandbox
    _setenv(root, OFFSITE_SSH_TARGET="backup@box.example:/srv/pq/", TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    r = _backup(root, env)
    assert r.returncode == 1
    assert "backup_key.sh" in r.stderr and "never sent off this server unencrypted" in r.stderr
    assert not list(Path(env["STUB_OFFSITE_DIR"]).iterdir())
    assert "rsync" not in log.read_text()
    assert "sendDocument" not in log.read_text()


def test_backup_without_a_key_still_works_locally_but_warns_loudly(sandbox):
    root, env, log, _ = sandbox
    _setenv(root, TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    r = _backup(root, env)
    assert r.returncode == 0, r.stderr   # an unencrypted local backup beats no backup (and must not block upgrades)
    assert (_latest(root, "")).name.endswith(".sql.gz")
    assert "NOT encrypted" in r.stderr and "backup_key.sh" in r.stderr
    assert "api.telegram.org/bot111:secret/sendMessage" in log.read_text(), "the warning must reach the owner's phone"


@needs_age
def test_a_broken_key_setting_fails_instead_of_silently_writing_plain_text(sandbox):
    root, env, _, _ = sandbox
    _setenv(root, BACKUP_AGE_RECIPIENT="age1notarealkey")
    r = _backup(root, env)
    assert r.returncode == 1 and "BACKUP_AGE_RECIPIENT" in r.stderr
    assert not list((root / "backups").glob("printq_*"))


def _env_without_age(env, tmp_path):
    """The stub PATH plus the basic tools only, so `age` / `age-keygen` cannot be found."""
    bin_dir = tmp_path / "nobin"
    bin_dir.mkdir()
    for tool in ("bash", "gzip", "gunzip", "date", "mkdir", "chmod", "ls", "find", "rm", "cat", "dirname", "stat", "head", "tail",
                 "sha256sum", "basename", "sed", "awk", "mv", "tr", "mktemp", "grep", "cut", "id", "wc", "touch", "sort"):
        found = shutil.which(tool)
        if found and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(found)
    return {**env, "PATH": f"{env['PATH'].split(':')[0]}:{bin_dir}"}


def test_a_missing_age_tool_fails_instead_of_silently_writing_plain_text(sandbox, tmp_path):
    root, env, _, _ = sandbox
    _setenv(root, BACKUP_AGE_RECIPIENT="age1" + "q" * 58)
    r = _run(["bash", str(root / "scripts" / "backup.sh")], root, _env_without_age(env, tmp_path))
    assert r.returncode == 1 and "age" in r.stderr and "install" in r.stderr
    assert not list((root / "backups").glob("printq_*.sql.gz"))


@needs_age
def test_old_plain_text_backups_get_encrypted_once_a_key_exists(sandbox, tmp_path):
    root, env, _, _ = sandbox
    pub, ident = _keypair(tmp_path)
    folder = root / "backups"
    folder.mkdir()
    old = folder / "printq_20201201T031500Z.sql.gz"
    old.write_bytes(subprocess.run("gzip -9", shell=True, input=FAKE_DUMP.encode(), capture_output=True).stdout)
    (folder / (old.name + ".sha256")).write_text("deadbeef  ./backups/old\n")
    _setenv(root, BACKUP_AGE_RECIPIENT=pub)
    r = _backup(root, env)
    assert r.returncode == 0, r.stderr
    assert not old.exists() and not (folder / (old.name + ".sha256")).exists(), "the plain copy and its checksum are removed"
    enc = folder / (old.name + ".age")
    assert subprocess.run(f"age -d -i {ident} {enc} | gunzip", shell=True, capture_output=True, text=True).stdout == FAKE_DUMP
    assert _run(["sha256sum", "-c", enc.name + ".sha256"], folder, env).returncode == 0
    assert SECRET.encode() not in _all_bytes(folder)


@needs_age
def test_telegram_copy_sends_only_the_encrypted_file(sandbox, tmp_path):
    root, env, log, _ = sandbox
    pub, _ = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub, OFFSITE_TELEGRAM=1, TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    r = _backup(root, env)
    assert r.returncode == 0, r.stderr
    sends = [l for l in log.read_text().splitlines() if "sendDocument" in l]
    assert len(sends) == 1, sends
    assert f"document=@./backups/{_latest(root).name} " in sends[0] and "chat_id=42" in sends[0]
    assert ".sql.gz " not in sends[0] and not sends[0].rstrip().endswith(".sql.gz")
    # too big for Telegram: say so, never silently skip
    log.write_text("")
    r = _backup(root, {**env, "TELEGRAM_MAX_FILE_BYTES": "10"})
    assert r.returncode == 1 and "too big" in r.stderr
    assert "sendDocument" not in log.read_text()


@needs_age
def test_key_setup_prints_the_private_key_once_and_keeps_none_on_the_server(sandbox, tmp_path):
    root, env, log, _ = sandbox
    _setenv(root, POSTGRES_PASSWORD="pw", TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    before = (root / ".env").read_text()
    r = _run(["bash", str(root / "scripts" / "backup_key.sh")], root, env, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    envtext = (root / ".env").read_text()
    assert envtext.startswith(before), "existing .env lines must stay untouched"
    kv = dict(l.split("=", 1) for l in envtext.splitlines() if "=" in l)
    assert re.fullmatch(r"age1[a-z0-9]{58}", kv["BACKUP_AGE_RECIPIENT"])
    assert kv["OFFSITE_TELEGRAM"] == "1", "Telegram is already set up: use it as the free off-server copy"
    assert stat.S_IMODE((root / ".env").stat().st_mode) == 0o600
    secret = re.findall(r"AGE-SECRET-KEY-[A-Z0-9]+", r.stdout)
    assert len(secret) == 1, "the private key is shown exactly once"
    assert "AGE-SECRET-KEY" not in _all_bytes(root).decode(errors="ignore"), "no private key may stay on the server"
    assert not log.exists() or "apt-get" not in log.read_text(), "age is already installed: nothing to install"
    # the shown key really decrypts what the stored public key encrypts
    ident = tmp_path / "shown.txt"
    ident.write_text(secret[0] + "\n")
    enc = subprocess.run(["age", "-r", kv["BACKUP_AGE_RECIPIENT"]], input=b"hello", capture_output=True).stdout
    assert subprocess.run(["age", "-d", "-i", str(ident)], input=enc, capture_output=True).stdout == b"hello"
    # second run: never replaces the key (older backups would become unreadable) and prints nothing secret
    r2 = _run(["bash", str(root / "scripts" / "backup_key.sh")], root, env, stdin=subprocess.DEVNULL)
    assert r2.returncode == 0 and (root / ".env").read_text() == envtext
    assert "AGE-SECRET-KEY" not in r2.stdout and "already" in r2.stdout.lower()


@needs_age
def test_key_setup_creates_the_env_file_and_does_not_invent_telegram(sandbox):
    root, env, _, _ = sandbox
    r = _run(["bash", str(root / "scripts" / "backup_key.sh")], root, env, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    assert "BACKUP_AGE_RECIPIENT=age1" in (root / ".env").read_text()
    assert stat.S_IMODE((root / ".env").stat().st_mode) == 0o600
    assert "OFFSITE_TELEGRAM" not in (root / ".env").read_text(), "no Telegram set up: nothing to default to"
    assert "no off-server copy" in r.stdout.lower(), "say plainly that the backups still only live on this server"


def test_key_setup_tries_to_install_age_and_stops_cleanly_when_that_fails(sandbox, tmp_path):
    root, env, log, _ = sandbox
    r = _run(["bash", str(root / "scripts" / "backup_key.sh")], root, _env_without_age(env, tmp_path), stdin=subprocess.DEVNULL)
    assert r.returncode == 1 and "apt-get install -y age" in r.stderr
    assert "apt-get install -y age" in log.read_text(), "must try to install it first"
    assert not (root / ".env").exists() or "BACKUP_AGE_RECIPIENT" not in (root / ".env").read_text()


def _drill(root, env, *args):
    return _run(["bash", str(root / "scripts" / "restore_test.sh"), *args], root, env)


def _drill_log(root: Path) -> str:
    f = root / "backups" / "restore_drill.log"
    return f.read_text() if f.exists() else ""


def _drops(log: Path) -> int:
    return log.read_text().count("DROP DATABASE")


@needs_age
def test_drill_without_the_key_proves_the_restore_path_and_keeps_a_record(sandbox, tmp_path):
    root, env, log, _ = sandbox
    pub, _ = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub, TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    assert _backup(root, env).returncode == 0
    log.write_text("")
    r = _drill(root, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PASSED" in r.stdout and "mode=pipeline" in r.stdout
    line = _drill_log(root).strip().splitlines()[-1]
    assert " PASS " in line and "mode=pipeline" in line and "tables=4" in line and "rows=6" in line and "printq_" in line
    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", line)
    assert stat.S_IMODE((root / "backups" / "restore_drill.log").stat().st_mode) == 0o600
    assert "sendMessage" in log.read_text() and "PASSED" in log.read_text(), "a monthly 'all good' note: silence must mean something is wrong"
    assert _drops(log) == 2, "empty scratch database created and removed again"
    assert not [p for p in (root / "backups").iterdir() if p.name.startswith(".")], "no scratch plain-text dump may be left behind"
    assert SECRET.encode() not in _all_bytes(root / "backups").replace(b"restore_drill", b"")


@needs_age
def test_drill_with_the_key_restores_the_real_backup(sandbox, tmp_path):
    root, env, log, _ = sandbox
    pub, ident = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub)
    assert _backup(root, env).returncode == 0
    r = _drill(root, env, "--key", str(ident))
    assert r.returncode == 0, r.stdout + r.stderr
    line = _drill_log(root).strip().splitlines()[-1]
    assert " PASS " in line and "mode=full" in line and _latest(root).name in line and "rows=6" in line
    # the key can also be pasted in instead of copied to the server
    r = _run(["bash", str(root / "scripts" / "restore_test.sh"), "--key", "-"], root, env, input=ident.read_text())
    assert r.returncode == 0, r.stdout + r.stderr
    # a wrong key is a failure, not a pass
    _, wrong = _keypair(tmp_path, "wrong")
    r = _drill(root, env, "--key", str(wrong))
    assert r.returncode == 1 and "FAIL" in _drill_log(root).splitlines()[-1]
    assert "decrypt" in r.stderr.lower()
    assert not [p for p in (root / "backups").iterdir() if p.name.startswith(".")]


def test_drill_restores_a_plain_text_backup_without_any_key(sandbox):
    root, env, _, _ = sandbox
    assert _backup(root, env).returncode == 0
    r = _drill(root, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "mode=full" in _drill_log(root), "a plain backup can be restored for real, no key needed"


def test_drill_fails_loudly_when_the_restore_loses_rows(sandbox):
    root, env, log, _ = sandbox
    _setenv(root, TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    assert _backup(root, env).returncode == 0
    log.write_text("")
    r = _drill(root, {**env, "STUB_DROP_ROWS": "1"})
    assert r.returncode == 1
    assert "shops" in r.stderr and "FAILED" in r.stderr
    assert " FAIL " in _drill_log(root).splitlines()[-1]
    assert "api.telegram.org/bot111:secret/sendMessage" in log.read_text()
    assert _drops(log) == 2, "the scratch database is removed even when the drill fails"


def test_drill_fails_when_a_critical_table_is_missing_from_the_dump(sandbox):
    root, env, _, _ = sandbox
    state = Path(env["STUB_STATE"])
    (state / "live_dump.sql").write_text(FAKE_DUMP.replace("COPY public.commission_ledger (id) FROM stdin;\n\\.\n", ""))
    assert _backup(root, env).returncode == 0
    r = _drill(root, env)
    assert r.returncode == 1 and "commission_ledger" in r.stderr


def test_drill_does_not_restore_a_dump_with_no_tables(sandbox):
    root, env, _, _ = sandbox
    (Path(env["STUB_STATE"]) / "live_dump.sql").write_text("-- empty\n")
    assert _backup(root, env).returncode == 0
    r = _drill(root, env)
    assert r.returncode == 1 and "no tables" in r.stderr


def _age_files(root: Path, suffix_hours_ago_stamp: str):
    """Rename the newest backup (and its checksum) to an older timestamp."""
    folder = root / "backups"
    for f in list(folder.glob("printq_*")):
        f.rename(folder / re.sub(r"printq_\d{8}T\d{6}Z", f"printq_{suffix_hours_ago_stamp}", f.name))


def test_check_flags_a_backup_that_stopped_running(sandbox):
    root, env, log, _ = sandbox
    _setenv(root, TELEGRAM_BOT_TOKEN="111:secret", TELEGRAM_CHAT_ID="42")
    assert _backup(root, env).returncode == 0
    r = _drill(root, env, "--check")
    assert r.returncode == 0, r.stdout + r.stderr
    log.write_text("")
    _age_files(root, "20200101T031500Z")
    r = _drill(root, env, "--check")
    assert r.returncode == 1 and "old" in r.stderr and "daily backup" in r.stderr
    assert "sendMessage" in log.read_text()
    assert not _drops(log), "--check never touches the database"


def test_check_flags_a_damaged_backup(sandbox):
    root, env, _, _ = sandbox
    assert _backup(root, env).returncode == 0
    with open(_latest(root, ""), "ab") as f:
        f.write(b"x")
    r = _drill(root, env, "--check")
    assert r.returncode == 1 and "checksum" in r.stderr.lower()


@needs_age
def test_check_flags_a_backup_that_is_not_really_encrypted(sandbox, tmp_path):
    root, env, _, _ = sandbox
    pub, _ = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub)
    assert _backup(root, env).returncode == 0
    enc = _latest(root)
    enc.write_bytes(b"\x1f\x8b plain gzip pretending to be encrypted")
    sha = enc.with_name(enc.name + ".sha256")
    sha.write_text(_run(["sha256sum", enc.name], root / "backups", env).stdout)
    r = _drill(root, env, "--check")
    assert r.returncode == 1 and "encrypt" in r.stderr.lower()


@needs_age
def test_check_compares_the_off_server_copy(sandbox, tmp_path):
    root, env, _, _ = sandbox
    pub, _ = _keypair(tmp_path)
    _setenv(root, BACKUP_AGE_RECIPIENT=pub, OFFSITE_RCLONE_TARGET="r2:pq/prod")
    assert _backup(root, env).returncode == 0
    r = _drill(root, env, "--check")
    assert r.returncode == 0 and "off-server" in r.stdout.lower(), r.stdout + r.stderr
    box = Path(env["STUB_OFFSITE_DIR"]) / _latest(root).name
    box.write_bytes(box.read_bytes() + b"x")   # damaged copy
    r = _drill(root, env, "--check")
    assert r.returncode == 1 and "off-server" in r.stderr.lower() and "match" in r.stderr
    box.unlink()                                 # copy never arrived
    r = _drill(root, env, "--check")
    assert r.returncode == 1 and "off-server" in r.stderr.lower()


def test_upgrade_refreshes_the_schedule_and_reminds_about_the_key(sandbox):
    root, env, log, cron = sandbox
    (root / ".env").write_text("POSTGRES_PASSWORD=x\n")
    _stub(Path(env["PATH"].split(":")[0]), "git", f"""
        if [ "$1" = "rev-parse" ]; then echo multi-printer; fi
        exit 0
    """)
    r = _run(["bash", str(root / "scripts" / "upgrade.sh"), "--first-install"], root, env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert cron.read_text().count("printq-managed") == 3, "new schedule must reach servers installed before H5"
    assert "backup_key.sh" in r.stdout, "tell the owner once that backups are not encrypted yet"
    (root / ".env").write_text("POSTGRES_PASSWORD=x\nBACKUP_AGE_RECIPIENT=age1" + "q" * 58 + "\n")
    r = _run(["bash", str(root / "scripts" / "upgrade.sh"), "--first-install"], root, env)
    assert "backup_key.sh" not in r.stdout


@needs_age
def test_vps_setup_creates_the_backup_key_and_shows_it_once(sandbox):
    root, env, _, _ = sandbox
    e = {**env, "DOMAIN": "print.test.in", "ADMIN_EMAIL": "owner@test.in"}
    r = _run(["bash", str(root / "vps_setup.sh")], root, e, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(re.findall(r"AGE-SECRET-KEY-[A-Z0-9]+", r.stdout)) == 1
    assert "BACKUP_AGE_RECIPIENT=age1" in (root / ".env").read_text()
    assert "AGE-SECRET-KEY" not in _all_bytes(root).decode(errors="ignore")
    r2 = _run(["bash", str(root / "vps_setup.sh")], root, e, stdin=subprocess.DEVNULL)
    assert r2.returncode == 0 and "AGE-SECRET-KEY" not in r2.stdout
