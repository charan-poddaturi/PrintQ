"""
Freelance riders, patch A: sign-up, the admin's approval, the wallet, and withdrawals that the admin pays by UPI.

A rider is NOT a shop user: separate table, separate sign-in (phone + password) and a token that no owner, admin or shop-PC
route accepts (and the other way round). The wallet is a ledger of what the platform owes the rider; money never moves
inside Varna, the admin pays a withdrawal by UPI and records the reference.

Runs on a throw-away database through the real routes (no live server), like test_shop_delete.py.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_varna_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import ratelimit, riders
from app.models import AuditLog, Rider, RiderWalletEntry, RiderWithdrawal
from tests.test_shop_delete import ADMIN_EMAIL, ADMIN_PASSWORD, BACKEND, CSRF, FRONT, World

PREVIOUS_HEAD = "c4d9e2b7a315"
PASSWORD = "Rider-pass-123"


class RiderWorld(World):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        ratelimit._BUCKETS.clear()               # the sign-up and wrong-password limits are shared by every test in the process
        self._shop = None

    def signup(self, name="Ravi Kumar", phone="9876543210", upi="ravi@okbank", password=PASSWORD, client=None):
        return (client or self.public).post("/api/rider/signup", json={"name": name, "phone": phone, "upi_id": upi, "password": password})

    def login(self, phone="9876543210", password=PASSWORD, client=None):
        return (client or self.public).post("/api/rider/login", json={"phone": phone, "password": password})

    def rider(self, approve=True, **kw):
        """A signed-up rider (approved by the admin unless told not to). Returns the dict the tests need."""
        phone = kw.pop("phone", f"98765{next(self._n):05d}")
        r = self.signup(phone=phone, **kw)
        assert r.status_code == 200, r.text
        rid = self.rider_row_by_phone(phone).id
        if approve:
            assert self.admin.post(f"/api/admin/riders/{rid}/status", json={"status": "active"}).status_code == 200
        out = {"id": rid, "phone": phone, "password": kw.get("password", PASSWORD)}
        if approve:
            out["auth"] = {"Authorization": f"Bearer {self.login(phone, out['password']).json()['access_token']}"}
        return out

    def rider_row_by_phone(self, phone):
        with self.Session() as db:
            return db.query(Rider).filter(Rider.phone == phone).first()

    def delivered_job(self, amount=40.0):
        """A real shop and order, so an earning can point at them. Returns (shop_id, job_id)."""
        if self._shop is None:
            self._shop = self.shop(name="Rider Test Shop")["id"]
        job_id, _files = self.order(self._shop, status="collected", payment_status="paid", amount=amount)
        return self._shop, job_id

    def earn(self, rider_id, amount):
        shop_id, job_id = self.delivered_job()
        with self.Session() as db:
            entry = riders.credit_earning(db, rider_id, job_id, shop_id, amount)
            db.commit()
            return entry

    def wallet(self, rider):
        r = self.public.get("/api/rider/wallet", headers=rider["auth"])
        assert r.status_code == 200, r.text
        return r.json()

    def withdraw(self, rider, client=None):
        return (client or self.public).post("/api/rider/withdraw", headers=rider["auth"])

    def queue(self, status="requested"):
        r = self.admin.get(f"/api/admin/rider-withdrawals?status={status}")
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    w = RiderWorld(tmp_path, monkeypatch)
    yield w
    w.close()


# ---------------------------------------------------------------------------------------------------------------------
# sign-up, approval, sign-in
# ---------------------------------------------------------------------------------------------------------------------

def test_a_rider_signs_up_waits_for_the_admin_and_then_signs_in(world):
    r = world.signup(name="  Ravi   Kumar ", phone="+91 98765-43210", upi="Ravi@okbank")
    assert r.status_code == 200 and r.json() == {"status": "pending"}
    row = world.rider_row_by_phone("9876543210")
    assert row.name == "Ravi Kumar" and row.upi_id == "Ravi@okbank" and row.status == "pending"
    assert row.hashed_password != PASSWORD and row.hashed_password.startswith("$2")

    early = world.login("9876543210")
    assert early.status_code == 403 and "waiting for approval" in early.json()["detail"].lower()

    listed = world.admin.get("/api/admin/riders").json()
    assert [(x["name"], x["phone"], x["status"], x["balance"]) for x in listed] == [("Ravi Kumar", "9876543210", "pending", 0)]
    assert "hashed_password" not in listed[0] and "password" not in json.dumps(listed[0]).lower()

    assert world.admin.post(f"/api/admin/riders/{row.id}/status", json={"status": "active"}).status_code == 200
    ok = world.login("098765 43210")                          # however the phone is typed
    assert ok.status_code == 200 and ok.json()["token_type"] == "bearer" and ok.json()["name"] == "Ravi Kumar"
    me = world.public.get("/api/rider/me", headers={"Authorization": f"Bearer {ok.json()['access_token']}"}).json()
    assert (me["name"], me["phone"], me["upi_id"], me["balance"], me["can_withdraw"]) == ("Ravi Kumar", "9876543210", "Ravi@okbank", 0, False)
    assert world.rider_row_by_phone("9876543210").approved_at is not None


@pytest.mark.parametrize("field,value,words", [
    ("name", " ", "name"), ("name", "A", "name"), ("phone", "12345", "phone"), ("phone", "", "phone"),
    ("upi_id", "no-at-sign", "upi"), ("upi_id", "a b@okbank", "upi"), ("upi_id", "", "upi"),
    ("password", "short", "password"), ("password", "          ", "password"),
])
def test_sign_up_refuses_bad_details_in_plain_words(world, field, value, words):
    body = {"name": "Ravi Kumar", "phone": "9876543210", "upi_id": "ravi@okbank", "password": PASSWORD, field: value}
    r = world.public.post("/api/rider/signup", json=body)
    assert r.status_code == 422 and words in r.json()["detail"].lower(), r.text
    assert world.rider_row_by_phone("9876543210") is None


def test_one_phone_number_is_one_rider(world):
    assert world.signup().status_code == 200
    again = world.signup(name="Someone Else")
    assert again.status_code == 409 and "already" in again.json()["detail"].lower()
    assert world.signup(phone="9876543211").status_code == 200


def test_sign_up_is_slowed_down_per_address(world):
    from app.config import settings
    codes = [world.signup(phone=f"98760{i:05d}").status_code for i in range(settings.RATE_LIMIT_RIDER_SIGNUP_PER_HOUR + 2)]
    assert codes[:settings.RATE_LIMIT_RIDER_SIGNUP_PER_HOUR] == [200] * settings.RATE_LIMIT_RIDER_SIGNUP_PER_HOUR
    assert 429 in codes[settings.RATE_LIMIT_RIDER_SIGNUP_PER_HOUR:]


def test_rejected_and_suspended_riders_cannot_sign_in_and_the_status_moves_only_in_sensible_steps(world):
    a = world.rider(approve=False)
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "suspended"}).status_code == 409   # nothing to suspend yet
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "flying"}).status_code == 422
    assert world.admin.post("/api/admin/riders/99999/status", json={"status": "active"}).status_code == 404
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "rejected"}).status_code == 200
    r = world.login(a["phone"])
    assert r.status_code == 403 and "not approved" in r.json()["detail"].lower()
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "active"}).status_code == 200      # changed his mind
    assert world.login(a["phone"]).status_code == 200
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "active"}).status_code == 409
    assert world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "suspended"}).status_code == 200
    r = world.login(a["phone"])
    assert r.status_code == 403 and "suspended" in r.json()["detail"].lower()


def test_a_suspended_riders_open_session_stops_working_at_once_and_so_does_one_after_a_password_reset(world):
    a, b = world.rider(), world.rider()
    assert world.public.get("/api/rider/me", headers=a["auth"]).status_code == 200
    world.admin.post(f"/api/admin/riders/{a['id']}/status", json={"status": "suspended"})
    assert world.public.get("/api/rider/me", headers=a["auth"]).status_code == 401
    reset = world.admin.post(f"/api/admin/riders/{b['id']}/reset-password")
    assert reset.status_code == 200
    temp = reset.json()["temp_password"]
    assert len(temp) >= 8 and temp != PASSWORD
    assert world.public.get("/api/rider/me", headers=b["auth"]).status_code == 401, "the old session must end when the password changes"
    assert world.login(b["phone"], PASSWORD).status_code == 401
    assert world.login(b["phone"], temp).status_code == 200


def test_wrong_passwords_are_refused_the_same_way_and_slowed_after_too_many(world):
    a = world.rider()
    unknown = world.login("9000000000", "whatever-123")
    wrong = world.login(a["phone"], "not-the-password")
    assert unknown.status_code == wrong.status_code == 401 and unknown.json() == wrong.json(), "no hint about which phones exist"
    codes = [world.login(a["phone"], "bad-password").status_code for _ in range(ratelimit.LOGIN_FAIL_LIMIT + 1)]
    assert codes[-1] == 429
    assert world.login(a["phone"], PASSWORD).status_code == 429, "locked even for the right password, as for owners"


# ---------------------------------------------------------------------------------------------------------------------
# a rider token opens nothing else, and nothing else opens the rider routes
# ---------------------------------------------------------------------------------------------------------------------

def _routes(world, prefix, skip=()):
    spec = world.app.openapi()["paths"]
    return sorted((m.upper(), re.sub(r"\{[^}]+\}", "1", p)) for p, ops in spec.items() if p.startswith(prefix) and p not in skip for m in ops)


def test_a_rider_token_is_refused_by_every_admin_and_owner_route(world):
    a = world.rider()
    token = a["auth"]["Authorization"].split(" ", 1)[1]
    admin_routes = _routes(world, "/api/admin/", skip=("/api/admin/login", "/api/admin/logout", "/api/admin/session"))
    owner_routes = _routes(world, "/api/dashboard/", skip=("/api/dashboard/auth/login",)) + [("POST", "/api/account/change-password")]
    assert len(admin_routes) > 20 and len(owner_routes) > 30
    pc_key = {"X-API-Key": "z" * 64}                      # the shop-PC routes ask for a key; a rider's token is not one
    attempts = [({"Authorization": f"Bearer {token}", **pc_key}, "as a bearer token"), ({"Cookie": f"varna_admin_session={token}", **CSRF, **pc_key}, "as the admin cookie")]
    bad = []
    for method, path in admin_routes + owner_routes + [("GET", "/api/jobs"), ("POST", "/api/jobs/heartbeat")]:
        for headers, how in attempts:
            r = world.public.request(method, path, headers=headers, json=None if method == "GET" else {})
            if r.status_code not in (401, 403):
                bad.append(f"{method} {path} {how}: {r.status_code} {r.text[:100]}")
    assert not bad, "a rider got in:\n" + "\n".join(bad)
    assert world.public.get("/api/admin/session", headers={"Authorization": f"Bearer {token}"}).json() == {"logged_in": False}


def test_owner_admin_and_shop_pc_credentials_are_refused_by_every_rider_route(world):
    shop = world.shop()
    world.set_pc_key(shop["id"], "k" * 64)
    owner = world.owner_token(shop).json()["access_token"]
    admin_token = world.admin.post("/api/admin/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=CSRF).json()
    who = {"nobody": {}, "an owner": {"Authorization": f"Bearer {owner}"}, "a shop PC": {"X-API-Key": "k" * 64},
           "the admin's cookie": {"Cookie": "varna_admin_session=" + (admin_token.get("access_token") or ""), **CSRF}}
    rider_routes = _routes(world, "/api/rider/", skip=("/api/rider/signup", "/api/rider/login"))
    assert len(rider_routes) >= 4, rider_routes
    bad = []
    for method, path in rider_routes:
        for name, headers in who.items():
            r = world.public.request(method, path, headers=headers, json=None if method == "GET" else {})
            if r.status_code not in (401, 403):
                bad.append(f"{method} {path} as {name}: {r.status_code} {r.text[:100]}")
    # the admin's own bearer token too
    with world.Session() as db:
        from app.auth import create_access_token
        admin_bearer = create_access_token({"sub": ADMIN_EMAIL})
    for method, path in rider_routes:
        r = world.public.request(method, path, headers={"Authorization": f"Bearer {admin_bearer}"}, json=None if method == "GET" else {})
        if r.status_code not in (401, 403):
            bad.append(f"{method} {path} as the admin's bearer token: {r.status_code}")
    assert not bad, "\n".join(bad)


# ---------------------------------------------------------------------------------------------------------------------
# the wallet
# ---------------------------------------------------------------------------------------------------------------------

def test_the_wallet_is_a_ledger_and_an_order_pays_the_rider_only_once(world):
    a = world.rider()
    assert world.wallet(a)["balance"] == 0 and world.wallet(a)["entries"] == []
    shop_id, job_id = world.delivered_job()
    with world.Session() as db:
        assert riders.credit_earning(db, a["id"], job_id, shop_id, 8.0) is not None
        assert riders.credit_earning(db, a["id"], job_id, shop_id, 8.0) is None, "the same order must not pay twice"
        db.commit()
    for amount in (0.1, 0.2):
        world.earn(a["id"], amount)
    w = world.wallet(a)
    assert w["balance"] == 8.3, w                        # rounded to paise, no 8.299999
    assert [e["kind"] for e in w["entries"]] == ["earning"] * 3 and w["entries"][0]["amount"] == 0.2, "newest first"
    with world.Session() as db:
        for bad in (0, -5, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                riders.credit_earning(db, a["id"], 999, shop_id, bad)


def test_withdraw_needs_the_minimum_and_takes_the_whole_balance_at_once(world):
    a = world.rider()
    world.earn(a["id"], 99.99)
    r = world.withdraw(a)
    assert r.status_code == 409 and "100" in r.json()["detail"] and "99.99" in r.json()["detail"], r.text
    assert world.wallet(a)["can_withdraw"] is False
    world.earn(a["id"], 0.01)
    assert world.wallet(a)["can_withdraw"] is True
    r = world.withdraw(a)
    assert r.status_code == 200, r.text
    assert r.json()["withdrawal"]["amount"] == 100 and r.json()["withdrawal"]["status"] == "requested" and r.json()["balance"] == 0
    w = world.wallet(a)
    assert w["balance"] == 0 and w["withdrawals"][0]["upi_id"] == "ravi@okbank"
    assert {e["kind"] for e in w["entries"]} == {"earning", "withdrawal"}
    # more money arrives while the request waits: still only one open request
    world.earn(a["id"], 150)
    again = world.withdraw(a)
    assert again.status_code == 409 and "waiting" in again.json()["detail"].lower(), again.text
    assert world.wallet(a)["balance"] == 150


def test_two_withdrawals_at_the_same_moment_pay_out_once(world):
    from fastapi.testclient import TestClient
    a = world.rider()
    world.earn(a["id"], 250)
    barrier = threading.Barrier(6)

    def go(_):
        client = TestClient(world.app)
        barrier.wait()
        return client.post("/api/rider/withdraw", headers=a["auth"]).status_code

    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(go, range(6)))
    assert sorted(codes) == [200] + [409] * 5, codes
    w = world.wallet(a)
    assert w["balance"] == 0 and len(w["withdrawals"]) == 1 and w["withdrawals"][0]["amount"] == 250
    with world.Session() as db:
        assert db.query(RiderWalletEntry).filter(RiderWalletEntry.kind == "withdrawal").count() == 1


def test_the_database_itself_refuses_a_second_open_withdrawal_even_when_the_check_before_it_is_fooled(world, monkeypatch):
    """The threaded test above cannot prove this (the requests may simply run one after another). Here the 'is one already
    open?' check is blinded, exactly as if two taps had both passed it a moment ago: the unique index must still stop the second."""
    a = world.rider()
    world.earn(a["id"], 300)
    assert world.withdraw(a).status_code == 200
    world.earn(a["id"], 200)
    monkeypatch.setattr(riders, "open_withdrawal", lambda db, rider_id: None)
    again = world.withdraw(a)
    assert again.status_code == 409 and "waiting" in again.json()["detail"].lower(), again.text
    with world.Session() as db:
        assert riders.balance(db, a["id"]) == 200, "nothing was taken from the wallet by the refused request"
        assert db.query(RiderWithdrawal).filter(RiderWithdrawal.rider_id == a["id"]).count() == 1
        assert db.query(RiderWalletEntry).filter(RiderWalletEntry.kind == "withdrawal").count() == 1


