from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from neuroslop.auth import SESSION_COOKIE, token_hash
from neuroslop.catalog import MOSCOW, Rate, parse_cbr, parse_models
from neuroslop.money import Problem, calculate, format_units, rub_amount

from conftest import new_app, signup, until


@pytest.mark.parametrize("value", [0, -1, "1.001", "NaN", "Infinity", "", [], "1000000.01", True, "1e90"])
def test_a02_reject_bad_rub(value):
    with pytest.raises(Problem):
        rub_amount(value, topup=True)


def test_a03_exact_parts_and_round_once():
    a, b, cost = calculate(2000, 1000, "0.00027", "0.00081")
    assert (a, b, format_units(cost)) == (Decimal("0.54"), Decimal("0.81"), "1.35")
    assert format_units(calculate(1, 0, "0.00027", "0")[2]) == "0.00027"
    assert format_units(calculate(1, 0, "0.00027", "0")[2] * 100) == "0.027"
    assert calculate(1, 1, "0.0000000004", "0.0000000004")[2] == 1


def test_a04_cbr_cache_survives_restart_and_rollover(stand):
    _, clock, gateway = stand
    clock.offset += datetime(2026, 12, 27, 23, 55, tzinfo=MOSCOW).timestamp() - clock.now()
    with TestClient(new_app(stand, fx_mode="cbr")) as c:
        _, credentials = signup(c)
        first = c.get("/api/models").json()
        assert first["fx"]["date"] == "2026-12-27"
        assert first["models"][0]["prompt_rub_per_million"] == "270"
    with TestClient(new_app(stand, fx_mode="cbr")) as c:
        assert c.post("/api/auth/login", json=credentials).status_code == 200
        assert c.get("/api/models").json()["fx"]["date"] == "2026-12-27"
        assert [p for _, p in gateway.calls if p.endswith("XML_daily.asp")].count("/scripts/XML_daily.asp") == 1
        clock.offset += 600
        next_day = c.get("/api/models").json()
        assert next_day["fx"]["date"] == "2026-12-28"
        assert [p for _, p in gateway.calls if p.endswith("XML_daily.asp")].count("/scripts/XML_daily.asp") == 2


def test_a05_nominal_and_effective_date():
    x = b'<ValCurs Date="25.12.2026"><Valute><CharCode>USD</CharCode><Nominal>10</Nominal><Value>900,0000</Value></Valute></ValCurs>'
    assert parse_cbr(x, "2026-12-27") == Rate("2026-12-27", "2026-12-25", "90", "cbr")


def test_a05_rate_failure_is_visible_without_fake_price(stand):
    stand[2].cbr_status = 503
    with TestClient(new_app(stand, fx_mode="cbr")) as c:
        signup(c)
        failed = c.get("/api/models").json()
        assert failed["fx"]["rate"] is None and not failed["models"]
        assert failed["error"]
        assert c.post("/api/topups", json={"amount": "5.00"}).status_code == 201
        stand[2].cbr_status = 200
        c.post("/__demo/clock", json={"advance_seconds": 31})
        until(lambda: c.get("/api/models").json()["models"])


def test_a06_catalog_keeps_only_predictable_text_tariffs():
    fixed = {
        "id": "plain/text", "context_length": 1000,
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
        "pricing": {"prompt": "0.000002", "completion": "0.000006"},
    }
    dynamic = {**fixed, "id": "dynamic/text", "pricing": {**fixed["pricing"], "overrides": [{"condition": 1}]}}
    tool = {**fixed, "id": "tool/text", "pricing": {**fixed["pricing"], "request": "0.01"}}
    image = {**fixed, "id": "image/model", "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}}
    free = {**fixed, "id": "free/text", "pricing": {"prompt": "0", "completion": "0"}}
    q = parse_models({"data": [fixed, dynamic, image, tool, free]}, Rate("day", "day", "90", "fixture"))
    assert set(q) == {"plain/text", "free/text"}
    assert q["plain/text"].view(0)["completion_rub_per_million"] == "810"


def test_a31_session_lifecycle_and_hash(client):
    user, credentials = signup(client)
    auth = client.app.state.neuroslop.auth
    with auth.db.connect() as conn:
        hashed = conn.execute("SELECT password_hash FROM users WHERE id=?", (user,)).fetchone()[0]
        assert hashed.startswith("$argon2id$")
        assert credentials["password"] not in hashed
        session_hash = conn.execute("SELECT token_hash FROM sessions WHERE user_id=?", (user,)).fetchone()[0]
        assert session_hash == token_hash(client.cookies.get(SESSION_COOKIE))
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/me").status_code == 401
    assert client.post("/api/auth/login", json={**credentials, "password": "invalid-fixture"}).status_code == 401
    assert client.post("/api/auth/login", json=credentials).status_code == 200
    client.post("/__demo/clock", json={"advance_seconds": 86_401})
    assert client.get("/api/me").status_code == 401


def test_a32_key_is_one_time_and_can_be_revoked(client):
    user, _ = signup(client)
    key = client.post("/api/keys", json={"name": "Fixture"}).json()
    assert key["key"].startswith("ns_")
    assert "key" not in client.get("/api/keys").json()["items"][0]
    with client.app.state.neuroslop.db.connect() as conn:
        stored = conn.execute("SELECT token_hash FROM api_keys WHERE user_id=?", (user,)).fetchone()[0]
        assert stored == token_hash(key["key"])
    assert client.delete("/api/keys/" + key["id"]).status_code == 204
    failed = client.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer " + key["key"]})
    assert failed.status_code == 401 and failed.json()["error"]["code"] == "invalid_api_key"


def test_a32_user_boundaries_and_csrf(client):
    _, ra = signup(client)
    key = client.post("/api/keys", json={"name": "A"}).json()["id"]
    a = client.post("/api/topups", json={"amount": "10.00"}).json()
    assert client.post("/api/topups", json={"amount": "10"}, headers={"origin": "http://elsewhere.test"}).status_code == 403
    client.post("/api/auth/logout")
    signup(client)
    assert client.get("/api/topups/" + a["id"]).status_code == 404
    assert client.delete("/api/keys/" + key).status_code == 404
    assert client.get("/api/history").json()["items"] == []
    assert client.post("/api/auth/login", json=ra).status_code == 200
    assert client.get("/api/topups/" + a["id"]).status_code == 200
