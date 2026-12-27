from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient

from conftest import funded, new_app, until


MESSAGE = [{"role": "user", "content": "Как понять стоимость запроса?"}]


def start(client, *, model="slop/text", limit="2", key=None, **extra):
    r = client.post("/api/chat", json={
        "model": model, "messages": MESSAGE, "limit_rub": limit, "request_id": key or uuid4().hex, **extra,
    })
    assert r.status_code in {200, 202}
    return r.json()


def fixture(client, model, action):
    assert client.post(f"/__demo/models/{model}", json={"action": action}).status_code == 200


def read(client, order):
    r = client.get("/api/orders/" + order["id"])
    assert r.status_code == 200
    return r.json()


def wait_state(client, order, target):
    def observed():
        row = read(client, order)
        return row if row["status"] == target else None
    return until(observed)


def test_a33_openai_completion_and_method_restrictions(client, stand):
    funded(client, stand[2])
    key = client.post("/api/keys", json={"name": "Fixture API"}).json()["key"]
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": "compatible-fixture"}
    query = {"model": "slop/text", "messages": MESSAGE}
    r = client.post("/v1/chat/completions", json=query, headers=headers)
    repeat = client.post("/v1/chat/completions", json=query, headers=headers)
    assert r.status_code == repeat.status_code == 200 and r.json() == repeat.json()
    answer = r.json()
    assert answer["object"] == "chat.completion" and answer["model"] == "slop/text"
    assert answer["usage"] == {"prompt_tokens": 2_000, "completion_tokens": 1_000, "total_tokens": 3_000}
    assert answer["choices"][0]["message"]["role"] == "assistant"
    assert client.post("/v1/chat/completions", json=query).status_code == 401
    assert client.post("/v1/chat/completions", json={**query, "stream": True}, headers=headers).status_code == 400
    assert client.get("/__demo/models").json()["calls"]["slop/text"] == 1


def test_a34_request_retry_reuses_active_and_completed_result(client, stand):
    funded(client, stand[2])
    fixture(client, "slop/text", "hold")
    one = start(client, key="same-attempt")
    two = start(client, key="same-attempt")
    assert two["id"] == one["id"]
    assert client.get("/api/me").json()["reserved_rub"] == "2.00"
    mismatch = client.post("/api/chat", json={"model": "slop/text", "messages": MESSAGE, "limit_rub": "3", "request_id": "same-attempt"})
    assert mismatch.status_code == 409
    until(lambda: client.get("/__demo/models").json()["calls"].get("slop/text") == 1)
    fixture(client, "slop/text", "release")
    wait_state(client, one, "paid")
    assert start(client, key="same-attempt")["id"] == one["id"]
    assert client.get("/api/me").json()["available_rub"] == "998.65"