def test_the_admin_pays_a_withdrawal_and_the_rider_sees_it(world):
    a = world.rider(name="Ravi Kumar", upi="ravi@okbank")
    world.earn(a["id"], 120.5)
    assert world.queue() == []
    assert world.withdraw(a).status_code == 200
    [item] = world.queue()
    assert (item["rider_name"], item["phone"], item["upi_id"], item["amount"], item["status"]) == ("Ravi Kumar", a["phone"], "ravi@okbank", 120.5, "requested")
    wid = item["id"]
    assert world.admin.post(f"/api/admin/rider-withdrawals/{wid}/paid", json={"reference": ""}).status_code == 422, "the UPI reference is kept for the accounts"
    paid = world.admin.post(f"/api/admin/rider-withdrawals/{wid}/paid", json={"reference": "  4123 4567 8901 "})
    assert paid.status_code == 200 and paid.json()["status"] == "paid"
    assert world.admin.post(f"/api/admin/rider-withdrawals/{wid}/paid", json={"reference": "412345678901"}).status_code == 409, "never paid twice"
    assert world.admin.post(f"/api/admin/rider-withdrawals/{wid}/reject", json={"reason": "no"}).status_code == 409
    assert world.queue() == [] and [x["status"] for x in world.queue("paid")] == ["paid"]
    shown = world.wallet(a)["withdrawals"][0]
    assert shown["status"] == "paid" and shown["reference"] == "412345678901" and shown["paid_at"]
    assert world.wallet(a)["balance"] == 0
    world.earn(a["id"], 100)
    assert world.withdraw(a).status_code == 200, "after a paid withdrawal the next one is allowed"


