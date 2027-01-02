"""
The admin page is organised into six sections (Overview, Shops, Signups, Money, Riders, Account) with one menu,
instead of one long page of seven cards. These tests keep the structure honest: every control the page's script
looks up must still exist exactly once and sit in the section it belongs to, every shortcut must point at a real
section, and the two small rules that build the "needs your attention" list and the menu badges are checked by
running them (node), not by reading them.
"""
import json
import pathlib
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

FRONT = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"
HTML = (FRONT / "admin.html").read_text(encoding="utf-8")
JS = (FRONT / "admin.js").read_text(encoding="utf-8")

VIEWS = ["overview", "shops", "signups", "money", "riders", "account"]
VOID = {"input", "br", "img", "meta", "link", "hr", "source", "area", "base", "col", "embed", "param", "track", "wbr"}

# where every control lives
HOME = {
    "overview": ["attnList", "commStats", "gmvTotal", "commTotal", "commPending", "shopCount", "btnRefreshAll"],
    "shops": ["btnToggleCreate", "createCard", "shopName", "shopSlug", "ownerEmail", "shopPhone", "shopAddress", "shopFee",
              "shopCommPct", "shopTradeoff", "shopSpecial", "shopFeePaid", "btnCreateShop", "createResult", "createResultBody",
              "shopsMsg", "shopsBody", "btnRefreshShops"],
    "signups": ["signupsCard", "signupCount", "signupList", "platUpi", "platPayee", "platFee", "btnSavePlat", "joinLink",
                "btnCopyJoin", "btnShareJoin"],
    "money": ["commBody", "btnRefreshComm"],
    "riders": ["ridersCard", "riderCount", "riderMsg", "riderErr", "riderWdCount", "riderWithdrawals", "riderList", "riderMin",
               "riderShare", "btnSaveRiderSettings"],
    "account": ["pwMsg", "pwErr", "pwCurrent", "pwNew", "pwNew2", "btnChangePw"],
}


