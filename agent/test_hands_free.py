"""
Hands-free shop: ready orders become Collected on their own, even though customers pay AFTER they
receive the print. A half-printed order is never treated as finished. No printer or server needed.
"""
import time

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag
from test_multi_printer import P, Shop, job


class _Res:
    ok = True

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def _ready_order(monkeypatch, payment_status):
    shop = Shop(monkeypatch, [P("BW", default=True)])
    monkeypatch.setattr(ag, "api_get", lambda path, **k: _Res({"status": "ready", "payment_status": payment_status}))
    monkeypatch.setattr(ag, "AUTO_COLLECT_SECS", 60)
    ag.record_ready_job(shop.conn, 7)
    shop.conn.execute("UPDATE ready_queue SET ready_ts = ?", (time.time() - 61,))
    return shop


def _collected(shop):
    return [p for p, data in shop.patches if isinstance(data, dict) and data.get("status") == "collected"]


def test_unpaid_order_is_collected_without_any_tap(monkeypatch):
    shop = _ready_order(monkeypatch, "unpaid")
    ag.process_auto_collect(shop.conn)
    assert _collected(shop) == ["/api/jobs/7/status"]
    shop.finish()


def test_a_delivery_order_is_never_auto_collected_and_is_forgotten_by_this_list(monkeypatch):
    shop = _ready_order(monkeypatch, "paid")
    monkeypatch.setattr(ag, "api_get", lambda path, **k: _Res({"status": "ready", "payment_status": "paid", "is_delivery": True}))
    ag.process_auto_collect(shop.conn)
    assert _collected(shop) == [], "only the owner can hand over a delivery, with the customer's code"
    assert shop.conn.execute("SELECT collected FROM ready_queue WHERE job_id = 7").fetchone()[0] == 1, "not asked about again every cycle"
    shop.finish()


def test_shop_can_keep_unpaid_orders_waiting(monkeypatch):
    shop = _ready_order(monkeypatch, "unpaid")
    monkeypatch.setattr(ag, "AUTO_COLLECT_UNPAID", False)
    ag.process_auto_collect(shop.conn)
    assert _collected(shop) == []
    shop.finish()


def test_not_collected_before_the_pickup_window(monkeypatch):
    shop = _ready_order(monkeypatch, "unpaid")
    monkeypatch.setattr(ag, "AUTO_COLLECT_SECS", 1800)
    ag.process_auto_collect(shop.conn)
    assert _collected(shop) == []
    shop.finish()


def test_half_printed_order_is_flagged_and_never_auto_collected(monkeypatch):
    shop = Shop(monkeypatch, [P("BW", default=True)])
    shop.fail_files = {(3, 32)}
    shop.queue = [job(3, [(31, "bw", "A4"), (32, "bw", "A4")])]
    shop.cycle()
    shop.wait_idle()
    final = [data for path, data in shop.patches if path == "/api/jobs/3/status"][-1]
    assert final["status"] == "ready" and final["partial"] is True
    assert shop.conn.execute("SELECT COUNT(*) FROM ready_queue").fetchone()[0] == 0
    shop.finish()


def test_fully_printed_order_is_not_flagged(monkeypatch):
    shop = Shop(monkeypatch, [P("BW", default=True)])
    shop.queue = [job(4, [(41, "bw", "A4")])]
    shop.cycle()
    shop.wait_idle()
    final = [data for path, data in shop.patches if path == "/api/jobs/4/status"][-1]
    assert final["status"] == "ready" and "partial" not in final
    assert shop.conn.execute("SELECT COUNT(*) FROM ready_queue").fetchone()[0] == 1
    shop.finish()