def test_a_rejected_withdrawal_gives_the_money_back_to_the_wallet_with_the_reason(world):
    a = world.rider()
    world.earn(a["id"], 200)
    world.withdraw(a)
    [item] = world.queue()
    wid = item["id"]
    assert world.admin.post(f"/api/admin/rider-withdrawals/{wid}/reject", json={"reason": ""}).status_code == 422
    rej = world.admin.post(f"/api/admin/rider-withdrawals/{wid}/reject", json={"reason": "UPI ID is wrong"})
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"
    w = world.wallet(a)
    assert w["balance"] == 200 and w["withdrawals"][0]["status"] == "rejected" and w["withdrawals"][0]["note"] == "UPI ID is wrong"
    assert [e["kind"] for e in w["entries"]].count("withdrawal_reversed") == 1
    assert world.admin.post(f"/api/admin/rider-withdrawals/{wid}/paid", json={"reference": "412345678901"}).status_code == 409
    assert world.withdraw(a).status_code == 200


def test_unknown_withdrawals_are_not_found(world):
    assert world.admin.post("/api/admin/rider-withdrawals/999/paid", json={"reference": "412345678901"}).status_code == 404
    assert world.admin.post("/api/admin/rider-withdrawals/999/reject", json={"reason": "x"}).status_code == 404