def test_a35_two_orders_cannot_spend_the_same_rubles(client, stand):
    user, _ = funded(client, stand[2], "100")
    fixture(client, "slop/race", "hold")
    barrier = Barrier(2)

    def compete(i):
        barrier.wait()
        return start(client, model="slop/race", limit="80", key=f"competing-{i}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        orders = list(pool.map(compete, range(2)))
    accepted = [item for item in orders if item["status"] != "rejected"]
    assert len(accepted) == 1
    wallet = client.get("/api/me").json()
    assert (wallet["balance_rub"], wallet["reserved_rub"], wallet["available_rub"]) == ("100.00", "80.00", "20.00")
    until(lambda: client.get("/__demo/models").json()["calls"].get("slop/race") == 1)
    fixture(client, "slop/race", "release")
    paid = wait_state(client, accepted[0], "paid")
    assert paid["charged_rub"] == "80.00"
    with client.app.state.neuroslop.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ledger WHERE user_id=? AND entry_kind='debit'", (user,)).fetchone()[0] == 1
    wallet = client.get("/api/me").json()
    assert (wallet["available_rub"], wallet["reserved_rub"]) == ("20.00", "0.00")


def test_a36_sufficient_funds_allow_two_orders(client, stand):
    funded(client, stand[2], "200")
    first = start(client, model="slop/race", limit="80")
    second = start(client, model="slop/race", limit="80")
    wait_state(client, first, "paid")
    wait_state(client, second, "paid")
    assert client.get("/api/me").json()["available_rub"] == "40.00"


def test_a07_a37_rate_snapshot_and_unused_reserve(client, stand):
    funded(client, stand[2])
    observed = client.get("/api/models").json()["models"][0]
    fixture(client, "slop/text", "hold")
    begun = start(client, pricing_version=observed["pricing_version"])
    wait_state(client, begun, "running")
    assert client.get("/api/me").json()["reserved_rub"] == "2.00"
    with client.app.state.neuroslop.db.connect(write=True) as conn:
        conn.execute("UPDATE fx_rates SET rate='100' WHERE source='fixture'")
    assert client.get("/api/models").json()["models"][0]["prompt_rub_per_million"] == "300"
    fixture(client, "slop/text", "release")
    after = wait_state(client, begun, "paid")
    assert (after["fx_rate"], after["input_rub"], after["output_rub"], after["charged_rub"]) == ("90", "0.54", "0.81", "1.35")
    assert client.get("/api/me").json()["available_rub"] == "998.65"
    assert client.get("/api/me").json()["reserved_rub"] == "0.00"


def test_a37_zero_cost_and_a46_small_rollup(client, stand):
    funded(client, stand[2])
    free = start(client, model="slop/free")
    tiny = start(client, model="slop/tiny")
    assert wait_state(client, free, "paid")["charged_rub"] == "0.00"
    assert wait_state(client, tiny, "paid")["charged_rub"] == "0.00027"
    quotes = {item["id"]: item for item in client.get("/api/models").json()["models"]}
    assert quotes["slop/tiny"]["spent_today_rub"] == "0.00027"
    assert quotes["slop/free"]["spent_today_rub"] == "0.00"


def test_a38_invalid_usage_times_out_without_debit(client, stand):
    funded(client, stand[2])
    fixture(client, "slop/text", "missing_usage")
    order = start(client)
    wait_state(client, order, "uncertain")
    client.post("/__demo/clock", json={"advance_seconds": 301})
    after = wait_state(client, order, "unconfirmed")
    assert after["charged_rub"] == "0.00"
    assert client.get("/api/me").json()["available_rub"] == "1000.00"


def test_a39_cost_over_reserve_goes_to_review(client, stand):
    funded(client, stand[2])
    fixture(client, "slop/text", "over_limit")
    result = wait_state(client, start(client), "review")
    assert result["charged_rub"] == result["reserved_rub"] == "0.00"
    assert client.get("/__demo/models").json()["calls"]["slop/text"] == 1


def test_a40_model_refusal_releases_immediately(client, stand):
    funded(client, stand[2])
    fixture(client, "slop/text", "fail")
    after = wait_state(client, start(client), "failed")
    assert after["charged_rub"] == after["reserved_rub"] == "0.00"
    assert client.get("/api/me").json()["available_rub"] == "1000.00"


def test_a41_saved_usage_is_charged_once_after_restart(stand):
    app = new_app(stand)
    from conftest import signup, topup, webhook
    with TestClient(app) as c:
        _, credentials = signup(c)
        payment = topup(c)
        stand[2].settle(payment["provider_id"])
        webhook(c, payment["provider_id"])
        fixture(c, "slop/text", "hold")
        order = start(c)
        wait_state(c, order, "running")
    app.state.neuroslop.orders.record_result(order["id"], "slop/text", {
        "model": "slop/text", "choices": [{"message": {"content": "Сохранённый результат"}}],
        "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
    })
    stand[1].offset += 301
    for _ in range(2):
        with TestClient(new_app(stand)) as c:
            assert c.post("/api/auth/login", json=credentials).status_code == 200
            assert wait_state(c, order, "paid")["charged_rub"] == "1.35"
            assert c.get("/api/me").json()["available_rub"] == "998.65"


def test_a41_ruble_hold_expiry_prevents_late_debit(client, stand):
    funded(client, stand[2])
    fixture(client, "slop/text", "hold")
    order = start(client)
    wait_state(client, order, "running")
    client.post("/__demo/clock", json={"advance_seconds": 301})
    wait_state(client, order, "unconfirmed")
    fixture(client, "slop/text", "release")
    assert client.get("/api/me").json()["available_rub"] == "1000.00"
    assert read(client, order)["charged_rub"] == "0.00"


def test_a42_live_mode_is_off_by_default_and_stale_price_refused(client, stand):
    funded(client, stand[2])
    r = client.post("/api/chat", json={"model": "slop/text", "messages": MESSAGE, "live": True, "limit_usd": "1"})
    assert r.status_code == 403
    r = client.post("/api/chat", json={"model": "slop/text", "messages": MESSAGE, "pricing_version": "expired"})
    assert r.status_code == 409
    assert not client.get("/__demo/models").json()["calls"]


def new_live_app(stand, budget):
    return new_app(stand, live_enabled=True, fx_mode="cbr", live_budget=budget, openrouter_key="fixture-only")


def live_args():
    return {"model": "test/model", "live": True, "limit_usd": "0.01", "max_tokens": 32}


def test_a43_live_budget_reserves_across_accounts(stand):
    gateway = stand[2]
    gateway.metadata_status = 404
    with TestClient(new_live_app(stand, "0.003")) as c:
        funded(c, gateway)
        one = start(c, **live_args())
        wait_state(c, one, "uncertain")
        c.post("/api/auth/logout")
        funded(c, gateway)
        two = start(c, **live_args())
        assert two["status"] == "rejected" and two["reason_code"] == "insufficient_usd"
        assert gateway.calls.count(("POST", "/api/v1/chat/completions")) == 1


def test_a44_generation_header_allows_late_usd_reconciliation(stand):
    gateway = stand[2]
    gateway.metadata_status = 404
    with TestClient(new_live_app(stand, "0.01")) as c:
        funded(c, gateway)
        order = start(c, **live_args())
        uncertain = wait_state(c, order, "uncertain")
        assert uncertain["usd_status"] == "checking" and uncertain["reserved_rub"] == "2.00"
        until(lambda: gateway.calls.count(("GET", "/api/v1/generation")) >= 1)
        c.post("/__demo/clock", json={"advance_seconds": 301})
        wait_state(c, order, "unconfirmed")
        gateway.metadata_status = 200
        c.post("/__demo/clock", json={"advance_seconds": 60})
        until(lambda: read(c, order)["usd_status"] == "settled")
        assert read(c, order)["charged_usd"] == "0.0015"
        assert read(c, order)["charged_rub"] == "0.00"
        assert gateway.calls.count(("POST", "/api/v1/chat/completions")) == 1


def test_a45_missing_header_keeps_hold_until_matching_session(stand):
    import asyncio
    from neuroslop.orders import Orders

    gateway = stand[2]
    original = gateway.__class__.__call__
    import httpx

    def without_id(req):
        if req.url.path.endswith("/chat/completions"):
            raise httpx.ReadTimeout("fixture interrupted before headers")
        return original(gateway, req)

    cfg, clock, _ = stand
    with TestClient(new_live_app((cfg, clock, without_id), "0.01")) as c:
        funded(c, gateway)
        order = start(c, **live_args())
        wait_state(c, order, "uncertain")
        assert read(c, order)["usd_status"] == "manual"
        assert Decimal(c.get("/api/me").json()["live_available_usd"]) < Decimal("0.01")
        s = c.app.state.neuroslop
        found = Orders(s.db, s.clock, s.settings, s.catalog, s.orders.http)
        with s.db.connect() as conn:
            session = conn.execute("SELECT session_id FROM orders WHERE id=?", (order["id"],)).fetchone()[0]
        gateway.metadata = {"id": "gen-found", "session_id": "wrong-session", "total_cost": 0.001}
        assert not asyncio.run(found.resolve_manual(order["id"], "gen-found"))
        gateway.metadata["session_id"] = session
        assert asyncio.run(found.resolve_manual(order["id"], "gen-found"))
        assert not asyncio.run(found.resolve_manual(order["id"], "gen-found"))
        assert read(c, order)["charged_usd"] == "0.001"


def test_a58_chat_submissions_are_independent_while_api_accepts_explicit_messages(client, stand):
    funded(client, stand[2])
    first_messages = [{"role": "user", "content": "Первый вопрос"}]
    second_messages = [{"role": "user", "content": "Другой вопрос"}]
    explicit = first_messages + [{"role": "assistant", "content": "Тестовый ответ"}] + second_messages
    invalid = client.post("/api/chat", json={"model": "slop/text", "messages": explicit})
    assert invalid.status_code == 400
    assert not client.get("/__demo/models").json()["calls"]

    first = start(client, key="chat-turn-one", messages=first_messages)
    assert wait_state(client, first, "paid")["charged_rub"] == "1.35"
    second = start(client, key="chat-turn-two", messages=second_messages)
    assert wait_state(client, second, "paid")["charged_rub"] == "1.35"
    assert first["id"] != second["id"]
    assert start(client, key="chat-turn-one", messages=first_messages)["id"] == first["id"]
    assert client.get("/__demo/models").json()["calls"]["slop/text"] == 2
    assert Decimal(client.get("/api/me").json()["available_rub"]) == Decimal("997.30")

    key = client.post("/api/keys", json={"name": "Explicit messages"}).json()["key"]
    answer = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                         json={"model": "slop/text", "messages": explicit})
    assert answer.status_code == 200 and answer.json()["choices"][0]["message"]["role"] == "assistant"
