"""
Create Shop has a slider that links the setup fee and the commission, so terms can be bargained on the spot:
Rs 2,000 + 5% is the default, Rs 1,000 + 7.5%, and a "special deal" tick lets the admin type both numbers freely.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

FRONT = pathlib.Path(__file__).resolve().parent.parent.parent / "frontend"


def _rule_block() -> str:
    js = (FRONT / "admin.js").read_text(encoding="utf-8")
    m = re.search(r"// ---- fee and commission link ----(.*?)// ---- end of fee and commission link ----", js, re.S)
    assert m, "the fee and commission rule must sit between its marker comments in admin.js"
    return m.group(1)


def _run_rule(expr: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "-e", _rule_block() + f"\nconsole.log(JSON.stringify({expr}));"],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_default_and_the_examples_from_the_owner():
    assert _run_rule("[feeToCommission(2000), feeToCommission(1000), feeToCommission(0), feeToCommission(4000)]") == [5, 7.5, 10, 0]
    assert _run_rule("[commissionToFee(5), commissionToFee(7.5), commissionToFee(10), commissionToFee(4), commissionToFee(0)]") == [2000, 1000, 0, 2400, 4000]


def test_a_lower_fee_always_means_a_higher_commission_and_the_two_undo_each_other():
    assert _run_rule("Array.from({length: 41}, (_, i) => i * 100).every(f => commissionToFee(feeToCommission(f)) === f)") is True
    assert _run_rule("Array.from({length: 40}, (_, i) => i * 100).every(f => feeToCommission(f) > feeToCommission(f + 100))") is True


def test_numbers_outside_the_range_stay_sensible():
    assert _run_rule("[feeToCommission(9000), feeToCommission(-500), commissionToFee(50), commissionToFee(''), feeToCommission('')]") == [0, 10, 0, 4000, 10]
    assert _run_rule("commissionToFee(6.33)") == 1470


def test_create_shop_form_has_the_slider_the_special_tick_and_the_usual_defaults():
    html = (FRONT / "admin.html").read_text(encoding="utf-8")
    assert re.search(r'<input id="shopTradeoff" type="range" min="0" max="4000" step="100" value="2000"', html)
    assert 'id="shopSpecial" type="checkbox"' in html and "Special deal" in html
    assert re.search(r'id="shopFee"[^>]*value="2000"', html) and re.search(r'id="shopCommPct"[^>]*value="5"', html)
    js = (FRONT / "admin.js").read_text(encoding="utf-8")
    for needle in ("initTermsLink()", "feeToCommission(slider.value)", "commissionToFee(pct.value)", "special.checked"):
        assert needle in js, needle
    # the Create Shop request still sends exactly the two numbers in the boxes, so a special deal is honoured
    assert "commission_pct: commPct" in js and "onboarding_fee: fee" in js