def test_admin_adjustments_need_a_note_cannot_overdraw_and_are_logged(world):
    a = world.rider()
    url = f"/api/admin/riders/{a['id']}/adjust"
    assert world.admin.post(url, json={"amount": 25, "note": ""}).status_code == 422
    assert world.admin.post(url, json={"amount": 0, "note": "nothing"}).status_code == 422
    assert world.admin.post(url, json={"amount": "lots", "note": "x"}).status_code == 422
    assert world.admin.post(url, json={"amount": 1e9, "note": "too big"}).status_code == 422
    assert world.admin.post(url, json={"amount": 25.5, "note": "Diwali bonus"}).status_code == 200
    assert world.admin.post(url, json={"amount": -30, "note": "oops"}).status_code == 409, "a wallet never goes below zero"
    assert world.admin.post(url, json={"amount": -5.5, "note": "double credit by mistake"}).status_code == 200
    w = world.wallet(a)
    assert w["balance"] == 20 and [e["kind"] for e in w["entries"]] == ["adjustment", "adjustment"]
    assert {e["note"] for e in w["entries"]} == {"Diwali bonus", "double credit by mistake"}
    assert world.admin.post("/api/admin/riders/99999/adjust", json={"amount": 5, "note": "x"}).status_code == 404
    with world.Session() as db:
        logs = db.query(AuditLog).filter(AuditLog.action == "rider_adjustment").all()
        assert len(logs) == 2 and json.loads(logs[0].detail)["rider_id"] == a["id"]
    seen = world.admin.get(f"/api/admin/riders/{a['id']}/wallet").json()
    assert seen["balance"] == 20 and len(seen["entries"]) == 2


