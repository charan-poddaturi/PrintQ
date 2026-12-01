"""
Unit tests for the PrintQ pricing engine.
No DB, no FastAPI — pure function tests.
Run: pytest tests/test_pricing.py -v
"""
import pytest
from app.pricing import calculate_job_price, parse_page_range

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

RULES = [
    {"color_mode": "bw",    "sides": "single", "paper_size": "A4", "price_per_page": 1.50},
    {"color_mode": "bw",    "sides": "double", "paper_size": "A4", "price_per_page": 2.50},
    {"color_mode": "color", "sides": "single", "paper_size": "A4", "price_per_page": 8.00},
    {"color_mode": "color", "sides": "double", "paper_size": "A4", "price_per_page": 15.00},
    {"color_mode": "bw",    "sides": "single", "paper_size": "A3", "price_per_page": 3.00},
    {"color_mode": "color", "sides": "single", "paper_size": "A3", "price_per_page": 15.00},
]


def make_file(
    page_count=10,
    color_mode="bw",
    sides="single",
    paper_size="A4",
    copies=1,
    pps=1,
    page_range=None,
    binding_price=0.0,
    filename="test.pdf",
):
    return dict(
        filename=filename,
        page_count=page_count,
        color_mode=color_mode,
        sides=sides,
        paper_size=paper_size,
        copies=copies,
        pages_per_sheet=pps,
        page_range=page_range,
        binding_price=binding_price,
    )


# ---------------------------------------------------------------------------
# calculate_job_price tests
# ---------------------------------------------------------------------------

def test_bw_single_a4_10pages_1copy():
    total, bd = calculate_job_price([make_file(10, "bw", "single", "A4", 1)], RULES)
    assert total == 15.00
    assert bd[0]["effective_pages"] == 10
    assert bd[0]["price_per_page"] == 1.50


def test_bw_single_a4_10pages_2copies():
    total, _ = calculate_job_price([make_file(10, "bw", "single", "A4", 2)], RULES)
    assert total == 30.00


def test_color_single_a4_5pages():
    total, _ = calculate_job_price([make_file(5, "color", "single", "A4", 1)], RULES)
    assert total == 40.00


def test_color_double_a4_10pages():
    total, _ = calculate_job_price([make_file(10, "color", "double", "A4", 1)], RULES)
    assert total == 150.00


def test_pages_per_sheet_2():
    # 10 pages / 2 pps = 5 effective
    total, bd = calculate_job_price([make_file(10, pps=2)], RULES)
    assert bd[0]["effective_pages"] == 5
    assert total == pytest.approx(7.50)


def test_pages_per_sheet_4():
    # ceil(10/4) = 3 effective
    total, bd = calculate_job_price([make_file(10, pps=4)], RULES)
    assert bd[0]["effective_pages"] == 3
    assert total == pytest.approx(4.50)


def test_pages_per_sheet_6():
    # ceil(10/6) = 2 effective
    total, bd = calculate_job_price([make_file(10, pps=6)], RULES)
    assert bd[0]["effective_pages"] == 2
    assert total == pytest.approx(3.00)


def test_page_range_1_to_5_comma_8():
    # "1-5,8" on 10-page doc -> 6 pages selected
    total, bd = calculate_job_price([make_file(10, page_range="1-5,8")], RULES)
    assert bd[0]["pages_selected"] == 6
    assert total == pytest.approx(9.00)


def test_page_range_none_means_all():
    total, bd = calculate_job_price([make_file(10, page_range=None)], RULES)
    assert bd[0]["pages_selected"] == 10
    assert total == pytest.approx(15.00)


def test_page_range_empty_means_all():
    total, bd = calculate_job_price([make_file(10, page_range="")], RULES)
    assert bd[0]["pages_selected"] == 10
    assert total == pytest.approx(15.00)


def test_page_range_single_page():
    total, bd = calculate_job_price([make_file(10, page_range="3")], RULES)
    assert bd[0]["pages_selected"] == 1
    assert total == pytest.approx(1.50)


def test_binding_adds_to_total():
    total, bd = calculate_job_price([make_file(10, binding_price=50.0)], RULES)
    assert bd[0]["binding_price"] == 50.0
    assert total == pytest.approx(65.00)


def test_minimum_order():
    # 1 page bw single A4 = 1.50, min_order=10.0 -> should be clamped to 10.0
    total, _ = calculate_job_price([make_file(1)], RULES, min_order=10.0)
    assert total == pytest.approx(10.00)


def test_minimum_not_applied_when_above():
    # 10 pages = 15.00, min_order=10.0 -> stays 15.00
    total, _ = calculate_job_price([make_file(10)], RULES, min_order=10.0)
    assert total == pytest.approx(15.00)


def test_mixed_two_files():
    f1 = make_file(10, "bw",    "single", "A4", filename="doc1.pdf")  # 15.00
    f2 = make_file(5,  "color", "single", "A4", filename="doc2.pdf")  # 40.00
    total, bd = calculate_job_price([f1, f2], RULES)
    assert total == pytest.approx(55.00)
    assert len(bd) == 2


def test_missing_rule_raises_value_error():
    with pytest.raises(ValueError, match="No pricing rule"):
        calculate_job_price([make_file(10, paper_size="Legal")], RULES)


def test_color_double_a4_2copies():
    # 10 * 15.00 * 2 = 300.00
    total, _ = calculate_job_price([make_file(10, "color", "double", "A4", 2)], RULES)
    assert total == pytest.approx(300.00)


# ---------------------------------------------------------------------------
# parse_page_range tests
# ---------------------------------------------------------------------------

def test_parse_single_page():
    assert parse_page_range("5", 10) == {5}


def test_parse_range():
    assert parse_page_range("1-3", 10) == {1, 2, 3}


def test_parse_mixed():
    assert parse_page_range("1,3-5,8", 10) == {1, 3, 4, 5, 8}


def test_parse_none_returns_all():
    assert parse_page_range(None, 10) == set(range(1, 11))


def test_parse_empty_returns_all():
    assert parse_page_range("", 5) == {1, 2, 3, 4, 5}


def test_parse_clamps_out_of_range():
    # "1-20" on a 5-page doc -> clamp to {1..5}
    assert parse_page_range("1-20", 5) == {1, 2, 3, 4, 5}


def test_parse_zero_ignored():
    # 0 is out of valid range [1..total], must be dropped
    result = parse_page_range("0,1,2", 10)
    assert 0 not in result
    assert 1 in result
    assert 2 in result


def test_parse_single_last_page():
    assert parse_page_range("10", 10) == {10}


def test_parse_beyond_total_ignored():
    # page 11 doesn't exist in a 10-page doc
    assert parse_page_range("11", 10) == set()


def test_parse_comma_separated_pages():
    assert parse_page_range("1,3,5,7,9", 10) == {1, 3, 5, 7, 9}
