"""
The product is called Varna. Nothing in the project may still say PrintQ unless the occurrence is listed below WITH ITS REASON.

Every tracked text file is scanned, case-insensitively. A leftover is allowed only when a rule in RULES covers it; each rule carries the
reason it stays. The same table is the "why is this still called printq?" answer (see DECISIONS.md), and `remaining_occurrences()` prints it.

The old spelling stays in four kinds of places, all of them invisible to customers and shop owners:
1. things that would break a running system if renamed: the Postgres database name and user, the backup file prefix, the cron marker,
   the push-key seed, the GitHub repository address, the server folder;
2. things that keep people signed in or an old install working for a while: the old cookie and header value, the old localStorage
   keys (copied to the new names once), the old environment variable names, the old shop PC app file names;
3. tests of 1 and 2;
4. history: the progress log, the runbook's notes, the handoff documents.
"""
import fnmatch
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
THIS = "backend/tests/test_brand.py"

TEXT_SUFFIXES = {".py", ".md", ".txt", ".html", ".js", ".css", ".yml", ".yaml", ".sh", ".bat", ".ini", ".toml", ".cfg", ".json", ".example", ".conf"}
TEXT_NAMES = {"Caddyfile", "Dockerfile", ".dockerignore", ".gitignore", ".env.example"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "uploads", "backups", "dist", "build"}

# Allowed in every file.
GLOBAL = [
    (r"charan-poddaturi/PrintQ", "the GitHub repository is still called PrintQ; renaming it is the owner's own step"),
    (r"PrintQ\.git", "the same repository address, as a clone URL"),
    (r"~/PrintQ", "the project folder on the live server (made by git clone); it keeps its name"),
    (r"cd PrintQ\b", "the folder a fresh git clone creates is named after the repository"),
    (r"C:\\dev\\PrintQ", "the owner's own folder on his PC"),
]

# (file pattern, regex, reason)
RULES = [
    ("backend/app/auth.py", r"printq_admin_session", "the admin cookie before the rename: a session that is still open (24 h) keeps working"),
    ("backend/app/auth.py", r'"PrintQ"', "the security header value an admin tab opened before the upgrade still sends"),
    ("backend/app/config.py", r"printq\.db", "a dev laptop that already has printq.db keeps using it (renaming would hide its data)"),
    ("backend/app/config.py", r"PrintQ-ShopPC\.zip", "the old release asset, used until the new one is built"),
    ("backend/app/agent_bundle.py", r"PrintQ\.exe", "an app release built before the rename is still accepted"),
    ("backend/app/agent_bundle.py", r"called PrintQ before the rename", "explains the line above"),
    ("backend/app/main.py", r"printq_strong_password", "the old default database password: the production guard refuses it"),
    ("backend/app/push.py", r"printq-web-push-v1", "seed of the push key pair: changing it silently cancels every customer's push subscription"),
    ("agent/agent.py", r"PRINTQ_CONFIG", "settings-file variable from before the rename; still honoured (VARNA_CONFIG wins)"),
    ("agent/agent.py", r"PrintQAgent", "the old start-up entry that the new app removes"),
    ("agent/test_*.py", r"PRINTQ_CONFIG", "tests of the old variable name"),
    ("agent/test_quick_setup.py", r"PrintQAgent|old_printq_entry", "tests that the old start-up entry is removed"),
    ("frontend/index.html", r"'printq_'", "copies saved drafts, orders and logins to their new names once"),
    ("frontend/dashboard.html", r"'printq_'", "copies saved drafts, orders and logins to their new names once"),
    ("frontend/admin.js", r"'printq_'", "copies the saved admin login to its new name once"),
    ("frontend/dashboard.html", r"Varna or PrintQ, End task", "an app installed before the rename shows as PrintQ in Task Manager"),
    ("frontend/run-anyway.html", r"shows as <b>PrintQ</b>", "same, for the step-by-step page"),
    ("docker-compose.yml", r"POSTGRES_DB=printq|POSTGRES_USER=printq|-U printq -d printq|psycopg2://printq:|@db:5432/printq",
     "the Postgres database and user are called printq on the live server; renaming them would orphan the data"),
    ("scripts/backup.sh", r"printq_|:-printq", "backup files are named printq_<time>...: older backups, the restore drill and the clean-up all match that name"),
    ("scripts/restore_test.sh", r"printq_|:-printq", "same: reads printq_<time> backups and the printq database"),
    ("scripts/install_cron.sh", r"printq-managed|PRINTQ_CRON_LOG", "the marker of the server's 3 cron lines (renaming would double-install them); old variable name still honoured"),
    ("docs/PILOT.md", r"printq_<time>", "the backup file prefix"),
    ("backend/tests/test_ops_scripts.py", r"(?i)printq", "tests of the server scripts, which keep those names"),
    ("backend/tests/test_agent_release.py", r"PrintQ[-.\w/]*", "tests that an app built before the rename is still accepted"),
    ("backend/tests/test_api.py", r"printq_strong_password|postgresql://printq:|/printq\"|printq_admin_session|\(\"PrintQ\", 404\)|\"printq\.local\"",
     "tests of the old password guard, the old cookie and header value, and that no demo login shows on the home page"),
    # History: these documents explain the rename and what it left alone.
    ("AGENTS.md", r"(?i)printq", "explains the old name"),
    ("docs/PROGRESS.md", r"(?i)printq", "a progress log written before the rename"),
    ("docs/RUNBOOK.md", r"(?i)printq", "the runbook's notes on the live server (database user, backup prefix, old domain) and the rename"),
    ("DECISIONS.md", r"(?i)printq", "lists every name that stays and why"),
    ("DEVELOPMENT_LOG.md", r"(?i)printq", "history"),
    ("PROJECT_CONTEXT.md", r"(?i)printq", "history"),
    ("DEPLOYMENT_AND_MIGRATION.md", r"(?i)printq", "the migration notes name the old identifiers"),
    ("AI_HANDOFF.md", r"(?i)printq", "handoff notes name the old identifiers"),
    ("TECHNICAL_ARCHITECTURE.md", r"(?i)printq", "names the retained identifiers"),
    ("NEXT_STEPS.md", r"(?i)printq", "names the retained identifiers"),
    ("CURRENT_TASK.md", r"(?i)printq", "names the retained identifiers"),
    (THIS, r"(?i)printq", "this file"),
]


