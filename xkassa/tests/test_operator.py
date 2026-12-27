import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from xkassa.app import create_app, dispatch_once
from xkassa.config import Config
from xkassa.contract import DAY_US, iso_time, parse_payment
from xkassa.store import Store


class Clock:
    def __init__(self) -> None:
        self.seconds = 1_798_350_000.0

    def __call__(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class OperatorTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.clock = Clock()
        self.config = Config(db_path=Path(temp) / "operator.sqlite3")
        self.app = create_app(self.config, clock=self.clock, run_dispatcher=False)
        self.client = self.enterContext(TestClient(self.app))
        self.auth = (self.config.shop_id, self.config.secret)

    def body(self, amount: str = "1000.00", *, tag: str = "demo-topup") -> dict:
        return {
            "amount": {"value": amount, "currency": "RUB"},
            "capture": True,
            "confirmation": {
                "type": "redirect",
                "return_url": f"http://localhost:8000/topups/{tag}",
            },
            "metadata": {"topup_id": tag},
            "description": "Тестовое пополнение",
        }

    def create(self, key: str | None = None, body: dict | None = None) -> httpx.Response:
        return self.client.post(
            "/v3/payments", headers={"Idempotence-Key": key or str(uuid4())},
            auth=self.auth, json=self.body() if body is None else body,
        )

    def pay(self, payment_id: str, final_digit: int = 1, action: str = "pay") -> httpx.Response:
        return self.client.post(
            f"/checkout/{payment_id}",
            data={"card_number": f"0000 0000 0000 000{final_digit}", "expiry": "12/39",
                  "cvc": "000", "action": action},
            follow_redirects=False,
        )

    def hook(self, payment_id: str) -> dict:
        return self.client.get(f"/__demo/hooks/{payment_id}").json()

    def get(self, payment_id: str) -> dict:
        return self.client.get(f"/v3/payments/{payment_id}", auth=self.auth).json()

    def _deliver(self, response_codes: list[int | Exception], sent: list[dict]) -> int:
        def fake_recipient(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content))
            result = response_codes.pop(0)
            if isinstance(result, Exception):
                raise result
            return httpx.Response(result)

        async def run() -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake_recipient)) as http:
                return await dispatch_once(http, self.app.state.store)

        return asyncio.run(run())

    def test_create_and_successful_checkout_expose_a_durable_receipt(self):
        created = self.create()
        self.assertEqual(created.status_code, 200)
        payment = created.json()
        payment_id = payment["id"]
        self.assertEqual(payment["status"], "pending")
        self.assertTrue(payment["test"])
        self.assertFalse(payment["paid"])
        self.assertEqual(payment["amount"], {"value": "1000.00", "currency": "RUB"})
        self.assertEqual(payment["recipient"]["account_id"], self.config.shop_id)
        self.assertEqual(payment["confirmation"]["confirmation_url"], f"{self.config.public_url}/checkout/{payment_id}")
        checkout = self.client.get(f"/checkout/{payment_id}")
        self.assertEqual(checkout.status_code, 200)
        self.assertEqual(checkout.headers["referrer-policy"], "same-origin")
        self.assertIn("Карта с балансом", checkout.text)
        self.assertIn("Карта без средств", checkout.text)

        paid = self.pay(payment_id)
        self.assertEqual(paid.status_code, 303)
        receipt = self.client.get(paid.headers["location"])
        self.assertIn("Оплата прошла", receipt.text)
        self.assertIn("http://localhost:8000/topups/demo-topup", receipt.text)
        current = self.get(payment_id)
        self.assertTrue(current["paid"])
        self.assertEqual(current["status"], "succeeded")
        self.assertIn("captured_at", current)
        self.assertEqual(current["payment_method"]["card"]["last4"], "0001")
        self.assertEqual(self.hook(payment_id)["event"], "payment.succeeded")
        raw = self.app.state.store.checkout(payment_id)
        self.assertNotIn("card_number", raw.keys())
        self.assertNotIn("cvc", raw.keys())

    def test_insufficient_card_and_cancel_are_final(self):
        low = self.create().json()["id"]
        self.assertEqual(self.pay(low, 2).status_code, 303)
        receipt = self.client.get(f"/checkout/{low}")
        self.assertIn("Недостаточно средств на тестовой карте", receipt.text)
        low_payment = self.get(low)
        self.assertEqual(low_payment["status"], "canceled")
        self.assertFalse(low_payment["paid"])
        self.assertEqual(low_payment["cancellation_details"], {
            "party": "payment_network", "reason": "insufficient_funds",
        })
        self.assertEqual(self.hook(low)["event"], "payment.canceled")
        self.pay(low, 1)
        self.assertEqual(self.get(low), low_payment)

        other = self.create().json()["id"]
        self.assertEqual(self.pay(other, action="cancel").status_code, 303)
        self.assertEqual(self.get(other)["cancellation_details"], {
            "party": "merchant", "reason": "canceled_by_merchant",
        })
        self.assertEqual(self.hook(other)["event"], "payment.canceled")

    def test_invalid_card_leaves_the_payment_pending(self):
        pid = self.create().json()["id"]
        response = self.client.post(f"/checkout/{pid}", data={
            "card_number": "example", "expiry": "12/39", "cvc": "000", "action": "pay",
        })
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("example", response.text)
        self.assertEqual(self.get(pid)["status"], "pending")
        self.assertEqual(self.hook(pid)["state"], "not_scheduled")

    def test_idempotence_snapshot_and_24_hour_window_across_restart(self):
        first = self.create("same-key").json()
        self.pay(first["id"])
        incompatible = self.create("same-key", self.body("2.00"))
        self.assertEqual(incompatible.status_code, 400)
        self.assertEqual(incompatible.json()["parameter"], "Idempotence-Key")
        self.assertEqual(len(self.client.get("/v3/payments", auth=self.auth).json()["items"]), 1)
        self.clock.advance(86_399)

        restarted = create_app(self.config, clock=self.clock, run_dispatcher=False)
        with TestClient(restarted) as new_client:
            def replay():
                return new_client.post("/v3/payments", json=self.body(), auth=self.auth,
                                       headers={"Idempotence-Key": "same-key"}).json()

            self.assertEqual(replay(), first)
            self.assertEqual(new_client.get(
                f"/v3/payments/{first['id']}", auth=self.auth
            ).json()["status"], "succeeded")
            self.clock.advance(1)
            self.assertNotEqual(replay()["id"], first["id"])

    def test_concurrent_replays_generate_one_payment(self):
        parsed = parse_payment(self.body())
        with ThreadPoolExecutor(8) as threads:
            rows = list(threads.map(
                lambda _: self.app.state.store.create_payment("concurrent-key", parsed), range(24)
            ))
        self.assertEqual(len({result["id"] for result in rows}), 1)
        self.assertEqual(len(self.client.get("/v3/payments", auth=self.auth).json()["items"]), 1)

    def test_pending_checkout_uses_public_address_after_restart(self):
        key = "public-address"
        original = self.create(key).json()
        payment_id = original["id"]
        address = "http://localhost:8031"
        moved = create_app(replace(self.config, public_url=address), clock=self.clock, run_dispatcher=False)
        with TestClient(moved) as client:
            pending = client.get(f"/v3/payments/{payment_id}", auth=self.auth).json()
            self.assertEqual(pending["confirmation"]["confirmation_url"], f"{address}/checkout/{payment_id}")
            replay = client.post("/v3/payments", json=self.body(), auth=self.auth, headers={"Idempotence-Key": key})
            self.assertEqual(replay.json(), original)
            self.assertEqual(client.get(f"/checkout/{payment_id}").status_code, 200)

    def test_confirmed_result_and_cancellation_can_only_win_once(self):
        payment_id = self.create().json()["id"]
        methods = [(payment_id, "0001", None), (payment_id, "0002", "insufficient_funds")] * 8
        with ThreadPoolExecutor(8) as threads:
            combined = list(threads.map(lambda args: self.app.state.store.settle(*args), methods))
        states = {row["status"] for row in combined}
        self.assertEqual(len(states), 1)
        payloads = []
        self.assertEqual(self._deliver([200], payloads), 1)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["event"], f"payment.{next(iter(states))}")
        self.assertEqual(self._deliver([], payloads), 0)

    def test_list_filters_and_stable_pages_at_the_same_instant(self):
        known = [self.create(body=self.body(tag=f"demo-{n}")).json()["id"] for n in range(13)]
        due = iso_time(self.app.state.store.now())
        first = self.client.get("/v3/payments", auth=self.auth).json()
        self.assertEqual(len(first["items"]), 10)
        seen, cursor = [], None
        for _ in range(8):
            params = {"limit": 4, "created_at.gte": due, "created_at.lte": due}
            if cursor:
                params["cursor"] = cursor
            current = self.client.get("/v3/payments", params=params, auth=self.auth).json()
            seen += [item["id"] for item in current["items"]]
            cursor = current.get("next_cursor")
            if not cursor:
                break
        self.assertEqual(seen, sorted(known, reverse=True))
        self.assertNotIn("next_cursor", current)

        self.clock.advance(1)
        self.pay(known[0])
        captured = iso_time(self.app.state.store.now())
        result = self.client.get("/v3/payments", auth=self.auth, params={
            "status": "succeeded", "payment_method": "bank_card",
            "created_at.lt": captured, "captured_at.gte": captured, "captured_at.gt": due,
        }).json()
        self.assertEqual([payment["id"] for payment in result["items"]], [known[0]])
        empty = self.client.get("/v3/payments", params={"status": "canceled"}, auth=self.auth).json()
        self.assertEqual(empty, {"type": "list", "items": []})
        stale = self.client.get("/v3/payments", params={
            "status": "canceled", "cursor": first["next_cursor"],
        }, auth=self.auth)
        self.assertEqual(stale.status_code, 400)

    def test_basic_auth_and_wrong_shop_cannot_list_or_read_payments(self):
        pid = self.create().json()["id"]
        failure = self.client.get(f"/v3/payments/{pid}", auth=("other", "different"))
        self.assertEqual(failure.status_code, 401)
        self.assertEqual(failure.json()["code"], "invalid_credentials")
        other = replace(self.config, shop_id="isolated-shop", secret="isolated-test")
        another_app = create_app(other, clock=self.clock, run_dispatcher=False)
        with TestClient(another_app) as second:
            as_other = (other.shop_id, other.secret)
            self.assertEqual(second.get("/v3/payments", auth=as_other).json()["items"], [])
            self.assertEqual(second.get(f"/v3/payments/{pid}", auth=as_other).status_code, 404)

    def test_error_shapes_and_post_commit_error(self):
        missing_key = self.client.post("/v3/payments", auth=self.auth, json=self.body())
        self.assertEqual(missing_key.status_code, 400)
        self.assertEqual(missing_key.json()["parameter"], "Idempotence-Key")
        invalid_amount = self.create(body=self.body("0.001"))
        self.assertEqual(invalid_amount.json()["parameter"], "amount.value")
        invalid_limit = self.client.get("/v3/payments?limit=101", auth=self.auth)
        self.assertEqual(invalid_limit.json()["parameter"], "limit")
        self.assertEqual(self.client.patch("/v3/payments", auth=self.auth).status_code, 405)
        self.assertEqual(self.client.post("/v3/payments", auth=self.auth, content="{}").status_code, 415)
        not_found = self.client.get("/v3/payments/unknown", auth=self.auth)
        self.assertEqual(not_found.status_code, 404)
        self.assertEqual(not_found.json()["code"], "not_found")

        self.client.post("/__demo/faults", json={"create_error": 403})
        self.assertEqual(self.create().json()["code"], "forbidden")
        self.client.post("/__demo/faults", json={"create_error": 429})
        self.assertEqual(self.create().json()["code"], "too_many_requests")
        self.assertEqual(self.client.get("/v3/payments", auth=self.auth).json()["items"], [])
        self.client.post("/__demo/faults", json={"create_error": 500})
        failed = self.create("unknown-result")
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.json()["code"], "internal_server_error")
        saved = self.client.get("/v3/payments", auth=self.auth).json()["items"]
        self.assertEqual(len(saved), 1)
        self.client.post("/__demo/faults", json={"create_error": None})
        self.assertEqual(self.create("unknown-result").json()["id"], saved[0]["id"])

    def test_list_can_read_committed_payment_before_the_post_returns(self):
        self.client.post("/__demo/faults", json={"create_delay_seconds": 1.0})
        with ThreadPoolExecutor(1) as threads:
            delayed = threads.submit(self.create)
            deadline = time.monotonic() + 0.9
            found = []
            while time.monotonic() < deadline:
                found = self.client.get("/v3/payments", auth=self.auth).json()["items"]
                if found:
                    break
                time.sleep(0.01)
            self.assertEqual(len(found), 1)
            self.assertFalse(delayed.done())
            self.assertEqual(delayed.result().json()["id"], found[0]["id"])

    def test_following_contract_only_http_200_acknowledges_delivery(self):
        pid = self.create().json()["id"]
        self.pay(pid)
        sent = []
        self.assertEqual(self._deliver([204], sent), 1)
        self.assertEqual(self.hook(pid)["state"], "pending")
        self.assertEqual(self._deliver([], sent), 0)
        self.clock.advance(1)
        self._deliver([httpx.ConnectError("fixture")], sent)
        self.clock.advance(2)
        self._deliver([500], sent)
        self.clock.advance(5)
        self._deliver([200], sent)
        self.assertEqual(self.hook(pid)["state"], "delivered")
        self.assertEqual([a["status_code"] for a in self.hook(pid)["attempts"]], [204, None, 500, 200])
        self.assertEqual(len(sent), 4)
        self.assertTrue(all(payload == sent[0] for payload in sent))
        self.assertEqual(sent[0]["type"], "notification")
        self.assertEqual(sent[0]["object"], self.get(pid))
        self.assertEqual(self._deliver([], sent), 0)

    def test_outbox_stops_automatic_attempts_at_24_hours(self):
        pid = self.create().json()["id"]
        self.pay(pid)
        sent = []
        self._deliver([500], sent)
        self.clock.advance(DAY_US / 1_000_000)
        self.assertEqual(self._deliver([], sent), 0)
        self.assertEqual(self.hook(pid)["state"], "expired")
        self.assertEqual(self.get(pid)["status"], "succeeded")

    def test_held_event_and_manual_batch_survive_restart(self):
        self.client.post("/__demo/hooks/mode", json={"mode": "hold"})
        pid = self.create().json()["id"]
        self.pay(pid)
        self.assertEqual(self.hook(pid)["state"], "held")
        self.assertEqual(self._deliver([], []), 0)
        batch = self.client.post(f"/__demo/hooks/{pid}/repeat", json={"count": 2}).json()
        self.assertEqual(batch["batch_pending"], 2)

        reread = create_app(self.config, clock=self.clock, run_dispatcher=False)
        with TestClient(reread) as after:
            sent = []

            def fake_recipient(request: httpx.Request):
                sent.append(json.loads(request.content))
                return httpx.Response(200)

            async def deliver_pending():
                async with httpx.AsyncClient(transport=httpx.MockTransport(fake_recipient)) as http:
                    await dispatch_once(http, reread.state.store)
                    await dispatch_once(http, reread.state.store)

            asyncio.run(deliver_pending())
            info = after.get(f"/__demo/hooks/{pid}").json()
            self.assertEqual(info["batch_pending"], 0)
            self.assertEqual(info["state"], "delivered")
            self.assertEqual([a["status_code"] for a in info["attempts"]], [200, 200])
            self.assertTrue(all(a["manual"] for a in info["attempts"]))
            self.assertEqual(sent[0], sent[1])

    def test_drop_leaves_payment_readable_and_release_schedules_it(self):
        pid = self.create().json()["id"]
        self.client.post(f"/__demo/hooks/{pid}/drop")
        self.pay(pid)
        self.assertEqual(self.hook(pid)["state"], "dropped")
        self.assertEqual(self._deliver([], []), 0)
        self.assertEqual(self.get(pid)["status"], "succeeded")
        self.client.post(f"/__demo/hooks/{pid}/release")
        self.assertEqual(self.hook(pid)["state"], "pending")
        self.assertEqual(self._deliver([200], []), 1)
        self.assertEqual(self.hook(pid)["state"], "delivered")

    def test_restart_reclaims_abandoned_delivery(self):
        pid = self.create().json()["id"]
        self.pay(pid)
        interrupted = self.app.state.store.claim()
        self.assertEqual(len(interrupted), 1)
        reread = Store(self.config, self.clock)
        reread.initialize()
        self.assertEqual(reread.claim(), [])
        self.clock.advance(11)
        next_jobs = reread.claim()
        self.assertEqual(len(next_jobs), 1)
        self.assertEqual(next_jobs[0].payment_id, pid)
        self.assertEqual(next_jobs[0].payload, interrupted[0].payload)

    def test_controls_can_be_disabled(self):
        disabled = create_app(replace(self.config, controls=False), run_dispatcher=False)
        with TestClient(disabled) as client:
            self.assertEqual(client.get("/demo").status_code, 404)
            self.assertEqual(client.post("/__demo/hooks/mode", json={"mode": "drop"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
