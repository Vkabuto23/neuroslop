from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
import sqlite3
from fastapi.testclient import TestClient

from conftest import new_app, signup, topup, until, webhook


def ledger(client, user):
    with client.app.state.neuroslop.db.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT entry_kind,delta,source,provider_key FROM ledger WHERE user_id=? ORDER BY id", (user,)
        )]


def request_reconcile(client):
    assert client.post("/__demo/reconcile", json={"run": True, "enabled": False}).status_code == 200


def test_a18_request_identity_preserves_original(client, stand):
    signup(client)
    a = topup(client, "1000.00", "same-click")
    b = topup(client, "1000", "same-click")
    assert a["id"] == b["id"]
    assert a["provider_id"] == b["provider_id"]
    assert client.post("/api/topups", json={"amount": "500", "request_id": "same-click"}).status_code == 409
    assert len(stand[2].payments) == 1


def test_a19_lost_create_response_checks_original(client, stand):
    signup(client)
    _, clock, gateway = stand
    gateway.lose_create = True
    a = topup(client, key="interrupted")
    assert a["status"] == "checking" and a["provider_id"] is None
    assert client.get("/api/me").json()["available_rub"] == "0.00"
    original = next(iter(gateway.payments))
    clock.offset += 3
    done = until(lambda: (r if r["provider_id"] else None) if (r := client.get("/api/topups/" + a["id"]).json()) else None)
    assert done["provider_id"] == original
    assert len(gateway.payments) == 1 and len(gateway.keys) == 1


def test_a20_webhook_checks_payment_before_credit(client, stand):
    user, _ = signup(client)
    a = topup(client)
    pid = a["provider_id"]
    stand[2].settle(pid)
    # Deliberately different event metadata. The server uses the authenticated GET.
    assert webhook(client, pid, amount={"value": "9999.99", "currency": "USD"}).status_code == 200
    assert webhook(client, pid).status_code == 200
    assert client.get("/api/me").json()["available_rub"] == "1000.00"
    assert ledger(client, user) == [{"entry_kind": "credit", "delta": 10**12, "source": "webhook", "provider_key": "local:demo-shop:" + pid}]


@pytest.mark.parametrize("provider_status,paid,expected", [
    ("pending", False, "pending"), ("waiting_for_capture", True, "pending"), ("canceled", False, "canceled"),
])
def test_a21_pending_and_canceled_do_not_credit(client, stand, provider_status, paid, expected):
    user, _ = signup(client)
    a = topup(client)
    pid = a["provider_id"]
    stand[2].payments[pid].update(status=provider_status, paid=paid, cancellation_details={"reason": "insufficient_funds"})
    assert webhook(client, pid, "payment.canceled").status_code == 200
    row = client.get("/api/topups/" + a["id"]).json()
    assert row["status"] == expected
    if expected == "canceled":
        assert row["reason_code"] == "insufficient_funds"
    assert ledger(client, user) == [] and client.get("/api/me").json()["available_rub"] == "0.00"


@pytest.mark.parametrize("patch", [
    {"amount": {"value": "999.99", "currency": "RUB"}},
    {"amount": {"value": "1000.00", "currency": "USD"}},
    {"test": False}, {"recipient": {"account_id": "other-shop", "gateway_id": "x"}},
    {"metadata": {"topup_id": "somewhere-else"}}, {"id": "different-id"},
])
def test_a22_refuses_incorrect_authentic_payment(client, stand, patch):
    user, _ = signup(client)
    a = topup(client)
    stand[2].settle(a["provider_id"], **patch)
    assert webhook(client, a["provider_id"]).status_code == 200
    assert ledger(client, user) == []
    with client.app.state.neuroslop.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_issues").fetchone()[0] == 1


def test_a23_temporary_failure_persists_retry(client, stand):
    user, _ = signup(client)
    a = topup(client)
    pid = a["provider_id"]
    _, clock, gateway = stand
    gateway.settle(pid)
    gateway.get_status = 503
    assert webhook(client, pid).status_code == 503
    assert ledger(client, user) == []
    with client.app.state.neuroslop.db.connect() as conn:
        assert conn.execute("SELECT provider_id FROM payment_checks").fetchone()[0] == pid
    gateway.get_status = 200
    clock.offset += 4
    until(lambda: client.get("/api/topups/" + a["id"]).json()["status"] == "credited")
    assert len(ledger(client, user)) == 1