def _tracked_files():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True, timeout=30).stdout.decode()
        names = [n for n in out.split("\0") if n]
        found = [ROOT / n for n in names]
        if found:
            return [p for p in found if p.is_file()]
    except Exception:
        pass
    return [p for p in ROOT.rglob("*") if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS)]


def _is_text(path):
    return path.suffix in TEXT_SUFFIXES or path.name in TEXT_NAMES


def remaining_occurrences():
    """[(file, line number, line, reasons or None)] - None means nothing explains it, which is a failure."""
    found = []
    for path in _tracked_files():
        if not _is_text(path):
            continue
        rel = path.relative_to(ROOT).as_posix()
        rules = [(re.compile(rx), why) for rx, why in GLOBAL] + [(re.compile(rx), why) for pat, rx, why in RULES if fnmatch.fnmatch(rel, pat)]
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "printq" not in line.lower():
                continue
            rest, reasons = line, []
            for rx, why in rules:
                new = rx.sub("", rest)
                if new != rest:
                    reasons.append(why)
                    rest = new
            found.append((rel, n, line.strip(), reasons if "printq" not in rest.lower() else None))
    return found


def test_nothing_still_says_printq_without_a_reason():
    unexplained = [f"{rel}:{n}: {line[:110]}" for rel, n, line, why in remaining_occurrences() if why is None]
    assert not unexplained, (
        "The product is called Varna now. Still saying PrintQ (rename it, or add a rule with its reason to RULES):\n"
        + "\n".join(unexplained[:40]) + (f"\n... and {len(unexplained) - 40} more" if len(unexplained) > 40 else "")
    )


