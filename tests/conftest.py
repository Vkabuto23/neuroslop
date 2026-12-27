from __future__ import annotations

import copy
import json
import time
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from neuroslop.app import create_app
from neuroslop.config import Clock, Settings, iso_time


class FixtureGateway:
    def __init__(self, clock):
        self.clock = clock
        self.payments = {}
        self.keys = {}
        self.calls = []
        self.lose_create = False
        self.get_status = 200
        self.list_fail_cursor = None
        self.test_store = True
        self.cbr_status = 200
        self.metadata_status = 200
        self.metadata = {}
        self.key_remaining = "0.01"
        self.complete_live = False

    def __call__(self, req):
        path = req.url.path
        self.calls.append((req.method, path))
        if path.endswith("/XML_daily.asp"):
            date = req.url.params["date_req"].replace("/", ".")
            return httpx.Response(self.cbr_status, content=f'<ValCurs Date="{date}"><Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>90,0000</Value></Valute></ValCurs>'.encode())
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{
                "id": "test/model", "name": "Fixture", "context_length": 1000,
                "top_provider": {"max_completion_tokens": 500},
                "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                "pricing": {"prompt": "0.000002", "completion": "0.000006"},
            }]})
        if path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit": 1, "limit_remaining": self.key_remaining}})
        if path.endswith("/generation"):
            return httpx.Response(self.metadata_status, json={"data": self.metadata})
        if path.endswith("/chat/completions"):
            session = req.headers["x-session-id"]
            gen = "gen-fixture-" + session[:12]
            self.metadata = {"id": gen, "session_id": session, "total_cost": 0.0015}
            result = {
                "id": gen, "model": "test/model",
                "choices": [{"message": {"content": "Тестовый ответ"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0015},
            }
            if self.complete_live:
                return httpx.Response(200, json=result, headers={"X-Generation-Id": gen})
            async def interrupted():
                yield b'{"'
                raise httpx.ReadTimeout("fixture interrupted")
            return httpx.Response(200, stream=AsyncChunks(interrupted), headers={"X-Generation-Id": gen})
        if path == "/v3/me":
            return httpx.Response(200, json={"test": self.test_store, "account_id": "demo-shop"})
        if path == "/v3/payments" and req.method == "POST":
            key = req.headers["idempotence-key"]
            if key not in self.keys:
                pid = str(uuid4())
                data = json.loads(req.content)
                self.payments[pid] = {
                    "id": pid, "amount": data["amount"], "metadata": data["metadata"],
                    "recipient": {"account_id": "demo-shop", "gateway_id": "demo-gateway"},
                    "status": "pending", "paid": False, "test": True, "created_at": iso_time(self.clock.now()),
                    "confirmation": {"type": "redirect", "confirmation_url": "http://localhost:8001/checkout/" + pid},
                }
                self.keys[key] = copy.deepcopy(self.payments[pid])
            if self.lose_create:
                self.lose_create = False
                raise httpx.ReadTimeout("fixture lost create response")
            return httpx.Response(200, json=self.keys[key])
        if path == "/v3/payments":
            cursor = req.url.params.get("cursor")
            if cursor is not None and cursor == self.list_fail_cursor:
                return httpx.Response(503)
            rows = list(reversed(list(self.payments.values())))
            limit, start = int(req.url.params["limit"]), int(cursor or 0)
            page = {"type": "list", "items": rows[start:start + limit]}
            if len(rows) > start + limit:
                page["next_cursor"] = str(start + limit)
            return httpx.Response(200, json=page)
        if path.startswith("/v3/payments/"):
            p = self.payments.get(path.rsplit("/", 1)[-1])
            return httpx.Response(self.get_status if p else 404, json=p or {})
        raise AssertionError(f"Unexpected fixture path {path}")

    def settle(self, pid, status="succeeded", **kwargs):
        self.payments[pid].update(status=status, paid=status == "succeeded", **kwargs)


class AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, generate):
        self.generate = generate

    async def __aiter__(self):
        async for part in self.generate():
            yield part


@pytest.fixture
def stand(tmp_path):
    clock = Clock()
    gateway = FixtureGateway(clock)
    config = Settings(
        db_path=str(tmp_path / "store.sqlite3"), payments_url="http://operator.test/v3",
        reconcile_interval=0, reconcile_page_size=2, demo_delay=0.01,
    )
    return config, clock, gateway


def new_app(stand, **changes):
    config, clock, gateway = stand
    app = create_app(replace(config, **changes), clock=clock, transport=httpx.MockTransport(gateway))
    return app


@pytest.fixture
def client(stand):
    app = new_app(stand)
    with TestClient(app) as c:
        yield c


def signup(client, prefix="fixture"):
    login = {"email": f"{prefix}-{uuid4().hex}@example.test", "password": uuid4().hex}
    r = client.post("/api/auth/register", json=login)
    assert r.status_code == 201
    return r.json()["id"], login


def topup(client, amount="1000.00", key=None):
    r = client.post("/api/topups", json={"amount": amount, "request_id": key or uuid4().hex})
    assert r.status_code in {201, 202}
    return r.json()


def webhook(client, pid, event="payment.succeeded", **data):
    return client.post("/webhooks/payments", json={"type": "notification", "event": event, "object": {"id": pid, **data}})


def until(predicate, seconds=4):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.03)
    pytest.fail("The expected state did not become visible before the deadline")


def funded(client, gateway, amount="1000.00"):
    user, _ = signup(client)
    p = topup(client, amount)
    gateway.settle(p["provider_id"])
    assert webhook(client, p["provider_id"]).status_code == 200
    return user, p
