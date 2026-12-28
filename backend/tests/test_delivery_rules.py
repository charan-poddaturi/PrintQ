"""Delivery stage 1b, the small rules on their own (no server): what is due, how a room is cleaned, what the UPI QR asks for."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest


def test_amount_due_is_the_print_total_plus_the_delivery_fee_to_the_paisa():
    from app.delivery import amount_due
    assert amount_due(SimpleNamespace(total_price=1.5, delivery_fee=15.0)) == 16.5
    assert amount_due(SimpleNamespace(total_price=10.1, delivery_fee=0.2)) == 10.3, "no 10.299999999 on a payment screen"
    assert amount_due(SimpleNamespace(total_price=12.0, delivery_fee=None)) == 12.0, "an order from before delivery existed"
    assert amount_due(SimpleNamespace(total_price=None, delivery_fee=None)) == 0.0


@pytest.mark.parametrize("raw, clean", [
    ("Block C, room 214", "Block C, room 214"),
    ("  Block\u0000 C \n  room   12 ", "Block C room 12"),
    ("abc", "abc"),
    ("x" * 120, "x" * 120),
])
def test_a_good_room_is_kept_and_tidied(raw, clean):
    from app.delivery import clean_room
    assert clean_room(raw) == clean


@pytest.mark.parametrize("raw", [None, "", "  ", "\u0000\u0001", "ab", "x" * 121, 12345, True, ["Block C"], {"a": 1}])
def test_a_room_nobody_could_find_is_refused(raw):
    from app.delivery import clean_room
    assert clean_room(raw) is None


def test_the_upi_qr_asks_for_the_full_amount_with_the_order_number_as_the_note():
    from app.routers.shop_public import job_upi_uri
    shop = SimpleNamespace(upi_id="campus@okaxis", name="Campus Print")
    job = SimpleNamespace(token="A-007", total_price=1.5, delivery_fee=15.0)
    q = parse_qs(urlparse(job_upi_uri(shop, job)).query)
    assert q["pa"] == ["campus@okaxis"] and q["am"] == ["16.50"] and q["cu"] == ["INR"] and q["tn"] == ["PrintQ-A-007"]
    pickup = SimpleNamespace(token="A-008", total_price=20.0, delivery_fee=0.0)
    assert parse_qs(urlparse(job_upi_uri(shop, pickup)).query)["am"] == ["20.00"]


def test_the_shop_pc_counts_as_online_for_the_same_time_the_dashboard_uses():
    from app import delivery
    from app.routers.dashboard import AGENT_ONLINE_SECONDS
    assert delivery.AGENT_ONLINE_SECONDS == AGENT_ONLINE_SECONDS