def test_the_two_rider_money_settings_are_set_by_the_admin_and_used_by_the_wallet(world):
    assert world.admin.get("/api/admin/rider-settings").json() == {"min_withdrawal": 100, "fee_share_pct": 80}
    for bad in ({"min_withdrawal": 0}, {"min_withdrawal": 100001}, {"min_withdrawal": "x"}, {"fee_share_pct": -1}, {"fee_share_pct": 101}, {"fee_share_pct": "x"}):
        assert world.admin.put("/api/admin/rider-settings", json=bad).status_code == 422, bad
    ok = world.admin.put("/api/admin/rider-settings", json={"min_withdrawal": 50, "fee_share_pct": 70.5})
    assert ok.status_code == 200 and ok.json() == {"min_withdrawal": 50, "fee_share_pct": 70.5}
    a = world.rider()
    world.earn(a["id"], 50)
    assert world.wallet(a)["min_withdrawal"] == 50 and world.wallet(a)["can_withdraw"] is True
    assert world.withdraw(a).status_code == 200


def test_changing_the_upi_id_needs_the_password_and_a_valid_id(world):
    a = world.rider(upi="old@okbank")
    patch = lambda body: world.public.patch("/api/rider/me", headers=a["auth"], json=body)
    assert patch({"upi_id": "new@okbank"}).status_code == 403, "a left-open phone must not be able to redirect the money"
    assert patch({"upi_id": "new@okbank", "password": "wrong-password"}).status_code == 403
    assert patch({"upi_id": "not a upi", "password": PASSWORD}).status_code == 422
    assert patch({"upi_id": "new@okbank", "password": PASSWORD}).json()["upi_id"] == "new@okbank"
    assert patch({"name": "Ravi K"}).json()["name"] == "Ravi K"               # the name needs no password
    assert patch({"name": " "}).status_code == 422
    world.earn(a["id"], 100)
    world.withdraw(a)
    assert world.wallet(a)["withdrawals"][0]["upi_id"] == "new@okbank"
    assert patch({"upi_id": "newer@okbank", "password": PASSWORD}).status_code == 200
    assert world.wallet(a)["withdrawals"][0]["upi_id"] == "new@okbank", "a waiting request keeps the UPI ID it was made with"


