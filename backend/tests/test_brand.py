"""
The product is called Varna. Everything a shop owner, a customer or the admin can see says Varna, and so do the files of the shop PC
app and the guides. A few invisible names keep the old spelling on purpose (see AGENTS.md "Name").

Three sides:
- no "PrintQ" is left in the pages, alerts, messages, shop PC app files, build scripts and guides, except the few places listed below;
- the invisible names that must NOT change (saved-login keys, cookie, header value, repository address) are still there, so nobody
  renames them by accident and logs a shop out;
- an app installed before the rename is still understood: the server accepts the old file name, the new app removes the old start-up entry.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent

# Everything people can read or run, and the guides. AGENTS.md is left out: it explains the old name.
SCANNED = (
    "frontend/*.html", "frontend/*.js", "frontend/*.css",
    "backend/app/*.py", "backend/app/routers/*.py", "backend/worker.py",
    "agent/agent.py", "agent/README_SHOP_PC.txt", "agent/*.bat", "agent/config.example.ini",
    "scripts/*.sh", "vps_setup.sh", "*.bat", "Caddyfile", "docker-compose.yml", ".env.example",
    ".github/workflows/*.yml",
    "*.md", "docs/*.md",
    "tools/**/*.py",
)
NOT_SCANNED = ("AGENTS.md",)

# Allowed everywhere: the repository and the server folder (renaming them is the owner's own step), the folder on the developer's PC,
# an arbitrary firewall rule label, and the protocol value between the admin page and the server.
KEEP = [re.compile(p) for p in (
    r"charan-poddaturi/PrintQ", r"PrintQ\.git", r"~/PrintQ", r"cd PrintQ\b", r"C:\\dev\\PrintQ", r"in the PrintQ folder",
    r"name=\"PrintQ 8000\"",
    r"X-Requested-With['\"]?\s*:\s*['\"]PrintQ['\"]",
    r"!= \"PrintQ\"",
)]

# Old names that a few places keep so that an app installed before the rename still works.
LEGACY = {
    "agent/agent.py": [r"PrintQAgent"],                                            # the old start-up entry the new app removes
    "backend/app/agent_bundle.py": [r"PrintQ\.exe", r"called PrintQ before the rename"],  # an old release zip is still accepted
    "backend/app/config.py": [r"PrintQ-ShopPC\.zip"],                              # the old release asset, used until the new one is built
    "frontend/run-anyway.html": [r"shows as <b>PrintQ</b>"],                       # its name in Task Manager on an old install
    "frontend/dashboard.html": [r"Varna or PrintQ, End task"],
    "docs/RUNBOOK.md": [r"^6\. \*\*The app files are called.*$"],                   # explains the rename and the tolerance
}


def _files():
    seen = set()
    skip = {ROOT / n for n in NOT_SCANNED}
    for pattern in SCANNED:
        for p in sorted(ROOT.glob(pattern)):
            if p.is_file() and p not in seen and p not in skip and "node_modules" not in p.parts and ".venv" not in p.parts:
                seen.add(p)
                yield p


def _lines(path):
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def test_no_printq_is_left_where_people_or_the_shop_pc_can_see_it():
    left = []
    for path in _files():
        rel = path.relative_to(ROOT).as_posix()
        allowed = [re.compile(p) for p in LEGACY.get(rel, [])]
        for n, line in enumerate(_lines(path), 1):
            rest = line
            for keep in KEEP + allowed:
                rest = keep.sub("", rest)
            if "PrintQ" in rest:
                left.append(f"{rel}:{n}: {line.strip()[:110]}")
    assert not left, "The product is called Varna now. Still saying PrintQ:\n" + "\n".join(left[:40]) + (f"\n... and {len(left) - 40} more" if len(left) > 40 else "")


def test_no_shouted_printq_is_left_either():
    """The job ticket the shop PC prints for the staff used to say PRINTQ JOB TICKET. (Settings names such as PRINTQ_CONFIG stay.)"""
    left = []
    for path in _files():
        for n, line in enumerate(_lines(path), 1):
            if re.search(r"\bPRINTQ\b", line):
                left.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:110]}")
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


def test_names_nobody_sees_but_saved_logins_and_the_server_depend_on_did_not_change():
    must_exist = {
        "backend/app/auth.py": ['!= "PrintQ"'],                                    # header check for the admin pages
        "frontend/admin.js": ["'X-Requested-With': 'PrintQ'"],                   # ... and what the admin page sends
    }
    for rel, needles in must_exist.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{rel} must still contain {needle!r}: renaming it would lock the admin pages out"
    everything = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in list((ROOT / "frontend").glob("*.html")) + list((ROOT / "frontend").glob("*.js")) + list((ROOT / "backend/app").rglob("*.py")))
    for key in ("printq_jwt", "printq_dash_outbox", "printq_shop_slug", "printq_admin_session"):
        assert key in everything, f"{key} (a saved login or offline queue) must keep its name, or people are logged out and unsent changes are lost"
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "postgresql+psycopg2://printq:" in compose, "the database user and name stay printq: renaming them orphans the data"