class _Map(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []          # [(tag, id, view)]
        self.ids = []            # every id in the page
        self.where = {}          # id -> (nearest view, ids of ancestors)
        self.views = {}          # view name -> how many containers
        self.data_go = []
        self.nav_items = []
        self.in_nav = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        view = a.get("data-view") if tag == "section" and "view" in (a.get("class") or "").split() else None
        if view:
            self.views[view] = self.views.get(view, 0) + 1
        if a.get("id"):
            self.ids.append(a["id"])
            nearest = next((v for _, _, v in reversed(self.stack) if v), None)
            self.where[a["id"]] = (nearest, [i for _, i, _ in self.stack if i])
        if "data-go" in a:
            self.data_go.append(a["data-go"])
        if tag == "nav":
            self.in_nav += 1
        if tag == "a" and self.in_nav and "nav-item" in (a.get("class") or "").split():
            self.nav_items.append(a)
        if tag not in VOID:
            self.stack.append((tag, a.get("id"), view))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        while self.stack:
            t, _, _ = self.stack.pop()
            if t == "nav":
                self.in_nav -= 1
            if t == tag:
                break


@pytest.fixture(scope="module")
def page():
    p = _Map()
    p.feed(HTML)
    return p


def test_there_are_six_sections_each_exactly_once(page):
    assert sorted(page.views) == sorted(VIEWS)
    assert all(n == 1 for n in page.views.values()), page.views


def test_the_menu_has_a_link_per_section_and_badges_for_the_ones_that_wait_for_you(page):
    by_view = {a.get("data-view"): a for a in page.nav_items}
    assert list(by_view) == VIEWS, "menu order is the section order"
    for name, a in by_view.items():
        assert a.get("href") == f"#{name}", name
    for badge in ("badge-signups", "badge-riders", "badge-money"):
        assert badge in page.ids, badge


def test_no_id_is_used_twice(page):
    dupes = sorted({i for i in page.ids if page.ids.count(i) > 1})
    assert dupes == [], dupes


def test_every_control_sits_in_its_own_section(page):
    for view, ids in HOME.items():
        for i in ids:
            assert i in page.where, f"{i} is missing from admin.html"
            assert page.where[i][0] == view, f"{i} should be in the {view} section, found in {page.where[i][0]}"


def test_the_login_box_and_the_app_shell_are_still_there(page):
    for i in ("loginWrap", "loginEmail", "loginPwd", "btnSignIn", "app", "btnLogout"):
        assert i in page.ids, i


def test_the_riders_buttons_all_sit_inside_the_one_block_the_click_handler_listens_on(page):
    """admin.js listens on #ridersCard for every rider button, so nothing rider-related may sit outside it."""
    for i in ("riderWithdrawals", "riderList", "riderMin", "riderShare", "btnSaveRiderSettings"):
        assert "ridersCard" in page.where[i][1], i


def test_every_shortcut_points_at_a_real_section(page):
    assert page.data_go, "the Overview has shortcuts"
    assert set(page.data_go) <= set(VIEWS), set(page.data_go) - set(VIEWS)
    for m in re.finditer(r"""data-go=\\?["']?(\w+)""", JS):
        assert m.group(1) in VIEWS or m.group(1) == "", m.group(1)


def test_the_script_switches_sections_by_the_address_hash_and_marks_the_current_one():
    for needle in ("function showView(", "hashchange", "aria-current", "history.replaceState", "VIEWS"):
        assert needle in JS, needle
    assert " onclick=" not in HTML and " onclick=" not in JS        # the admin page's security policy allows no inline handlers


def test_the_theme_and_colours_are_unchanged():
    assert '<link rel="stylesheet" href="/static/theme.css">' in HTML
    for token in ("var(--ink)", "var(--line)", "var(--soft)", "var(--bg)"):
        assert token in HTML, token


# ---- the two small rules, run for real -------------------------------------------------------------------------

def _block() -> str:
    m = re.search(r"// ---- attention list ----(.*?)// ---- end of attention list ----", JS, re.S)
    assert m, "the attention rules must sit between their marker comments in admin.js"
    return m.group(1)


def _run(expr: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "-e", _block() + f"\nconsole.log(JSON.stringify({expr}));"], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ZERO = "{signups:0,riderApps:0,riderWd:0,unpaidFees:0,pendingShops:0,pendingAmount:0}"


def test_nothing_waiting_means_an_empty_list_and_no_badges():
    assert _run(f"attentionItems({ZERO})") == []
    assert _run(f"navBadges({ZERO})") == {"signups": 0, "riders": 0, "money": 0}


def test_each_thing_that_waits_gets_a_plain_sentence_and_a_place_to_go():
    one = _run("attentionItems({signups:1,riderApps:1,riderWd:1,unpaidFees:1,pendingShops:1,pendingAmount:150})")
    assert one == [
        {"view": "signups", "text": "1 new shop signup to approve"},
        {"view": "riders", "text": "1 rider withdrawal to pay"},
        {"view": "riders", "text": "1 rider waiting for approval"},
        {"view": "shops", "text": "1 shop has not paid the setup fee"},
        {"view": "money", "text": "\u20b9150.00 commission to collect from 1 shop"},
    ]
    many = _run("attentionItems({signups:2,riderApps:3,riderWd:4,unpaidFees:5,pendingShops:6,pendingAmount:1234.5})")
    assert [i["text"] for i in many] == [
        "2 new shop signups to approve",
        "4 rider withdrawals to pay",
        "3 riders waiting for approval",
        "5 shops have not paid the setup fee",
        "\u20b91234.50 commission to collect from 6 shops",
    ]


def test_an_item_only_appears_while_its_count_is_above_zero():
    only = _run("attentionItems({signups:0,riderApps:0,riderWd:2,unpaidFees:0,pendingShops:0,pendingAmount:0})")
    assert [i["view"] for i in only] == ["riders"]
    # money owed with no shop counted is not shown (a half-loaded page must not show a wrong sentence)
    assert _run("attentionItems({signups:0,riderApps:0,riderWd:0,unpaidFees:0,pendingShops:0,pendingAmount:50})") == []


def test_the_badges_add_up_what_waits_in_each_section():
    assert _run("navBadges({signups:3,riderApps:2,riderWd:4,unpaidFees:1,pendingShops:5,pendingAmount:10})") == {"signups": 3, "riders": 6, "money": 5}
    assert _run("navBadges({signups:'x',riderApps:null,riderWd:undefined,unpaidFees:0,pendingShops:-2,pendingAmount:0})") == {"signups": 0, "riders": 0, "money": 0}