def test_a_rider_changes_his_own_password_and_every_older_session_ends(world):
    a = world.rider()
    url = "/api/rider/password"
    post = lambda body: world.public.post(url, headers=a["auth"], json=body)
    assert post({"current_password": "not-the-password", "new_password": "Brand-new-pass-9"}).status_code == 403
    assert post({"current_password": PASSWORD, "new_password": "short"}).status_code == 422
    assert post({"current_password": PASSWORD, "new_password": PASSWORD}).status_code == 422, "it must be a different password"
    assert world.public.get("/api/rider/me", headers=a["auth"]).status_code == 200, "refused changes leave the session alone"
    ok = post({"current_password": PASSWORD, "new_password": "Brand-new-pass-9"})
    assert ok.status_code == 200 and ok.json()["access_token"]
    assert world.public.get("/api/rider/me", headers=a["auth"]).status_code == 401, "the old session ends"
    fresh = {"Authorization": f"Bearer {ok.json()['access_token']}"}
    assert world.public.get("/api/rider/me", headers=fresh).status_code == 200, "this phone carries on with the new token"
    assert world.login(a["phone"], PASSWORD).status_code == 401
    assert world.login(a["phone"], "Brand-new-pass-9").status_code == 200


def test_the_wrong_current_password_is_slowed_down_on_the_account_screens_too(world):
    """A stolen token must not be a way to guess the password: the same limit as signing in."""
    a = world.rider()
    codes = [world.public.post("/api/rider/password", headers=a["auth"], json={"current_password": f"guess-{i}-xx", "new_password": "Brand-new-pass-9"}).status_code
             for i in range(ratelimit.LOGIN_FAIL_LIMIT + 1)]
    assert codes[:-1] == [403] * ratelimit.LOGIN_FAIL_LIMIT and codes[-1] == 429
    assert world.public.patch("/api/rider/me", headers=a["auth"], json={"upi_id": "other@okbank", "password": PASSWORD}).status_code == 429


