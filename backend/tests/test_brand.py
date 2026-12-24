"""
The product is called Varna. Everything a shop owner, a customer or the admin can see says Varna, and nothing that an installed
shop PC or a saved login depends on was renamed.

Two sides:
- no visible "PrintQ" is left in the pages, the alerts, the messages of the shop PC app and the shop-facing guides;
- the internal names that must NOT change (file names of the shop PC app, its start-up entry, saved-login keys, cookie and header
  values, the GitHub repository) are still there, so nobody renames them by accident and logs a shop out or leaves a PC unpaired.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent

# What people can see. Developer notes (AGENTS.md, RUNBOOK, specs, tests) keep the old name on purpose: see AGENTS.md.
SCANNED = (
    "frontend/*.html", "frontend/*.js", "frontend/*.css",
    "backend/app/*.py", "backend/app/routers/*.py", "backend/worker.py",
    "agent/agent.py", "agent/README_SHOP_PC.txt",
    "scripts/*.sh", "vps_setup.sh",
    "README.md", "docs/PAIRING_CHECKLIST.md", "docs/PILOT.md",
)

# Names that the shop PC app, the build and the server still use, and phrases that name those files for the person using them.
KEEP = [re.compile(p) for p in (
    r"PrintQ\.exe", r"PrintQ-debug", r"PrintQ-ShopPC", r"PrintQAgent",          # app file names, its folder, its start-up entry
    r"charan-poddaturi/PrintQ", r"PrintQ\.git", r"~/PrintQ", r"cd PrintQ\b",       # the GitHub repository and the server folder
    r"X-Requested-With['\"]?\s*:\s*['\"]PrintQ['\"]",                              # protocol value between the pages and the server
    r"!= \"PrintQ\"",
    r"[Dd]ouble-click\s+(?:<b>|`|\*\*)?PrintQ(?:</b>|`|\*\*)?",                    # the file the owner double-clicks is still called PrintQ
    r"click <b>PrintQ</b> in the list", r"Ctrl\+Shift\+Esc, PrintQ, End task",         # its name in Task Manager
)]


def _files():
    seen = set()
    for pattern in SCANNED:
        for p in sorted(ROOT.glob(pattern)):
            if p.is_file() and p not in seen:
                seen.add(p)
                yield p


def test_no_visible_printq_is_left():
    left = []
    for path in _files():
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            rest = line
            for keep in KEEP:
                rest = keep.sub("", rest)
            if "PrintQ" in rest:
                left.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:110]}")
    assert not left, "The product is called Varna now. Still saying PrintQ:\n" + "\n".join(left[:40]) + (f"\n... and {len(left) - 40} more" if len(left) > 40 else "")


def test_no_shouted_printq_is_left_either():
    """The job ticket the shop PC prints for the staff used to say PRINTQ JOB TICKET. (Settings names such as PRINTQ_CONFIG stay.)"""
    left = []
    for path in _files():
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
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


def test_names_that_installed_shop_pcs_and_saved_logins_depend_on_did_not_change():
    from app import agent_bundle
    assert agent_bundle.APP_EXE == "PrintQ.exe", "the server finds the app inside the release zip by this name; the release is built under it"
    must_exist = {
        "backend/app/auth.py": ['!= "PrintQ"'],                                    # header check for the admin pages
        "frontend/admin.js": ["'X-Requested-With': 'PrintQ'"],                   # ... and what the admin page sends
        "agent/agent.py": ['"PrintQAgent"', 'with_name("PrintQ.exe")'],           # the start-up entry of every paired shop PC
        "backend/app/config.py": ["releases/latest/download/PrintQ-ShopPC.zip"],  # where the server fetches the app from
        ".github/workflows/shop-pc-app.yml": ["--name PrintQ ", "PrintQ-ShopPC.zip"],
    }
    for rel, needles in must_exist.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{rel} must still contain {needle!r}: renaming it would break installed shop PCs or the build"
    everything = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in list((ROOT / "frontend").glob("*.html")) + list((ROOT / "frontend").glob("*.js")) + list((ROOT / "backend/app").rglob("*.py")))
    for key in ("printq_jwt", "printq_dash_outbox", "printq_shop_slug", "printq_admin_session"):
        assert key in everything, f"{key} (a saved login or offline queue) must keep its name, or people are logged out and unsent changes are lost"