def test_the_job_ticket_and_pages_never_shout_the_old_name():
    left = []
    for path in _tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if not _is_text(path) or rel in ("agent/agent.py", "agent/test_agent.py", "agent/test_pairing_on_first_start.py", "scripts/install_cron.sh", THIS) or rel.endswith(".md"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if re.search(r"\bPRINTQ\b", line):
                left.append(f"{rel}:{n}: {line.strip()[:110]}")
    assert not left, "Still shouting PRINTQ:\n" + "\n".join(left)


def test_every_page_has_a_varna_title_and_logo_letter():
    for name in ("index", "dashboard", "admin", "join", "portal", "run-anyway", "terms"):
        html = (ROOT / "frontend" / f"{name}.html").read_text(encoding="utf-8")
        title = re.search(r"<title>(.*?)</title>", html, re.S).group(1)
        assert "Varna" in title, f"{name}.html title is {title!r}"
        assert "<text x='32' y='43' font-size='32' text-anchor='middle' fill='white' font-family='sans-serif' font-weight='bold'>V</text>" in html, f"{name}.html favicon letter"
        assert not re.search(r'class="(?:mark|brand-mark|logo-mark)">P<', html), f"{name}.html still shows the letter P as its logo"


def test_the_api_and_the_downloaded_app_carry_the_new_name():
    from app.main import app
    assert app.title == "Varna API"
    assert 'filename=f"Varna-{name}.zip"' in (ROOT / "backend/app/routers/agent_app.py").read_text(encoding="utf-8")


def test_the_shop_pc_app_is_built_and_found_under_the_new_name():
    from app import agent_bundle
    from app.config import settings
    assert agent_bundle.APP_EXE == "Varna.exe"
    assert settings.AGENT_APP_ZIP_URL.endswith("/releases/latest/download/Varna-ShopPC.zip")
    workflow = (ROOT / ".github/workflows/shop-pc-app.yml").read_text(encoding="utf-8")
    for needle in ("--name Varna ", "--name Varna-debug", "Varna-ShopPC.zip", "Varna-ShopPC/Varna.exe"):
        assert needle in workflow, f"the build workflow must contain {needle!r}"
    agent = (ROOT / "agent/agent.py").read_text(encoding="utf-8")
    assert 'AUTOSTART_NAME = "VarnaAgent"' in agent and 'with_name("Varna.exe")' in agent
    for bat in ("build.bat", "setup.bat", "start.bat"):
        assert "VarnaAgent" in (ROOT / "agent" / bat).read_text(encoding="utf-8"), bat


def test_an_app_installed_before_the_rename_is_still_understood():
    """The old release zip is still accepted and the old start-up entry is still removed: no shop is left without a working app."""
    from app import agent_bundle
    from app.config import settings
    assert "PrintQ.exe" in agent_bundle.LEGACY_APP_EXES
    assert settings.AGENT_APP_ZIP_URL_LEGACY.endswith("/releases/latest/download/PrintQ-ShopPC.zip")
    agent = (ROOT / "agent/agent.py").read_text(encoding="utf-8")
    assert 'LEGACY_AUTOSTART_NAMES = ("PrintQAgent",)' in agent


def test_names_that_keep_the_old_spelling_are_still_there_so_nothing_breaks():
    """Renaming these by accident would orphan data, double-install cron lines, or cancel every push subscription."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "postgresql+psycopg2://printq:" in compose and "POSTGRES_DB=printq" in compose, "the database user and name stay printq: renaming them orphans the data"
    assert 'MARK="# printq-managed"' in (ROOT / "scripts/install_cron.sh").read_text(encoding="utf-8")
    assert 'OUT_FILE="${BACKUP_DIR}/printq_${STAMP}' in (ROOT / "scripts/backup.sh").read_text(encoding="utf-8")
    assert 'b"printq-web-push-v1"' in (ROOT / "backend/app/push.py").read_text(encoding="utf-8")


def test_saved_logins_and_drafts_move_to_the_new_names_and_old_sessions_keep_working():
    for rel in ("frontend/index.html", "frontend/dashboard.html", "frontend/admin.js"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "k.indexOf('printq_') === 0 ? 'varna_' + k.slice(7)" in text, f"{rel} must copy the old saved settings to the new names"
        assert ".removeItem(k)" in text, f"{rel}: the old key must be removed after the copy, or a signed-out login token stays behind"
    from app import auth
    assert auth.ADMIN_COOKIE_NAME == "varna_admin_session" and auth.LEGACY_ADMIN_COOKIE_NAME == "printq_admin_session"
    assert auth.CSRF_HEADER_VALUES == ("Varna", "PrintQ")
    dash = (ROOT / "frontend/dashboard.html").read_text(encoding="utf-8")
    for key in ("varna_jwt", "varna_dash_outbox", "varna_shop_slug"):
        assert key in dash, key
    assert "'X-Requested-With': 'Varna'" in (ROOT / "frontend/admin.js").read_text(encoding="utf-8")