def test_the_admin_can_list_withdrawals_by_status_and_look_at_one_riders_wallet(world):
    a, b = world.rider(), world.rider()
    world.earn(a["id"], 100)
    world.earn(b["id"], 300)
    world.withdraw(a)
    world.withdraw(b)
    assert [x["amount"] for x in world.queue()] == [100, 300], "waiting ones are listed oldest first"
    world.admin.post(f"/api/admin/rider-withdrawals/{world.queue()[0]['id']}/paid", json={"reference": "412345678901"})
    assert {x["status"] for x in world.queue("all")} == {"paid", "requested"}
    assert len(world.queue("all")) == 2 and len(world.queue("paid")) == 1 and len(world.queue("rejected")) == 0
    assert world.admin.get("/api/admin/rider-withdrawals?status=nonsense").status_code == 422
    seen = world.admin.get(f"/api/admin/riders/{b['id']}/wallet").json()
    assert seen["rider"]["phone"] == b["phone"] and seen["balance"] == 0 and seen["withdrawals"][0]["amount"] == 300
    assert world.admin.get("/api/admin/riders/99999/wallet").status_code == 404


def test_the_rider_settings_changes_are_logged_and_nothing_to_change_is_refused(world):
    assert world.admin.put("/api/admin/rider-settings", json={}).status_code == 422
    assert world.admin.put("/api/admin/rider-settings", json={"fee_share_pct": 60}).json() == {"min_withdrawal": 100, "fee_share_pct": 60}
    assert world.admin.get("/api/admin/rider-settings").json() == {"min_withdrawal": 100, "fee_share_pct": 60}
    with world.Session() as db:
        assert db.query(AuditLog).filter(AuditLog.action == "rider_settings").count() == 1


def test_a_shop_whose_orders_paid_a_rider_counts_as_having_money_records(world):
    """Rider earnings are the shop's bill to settle later, so such a shop can only be archived, never erased."""
    from app.models import Job
    a = world.rider()
    shop_id, job_id = world.delivered_job()
    with world.Session() as db:                       # make the shop money-free in every other way
        db.get(Job, job_id).payment_status = "unpaid"
        db.commit()
    assert world.check(shop_id).json()["can_erase"] is True
    with world.Session() as db:
        riders.credit_earning(db, a["id"], job_id, shop_id, 8.0)
        db.commit()
    check = world.check(shop_id).json()
    assert check["can_erase"] is False and check["erase_blockers"], check