def test_a24_conflicting_sources_contend_for_one_posting(client, stand):
    uid, _ = signup(client)
    a = topup(client)
    pid = a["provider_id"]
    stand[2].settle(pid)
    barrier = Barrier(8)
    payments = client.app.state.neuroslop.payments

    def apply(i):
        barrier.wait()
        return payments.apply_verified(pid, stand[2].payments[pid], "webhook" if i % 2 else "reconcile")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(apply, range(8)))
    assert sum(results) == 1 and len(ledger(client, uid)) == 1


def test_a25_atomic_rollback_between_posting_and_wallet(client, stand):
    uid, _ = signup(client)
    a = topup(client)
    pid = a["provider_id"]
    stand[2].settle(pid)
    s = client.app.state.neuroslop
    with s.db.connect(write=True) as conn:
        conn.execute("""CREATE TRIGGER stop_posting BEFORE UPDATE OF balance ON wallets
                        BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        s.payments.apply_verified(pid, stand[2].payments[pid], "webhook")
    assert not ledger(client, uid) and client.get("/api/me").json()["balance_rub"] == "0.00"
    with s.db.connect(write=True) as conn:
        conn.execute("DROP TRIGGER stop_posting")
    assert webhook(client, pid).status_code == 200 and len(ledger(client, uid)) == 1


@pytest.mark.parametrize("amount", ["1.00", "10.00", "1000.00"])
def test_a26_committed_credit_survives_lost_ack_and_repeat(client, stand, monkeypatch, amount):
    uid, _ = signup(client)
    a = topup(client, amount)
    pid = a["provider_id"]
    stand[2].settle(pid)
    payments = client.app.state.neuroslop.payments
    verify_and_post = payments.webhook

    async def lose_ack(data):
        await verify_and_post(data)
        raise ConnectionResetError("Fixture lost the response after commit")

    with monkeypatch.context() as boundary:
        boundary.setattr(payments, "webhook", lose_ack)
        with pytest.raises(ConnectionResetError, match="after commit"):
            webhook(client, pid)

    assert client.get("/api/me").json()["available_rub"] == amount
    committed = ledger(client, uid)
    assert [row["source"] for row in committed] == ["webhook"]
    prior_run = payments.diagnostics().get("run_id")
    request_reconcile(client)
    assert webhook(client, pid).status_code == 200
    assert webhook(client, pid).status_code == 200

    def finished_sweep():
        sweep = payments.diagnostics()
        return sweep.get("run_id") != prior_run and sweep["pages"] > 0 and sweep["pending"] == 0

    until(finished_sweep)
    assert ledger(client, uid) == committed
    assert client.get("/api/me").json()["available_rub"] == amount


def test_a27_partial_list_never_advances_checkpoint(client, stand):
    user, _ = signup(client)
    gateway = stand[2]
    wanted = [topup(client, "10.00") for _ in range(5)]
    for row in wanted:
        gateway.settle(row["provider_id"])
    gateway.list_fail_cursor = "2"
    request_reconcile(client)
    until(lambda: client.get("/__demo/reconcile").json()["last_error"])
    assert client.get("/__demo/reconcile").json()["checkpoint"] is None
    gateway.list_fail_cursor = None
    request_reconcile(client)
    until(lambda: len(ledger(client, user)) == 5)
    result = client.get("/__demo/reconcile").json()
    assert result["pages"] == 3 and result["checkpoint"] is not None
    assert {r["provider_key"].split(":")[-1] for r in ledger(client, user)} == {p["provider_id"] for p in wanted}


def test_a28_old_pending_is_read_even_if_list_omits_it(client, stand):
    user, _ = signup(client)
    a = topup(client)
    request_reconcile(client)
    until(lambda: client.get("/__demo/reconcile").json()["checkpoint"])
    payment = stand[2].payments[a["provider_id"]]
    stand[2].settle(a["provider_id"])
    stand[1].offset += 900
    # The fresh list can't see this old creation. Its persisted ID must still be checked.
    stand[2].payments.pop(a["provider_id"])
    payments = client.app.state.neuroslop.payments
    real_get = payments.operator.get
    async def detail(pid):
        return payment if pid == a["provider_id"] else await real_get(pid)
    payments.operator.get = detail
    request_reconcile(client)
    until(lambda: len(ledger(client, user)) == 1)
    assert ledger(client, user)[0]["source"] == "reconcile"


def test_a29_two_candidate_ids_do_not_award_two_credits(client, stand):
    uid, _ = signup(client)
    stand[2].lose_create = True
    a = topup(client)
    old = next(iter(stand[2].payments))
    new = str(uuid4())
    stand[2].settle(old)
    stand[2].payments[new] = {**stand[2].payments[old], "id": new}
    request_reconcile(client)
    until(lambda: client.get("/api/topups/" + a["id"]).json()["status"] == "conflict")
    assert ledger(client, uid) == []


def test_a30_startup_restores_missed_payment(stand):
    gateway = stand[2]
    with TestClient(new_app(stand)) as c:
        user, creds = signup(c)
        p = topup(c)
    gateway.settle(p["provider_id"])
    with TestClient(new_app(stand, reconcile_interval=0.25)) as c:
        assert c.post("/api/auth/login", json=creds).status_code == 200
        until(lambda: c.get("/api/topups/" + p["id"]).json()["status"] == "credited")
        assert ledger(c, user)[0]["source"] == "reconcile"
        assert c.get("/api/me").json()["available_rub"] == "1000.00"


@pytest.mark.parametrize("confirmed", [True, False])
def test_a52_official_profile_validates_test_store_before_post(stand, confirmed):
    stand[2].test_store = confirmed
    with TestClient(new_app(stand, payments_mode="test", payments_url="https://operator.test/v3")) as c:
        signup(c)
        row = topup(c)
        assert row["operator_name"] == "ЮKassa"
        assert ("POST", "/v3/payments") in stand[2].calls if confirmed else ("POST", "/v3/payments") not in stand[2].calls


@pytest.mark.parametrize("bad_confirmation", ["missing", "api_address", "wrong_host", "wrong_id"])
def test_a57_only_public_checkout_is_exposed_and_recovers_on_the_same_payment(stand, bad_confirmation):
    settings, clock, operator = stand
    origin = "http://localhost:8031"
    restored = False

    def gateway(request):
        response = operator(request)
        path = request.url.path
        has_payment = (request.method == "POST" and path == "/v3/payments") or path.startswith("/v3/payments/")
        if response.status_code != 200 or not has_payment:
            return response
        payment = response.json()
        checkout_path = "/checkout/" + payment["id"]
        address = origin + checkout_path
        if not restored:
            address = {
                "missing": None,
                "api_address": "http://xkassa:8000" + checkout_path,
                "wrong_host": "http://localhost:8032" + checkout_path,
                "wrong_id": origin + "/checkout/" + str(uuid4()),
            }[bad_confirmation]
        payment["confirmation"]["confirmation_url"] = address
        return httpx.Response(200, json=payment)

    app = new_app((settings, clock, gateway), xkassa_public_url=origin)
    with TestClient(app) as c:
        user, _ = signup(c)
        saved = topup(c, key="same-checkout-attempt")
        payment_id = saved["provider_id"]
        assert saved["status"] == "checking" and saved["confirmation_url"] is None
        assert c.get("/api/me").json()["available_rub"] == "0.00"
        assert topup(c, key="same-checkout-attempt")["id"] == saved["id"]

        restored = True
        request_reconcile(c)
        path = "/api/topups/" + saved["id"]

        def reopenable():
            row = c.get(path).json()
            return row if row["confirmation_url"] else None

        ready = until(reopenable)
        assert ready["confirmation_url"] == origin + "/checkout/" + payment_id
        assert ready["id"] == saved["id"] and ready["status"] == "pending"
        assert operator.calls.count(("POST", "/v3/payments")) == 1
        assert ledger(c, user) == []

        # A saved link from an obsolete origin cannot be offered to the browser either.
        with app.state.neuroslop.db.connect(write=True) as conn:
            conn.execute("UPDATE topups SET confirmation_url=? WHERE id=?",
                         ("http://localhost:8001/checkout/" + payment_id, saved["id"]))
        assert c.get(path).json()["confirmation_url"] is None