# ---------------------------------------------------------------------------------------------------------------------
# the database change
# ---------------------------------------------------------------------------------------------------------------------

def _alembic(db_path, *args):
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"
    return r.stdout


def test_the_migration_adds_the_rider_tables_enforces_one_open_withdrawal_and_can_be_undone():
    db = Path(tempfile.mkdtemp()) / "m.db"
    _alembic(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO shops (id, name, slug, owner_email, commission_pct, is_active, open, created_at, signup_status) "
                 "VALUES (1, 'Old Shop', 'old-shop', 'o@x.in', 5.0, 1, 1, '2026-12-01 10:00:00', 'active')")
    conn.commit()
    conn.close()
    _alembic(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"riders", "rider_wallet_entries", "rider_withdrawals"} <= tables
    assert conn.execute("SELECT name FROM shops WHERE id = 1").fetchone() == ("Old Shop",)
    conn.execute("INSERT INTO riders (id, name, phone, upi_id, hashed_password, status, created_at) VALUES (1, 'R', '9876543210', 'r@okbank', 'x', 'active', '2026-12-31 10:00:00')")
    ins = "INSERT INTO rider_withdrawals (rider_id, amount, upi_id, status, requested_at) VALUES (1, 100, 'r@okbank', '%s', '2026-12-31 10:00:00')"
    conn.execute(ins % "requested")
    conn.execute(ins % "paid")
    conn.execute(ins % "paid")                                    # any number of finished ones
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ins % "requested")                           # but never two open at once
    conn.execute("INSERT INTO riders (id, name, phone, upi_id, hashed_password, status, created_at) VALUES (2, 'S', '9876543211', 's@okbank', 'x', 'active', '2026-12-31 10:00:00')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO riders (name, phone, upi_id, hashed_password, status, created_at) VALUES ('T', '9876543210', 't@okbank', 'x', 'active', '2026-12-31 10:00:00')")
    conn.commit()
    conn.close()
    _alembic(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not ({"riders", "rider_wallet_entries", "rider_withdrawals"} & tables)
    assert conn.execute("SELECT name FROM shops WHERE id = 1").fetchone() == ("Old Shop",)
    conn.close()
    assert _alembic(db, "heads").count("(head)") == 1, "there must be exactly one migration head"


# ---------------------------------------------------------------------------------------------------------------------
# the pages (browser only: no app to install)
# ---------------------------------------------------------------------------------------------------------------------

def test_the_rider_page_is_served_and_has_what_a_rider_needs(world):
    page = world.public.get("/rider")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    html = page.text
    js = world.public.get("/static/rider.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    for needle in ("viewport", "/static/rider.js", "/static/theme.css", "Sign in", "Sign up", "UPI"):
        assert needle in html, needle
    src = js.text
    for needle in ("/api/rider/login", "/api/rider/signup", "/api/rider/wallet", "/api/rider/withdraw", "varna_rider_token",
                   "waiting for approval", "can_withdraw", "401"):
        assert needle in src, needle
    assert "innerHTML" not in src or "esc(" in src, "text from the server must be escaped before it goes into the page"


def test_the_admin_page_has_a_riders_section_with_approval_payouts_and_the_two_settings():
    js = (FRONT / "admin.js").read_text(encoding="utf-8")
    html = (FRONT / "admin.html").read_text(encoding="utf-8")
    for needle in ("/api/admin/riders", "/api/admin/rider-withdrawals", "/api/admin/rider-settings", "/paid", "/reject",
                   "/status", "/adjust", "/reset-password", 'data-action="rider-approve"', 'data-action="rider-paid"'):
        assert needle in js, needle
    for needle in ('id="ridersCard"', 'id="riderWithdrawals"', 'id="riderMin"', 'id="riderShare"'):
        assert needle in html, needle
