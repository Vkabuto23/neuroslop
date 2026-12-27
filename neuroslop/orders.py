from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, localcontext
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4

import httpx

from .auth import token_hash
from .catalog import DEMO_MODELS, MILLION, Catalog, Quote
from .config import Clock, Settings, iso_time
from .db import Database
from .money import Problem, calculate, decimal_value, format_units, price_string, rub_amount, to_units, usd_amount
from .payments import provider_id_of, request_key


log = logging.getLogger(__name__)
TERMINAL = {"paid", "failed", "rejected", "unconfirmed", "review"}
RECHECK = (5, 15, 60)
KNOWN_FAILURE = "Модель отклонила запрос до генерации."
UNKNOWN = "Связь с моделью прервалась. Результат уточняется."


class ModelRefused(Exception):
    """The provider rejected the request before generation."""


def parse_messages(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        raise Problem(400, "Передайте от 1 до 32 текстовых сообщений.")
    messages = []
    length = 0
    for msg in raw:
        if not isinstance(msg, dict) or set(msg) != {"role", "content"} or msg["role"] not in ("system", "user", "assistant"):
            raise Problem(400, "Поддерживаются только текстовые сообщения system, user и assistant.")
        if not isinstance(msg["content"], str) or not msg["content"].strip():
            raise Problem(400, "Текст сообщения должен быть непустым.")
        length += len(msg["content"].encode("utf-8"))
        messages.append({"role": msg["role"], "content": msg["content"]})
    if length > 48_000 or not any(msg["role"] == "user" for msg in messages):
        raise Problem(400, "Нужен текст пользователя. Общий объём сообщений до 48 КБ.")
    return messages


class Orders:
    def __init__(self, db: Database, clock: Clock, settings: Settings, catalog: Catalog, http: httpx.AsyncClient):
        self.db = db
        self.clock = clock
        self.settings = settings
        self.catalog = catalog
        self.http = http
        self.tasks: set[asyncio.Task] = set()
        self.test_actions: dict[str, str] = {}
        self.test_gates: dict[str, asyncio.Event] = {}
        self.calls: dict[str, int] = {}
        self.key_id = token_hash(settings.openrouter_key) if settings.openrouter_key else None
        try:
            self.budget = usd_amount(settings.live_budget, allow_zero=True)
        except ValueError:
            self.budget = 0

    @property
    def live_available(self) -> bool:
        return bool(self.budget and self.catalog.live_available)

    def local_budget(self, conn: sqlite3.Connection) -> tuple[int, int]:
        r = conn.execute(
            """SELECT COALESCE(SUM(amount_usd),0) AS spent,
               COALESCE(SUM(active_usd),0) AS held FROM orders WHERE mode='live'"""
        ).fetchone()
        return r["spent"], r["held"]

    def budget_view(self) -> dict[str, str | bool]:
        with self.db.connect() as conn:
            spent, held = self.local_budget(conn)
        return {
            "live_enabled": self.live_available,
            "live_api_enabled": self.live_available and self.settings.live_api_enabled,
            "live_budget_usd": format_units(self.budget),
            "live_available_usd": format_units(max(0, self.budget - spent - held)),
        }

    def view(self, row: sqlite3.Row) -> dict[str, Any]:
        q = Quote(**json.loads(row["quote"]))
        rate = q.view(0)
        inp, out = None, None
        if row["prompt_tokens"] is not None and row["completion_tokens"] is not None:
            p, c, _ = calculate(row["prompt_tokens"], row["completion_tokens"], q.prompt_rub, q.completion_rub)
            inp, out = price_string(p), price_string(c)
        return {
            "id": row["id"], "status": "running" if row["status"] == "received" else row["status"],
            "kind": "order", "model": row["model"], "channel": row["channel"], "mode": row["mode"],
            "response_text": row["response_text"] if row["status"] == "paid" else None,
            "reason": row["reason"], "reason_code": row["reason_code"],
            "check_until": iso_time(row["expires_at"]), "created_at": iso_time(row["created_at"]),
            "limit_rub": format_units(row["limit_rub"]), "reserved_rub": format_units(row["active_rub"]),
            "charged_rub": format_units(row["amount_rub"]), "input_rub": inp, "output_rub": out,
            "prompt_tokens": row["prompt_tokens"], "completion_tokens": row["completion_tokens"],
            "prompt_rub_per_million": rate["prompt_rub_per_million"], "completion_rub_per_million": rate["completion_rub_per_million"],
            "fx_rate": q.fx_rate, "fx_date": q.fx_date, "usd_status": row["usd_status"],
            "charged_usd": format_units(row["amount_usd"]) if row["amount_usd"] is not None else None,
        }

    def detail_row(self, user_id: str, order_id: str) -> sqlite3.Row:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user_id)).fetchone()
        if not row:
            raise Problem(404, "Запрос не найден.", "not_found")
        return row

    async def key_remaining(self) -> int:
        try:
            response = await self.http.get(
                self.settings.openrouter_url + "/key", headers=self.catalog.headers(), timeout=6
            )
            response.raise_for_status()
            data = response.json(parse_float=Decimal)["data"]
            if data.get("limit") is None or decimal_value(data["limit"]) <= 0 or data.get("limit_remaining") is None:
                raise ValueError("The OpenRouter key needs a credit limit")
            return usd_amount(max(Decimal(0), decimal_value(data["limit_remaining"])), allow_zero=True)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise Problem(503, "Задайте и проверьте лимит расходов выделенного ключа OpenRouter.", "usd_budget_unavailable") from exc

    @staticmethod
    def saved_attempt(conn: sqlite3.Connection, user_id: str, attempt: str, digest: str) -> sqlite3.Row | None:
        duplicate = conn.execute("SELECT * FROM orders WHERE user_id=? AND request_id=?", (user_id, attempt)).fetchone()
        if duplicate and duplicate["request_hash"] != digest:
            raise Problem(409, "Этот ID запроса уже использован с другими параметрами.", "idempotency_conflict")
        return duplicate

    def reserve(
        self, user_id: str, attempt: str, digest: str, q: Quote, channel: str, mode: str,
        limit: int, usd_hold: int, key_remaining: int,
    ) -> tuple[sqlite3.Row, bool]:
        oid, session_id = uuid4().hex, uuid4().hex
        now = self.clock.now()
        with self.db.connect(write=True) as conn:
            duplicate = self.saved_attempt(conn, user_id, attempt, digest)
            if duplicate:
                return duplicate, False
            reason_code = None
            reason = None
            if mode == "live":
                spent, held = self.local_budget(conn)
                key_held = conn.execute(
                    "SELECT COALESCE(SUM(active_usd),0) FROM orders WHERE usd_key_id=?", (self.key_id,)
                ).fetchone()[0]
                if usd_hold > min(self.budget - spent - held, key_remaining - key_held):
                    reason_code, reason = "insufficient_usd", "Недостаточно бюджета OpenRouter в USD."
            if not reason_code:
                changed = conn.execute(
                    "UPDATE wallets SET reserved=reserved+? WHERE user_id=? AND balance-reserved>=?",
                    (limit, user_id, limit),
                ).rowcount
                if not changed:
                    reason_code, reason = "insufficient_balance", "Недостаточно доступных рублей для резерва."
            active = not reason_code
            conn.execute(
                """INSERT INTO orders (id,user_id,request_id,request_hash,session_id,model,channel,mode,status,quote,
                   limit_rub,active_rub,initial_usd,active_usd,usd_status,usd_key_id,
                   reason_code,reason,created_at,expires_at,closed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    oid, user_id, attempt, digest, session_id, q.id, channel, mode, "reserved" if active else "rejected",
                    json.dumps(asdict(q), ensure_ascii=False), limit, limit if active else 0,
                    usd_hold if active else 0, usd_hold if active else 0,
                    "reserved" if active and mode == "live" else "off",
                    self.key_id if mode == "live" else None, reason_code, reason,
                    now, now + self.settings.order_ttl, None if active else now,
                ),
            )
            return conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone(), active

    async def accept(self, user_id: str, body: dict[str, Any], channel: str, live_permitted: bool) -> sqlite3.Row:
        supported = {"model", "messages", "limit_rub", "limit_usd", "max_tokens", "request_id", "live", "pricing_version", "stream", "n"}
        if set(body) - supported or body.get("stream", False) is not False or body.get("n", 1) != 1:
            raise Problem(400, "Метод поддерживает один текстовый ответ без streaming, tools и других расширений.")
        model = body.get("model")
        if not isinstance(model, str) or not 1 <= len(model) <= 160:
            raise Problem(400, "Укажите текстовую модель.")
        messages = parse_messages(body.get("messages"))
        if channel == "chat" and (len(messages) != 1 or messages[0]["role"] != "user"):
            raise Problem(400, "Из чата можно отправить одно сообщение пользователя.")
        attempt = request_key(body.get("request_id"))
        mode = "live" if body.get("live") is True else "demo"
        limit = rub_amount(body.get("limit_rub", "2"))
        live_limit = 0
        if mode == "live":
            if not live_permitted or not self.live_available:
                raise Problem(403, "Платный режим не разрешён для этого запроса.", "live_disabled")
            try:
                live_limit = usd_amount(body.get("limit_usd"))
                if not live_limit:
                    raise ValueError("USD limit is too small")
            except ValueError as exc:
                raise Problem(400, "Подтвердите положительный лимит в USD.") from exc
        tokens = body.get("max_tokens", 1024 if mode == "demo" else 256)
        if not isinstance(tokens, int) or isinstance(tokens, bool) or not 1 <= tokens <= 8_192:
            raise Problem(400, "Укажите max_tokens от 1 до 8192.")
        version = body.get("pricing_version")
        if version is not None and not isinstance(version, str):
            raise Problem(400, "Неверная версия тарифа.")
        normalized = [model, messages, mode, limit, live_limit, tokens, version]
        digest = hashlib.sha256(json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        with self.db.connect() as conn:
            current = self.saved_attempt(conn, user_id, attempt, digest)
        if current:
            return current
        q = await self.catalog.find(mode, model)
        if version not in {None, q.version}:
            raise Problem(409, "Тариф изменился. Обновите цены и подтвердите запрос снова.", "price_changed")
        if tokens > q.max_output:
            raise Problem(400, "Для этой модели предел ответа меньше заданного max_tokens.")
        usd_hold = key_remaining = 0
        if mode == "live":
            with localcontext() as ctx:
                ctx.prec = 48
                upper = q.context * Decimal(q.prompt_usd) + tokens * Decimal(q.completion_usd)
                rub_upper = to_units(q.context * Decimal(q.prompt_rub) + tokens * Decimal(q.completion_rub), ROUND_CEILING)
                usd_hold = to_units(upper, ROUND_CEILING)
            if usd_hold > live_limit or rub_upper > limit:
                raise Problem(
                    400,
                    f"Верхняя оценка {format_units(usd_hold)} USD и {format_units(rub_upper)} ₽ выходит за лимит запроса.",
                    "budget_bound_exceeds_limit",
                )
            key_remaining = await self.key_remaining()
        row, start = self.reserve(user_id, attempt, digest, q, channel, mode, limit, usd_hold, key_remaining)
        if start:
            task = asyncio.create_task(self.generate(row["id"], q, messages, tokens, mode, row["session_id"]))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return row

    def mark_dispatched(self, order_id: str) -> bool:
        with self.db.connect(write=True) as conn:
            return bool(conn.execute(
                "UPDATE orders SET status='running' WHERE id=? AND status='reserved'", (order_id,)
            ).rowcount)

    async def demo_result(self, q: Quote) -> dict[str, Any]:
        action = self.test_actions.get(q.id, "success")
        if action == "hold":
            gate = self.test_gates.setdefault(q.id, asyncio.Event())
            try:
                await asyncio.wait_for(gate.wait(), timeout=self.settings.order_ttl + 5)
            except TimeoutError:
                action = "timeout"
            else:
                action = "success"
        else:
            await asyncio.sleep(self.settings.demo_delay)
        if action == "fail":
            raise ModelRefused
        if action == "timeout":
            raise TimeoutError
        _, _, _, prompt, completion = DEMO_MODELS[q.id]
        if action == "over_limit":
            prompt = 1_000_000_000
            if q.id == "slop/free":
                return {"model": q.id}
        return {
            "model": q.id,
            "choices": [{"message": {
                "role": "assistant",
                "content": "Резерв временно уменьшает доступный остаток. После ответа списывается только стоимость использованных токенов. Остаток резерва снова доступен.",
            }, "finish_reason": "stop"}],
            "usage": {} if action == "missing_usage" else {"prompt_tokens": prompt, "completion_tokens": completion},
        }

    async def live_result(
        self, order_id: str, q: Quote, messages: list[dict[str, str]], tokens: int, session_id: str
    ) -> dict[str, Any]:
        payload = {
            "model": q.id, "messages": messages, "max_tokens": tokens, "stream": False,
            "provider": {
                "allow_fallbacks": False, "require_parameters": True,
                "max_price": {
                    "prompt": price_string(Decimal(q.prompt_usd) * MILLION),
                    "completion": price_string(Decimal(q.completion_usd) * MILLION),
                    "request": 0,
                },
            },
        }
        async with self.http.stream(
            "POST", self.settings.openrouter_url + "/chat/completions",
            headers={**self.catalog.headers(), "X-Session-Id": session_id},
            json=payload, timeout=self.settings.openrouter_timeout,
        ) as response:
            header_id = generation_id(response.headers.get("X-Generation-Id"))
            if header_id:
                self.attach_generation(order_id, header_id)
            if response.status_code in {400, 401, 402, 403, 404, 429} and not header_id:
                raise ModelRefused
            response.raise_for_status()
            raw = await response.aread()
            if len(raw) > 2_000_000:
                raise ValueError("Completion exceeded the storage limit")
            data = json.loads(raw, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError("Invalid completion")
        body_id = generation_id(data.get("id"))
        if body_id:
            if header_id and body_id != header_id:
                raise ValueError("Generation ids differ")
            self.attach_generation(order_id, body_id)
        return data

    async def generate(self, order_id: str, q: Quote, messages: list[dict[str, str]], tokens: int, mode: str, session_id: str) -> None:
        if not self.mark_dispatched(order_id):
            return
        self.calls[q.id] = self.calls.get(q.id, 0) + 1
        try:
            if mode == "demo":
                result = await self.demo_result(q)
            else:
                result = await self.live_result(order_id, q, messages, tokens, session_id)
            if mode == "live" and not result.get("error"):
                usage = result.get("usage")
                if isinstance(usage, dict) and usage.get("cost") is not None:
                    try:
                        self.finish_usd(order_id, usd_amount(usage["cost"], allow_zero=True))
                    except ValueError:
                        # A missing or malformed cost is settled through generation lookup.
                        pass
                self.schedule_usd(order_id)
            self.record_result(order_id, q.id, result)
            self.settle_rubles(order_id)
        except ModelRefused:
            self.close(order_id, "failed", KNOWN_FAILURE, "model_refused", release_usd=True)
        except (TimeoutError, httpx.HTTPError, ValueError, sqlite3.Error):
            self.uncertain(order_id)
        except asyncio.CancelledError:
            self.uncertain(order_id)
            raise

    def attach_generation(self, order_id: str, gen: str) -> None:
        with self.db.connect(write=True) as conn:
            other = conn.execute("SELECT id FROM orders WHERE generation_id=? AND id<>?", (gen, order_id)).fetchone()
            if other:
                raise ValueError("Generation is already associated with another order")
            updated = conn.execute(
                "UPDATE orders SET generation_id=? WHERE id=? AND (generation_id IS NULL OR generation_id=?)",
                (gen, order_id, gen),
            ).rowcount
            if not updated:
                raise ValueError("Generation id changed")

    def uncertain(self, order_id: str) -> None:
        with self.db.connect(write=True) as conn:
            conn.execute(
                """UPDATE orders SET status='uncertain',reason=?,reason_code='model_timeout'
                   WHERE id=? AND status IN ('reserved','running')""", (UNKNOWN, order_id),
            )
        self.schedule_usd(order_id)

    def record_result(self, order_id: str, model: str, result: dict[str, Any]) -> None:
        usage, choices = result.get("usage"), result.get("choices")
        if result.get("error") or result.get("model") != model or not isinstance(usage, dict) or not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("Unconfirmed response")
        choice = choices[0]
        message = choice.get("message") if isinstance(choice, dict) else None
        answer = message.get("content") if isinstance(message, dict) else None
        count_in, count_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not isinstance(answer, str) or not answer or any(type(n) is not int or not 0 <= n <= 10**9 for n in (count_in, count_out)):
            raise ValueError("Unconfirmed usage")
        summary = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": choice.get("finish_reason") or "stop"}],
            "usage": {"prompt_tokens": count_in, "completion_tokens": count_out, "total_tokens": count_in + count_out},
        }
        with self.db.connect(write=True) as conn:
            now = self.clock.now()
            conn.execute(
                """UPDATE orders SET response_text=?,response_json=?,prompt_tokens=?,completion_tokens=?,received_at=?,status='received'
                   WHERE id=? AND status IN ('running','uncertain') AND expires_at>=?""",
                (answer, json.dumps(summary, ensure_ascii=False), count_in, count_out, now, order_id, now),
            )

    def settle_rubles(self, order_id: str) -> None:
        now = self.clock.now()
        with self.db.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=? AND status='received'", (order_id,)).fetchone()
            if not row:
                return
            q = Quote(**json.loads(row["quote"]))
            _, _, cost = calculate(row["prompt_tokens"], row["completion_tokens"], q.prompt_rub, q.completion_rub)
            if cost > row["active_rub"] or row["received_at"] > row["expires_at"]:
                conn.execute("UPDATE wallets SET reserved=reserved-? WHERE user_id=?", (row["active_rub"], row["user_id"]))
                conn.execute(
                    """UPDATE orders SET status='review',active_rub=0,reason=?,reason_code='over_limit',closed_at=?
                       WHERE id=?""", ("Расчёт превысил подтверждённый лимит. Нужна проверка.", now, order_id)
                )
                return
            if cost:
                conn.execute(
                    """INSERT INTO ledger (user_id,entry_kind,delta,order_id,source,created_at)
                       VALUES(?,'debit',?,?,'model',?)""", (row["user_id"], -cost, row["id"], now),
                )
            # One transaction closes the order, removes its hold and posts the exact cost.
            conn.execute(
                "UPDATE wallets SET balance=balance-?,reserved=reserved-? WHERE user_id=?",
                (cost, row["active_rub"], row["user_id"]),
            )
            conn.execute(
                "UPDATE orders SET status='paid',active_rub=0,amount_rub=?,reason=NULL,reason_code=NULL,closed_at=? WHERE id=?",
                (cost, now, order_id),
            )

    def close(self, order_id: str, status: str, reason: str, code: str, *, release_usd: bool = False) -> None:
        with self.db.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if not row or row["status"] in TERMINAL or row["status"] == "received":
                return
            conn.execute("UPDATE wallets SET reserved=reserved-? WHERE user_id=?", (row["active_rub"], row["user_id"]))
            conn.execute(
                "UPDATE orders SET status=?,reason=?,reason_code=?,active_rub=0,closed_at=? WHERE id=?",
                (status, reason, code, self.clock.now(), order_id),
            )
            if release_usd:
                conn.execute(
                    """UPDATE orders SET active_usd=0, usd_status='released', usd_next=NULL
                       WHERE id=? AND usd_status IN ('reserved','checking','manual')""", (order_id,),
                )

    def schedule_usd(self, order_id: str) -> None:
        with self.db.connect(write=True) as conn:
            conn.execute(
                """UPDATE orders SET
                   usd_status=CASE WHEN generation_id IS NULL THEN 'manual' ELSE 'checking' END,
                   usd_next=CASE WHEN generation_id IS NULL THEN NULL ELSE ? END
                   WHERE id=? AND usd_status='reserved'""",
                (self.clock.now(), order_id),
            )

    def finish_usd(self, order_id: str, cost: int) -> None:
        with self.db.connect(write=True) as conn:
            conn.execute(
                """UPDATE orders SET usd_status='settled',active_usd=0,amount_usd=?,usd_next=NULL
                   WHERE id=? AND mode='live' AND generation_id IS NOT NULL AND usd_status IN ('reserved','checking','manual')""",
                (cost, order_id),
            )

    async def read_cost(self, gen: str, session_id: str, manual: bool) -> tuple[int | None, bool, float | None]:
        try:
            r = await self.http.get(
                self.settings.openrouter_url + "/generation", params={"id": gen}, headers=self.catalog.headers(), timeout=6
            )
        except httpx.HTTPError:
            return None, True, None
        if r.status_code != 200:
            return None, r.status_code in {404, 429} or r.status_code >= 500, retry_after(r.headers.get("Retry-After"), self.clock.now())
        try:
            data = r.json(parse_float=Decimal)["data"]
            linked = data.get("session_id")
            if data.get("id") != gen or (linked or manual) and linked != session_id:
                return None, False, None
            return usd_amount(data.get("total_cost"), allow_zero=True), False, None
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, True, None

    async def check_usd(self, row: sqlite3.Row) -> None:
        if row["usd_key_id"] != self.key_id or not self.key_id:
            cost, retry, delay = None, False, None
        else:
            cost, retry, delay = await self.read_cost(row["generation_id"], row["session_id"], False)
        if cost is not None:
            self.finish_usd(row["id"], cost)
            return
        count = row["usd_attempts"]
        when = self.clock.now() + max(RECHECK[count], delay or 0) if retry and count < len(RECHECK) else None
        with self.db.connect(write=True) as conn:
            conn.execute(
                "UPDATE orders SET usd_status=?,usd_attempts=usd_attempts+1,usd_next=? WHERE id=? AND usd_status='checking'",
                ("checking" if when is not None else "manual", when, row["id"]),
            )

    async def resolve_manual(self, order_id: str, gen: str) -> bool:
        gen = generation_id(gen)
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=? AND usd_status IN ('manual','checking')", (order_id,)).fetchone()
        if not gen or not row or not self.key_id or row["usd_key_id"] != self.key_id:
            return False
        cost, _, _ = await self.read_cost(gen, row["session_id"], row["generation_id"] != gen)
        if cost is None:
            return False
        self.attach_generation(order_id, gen)
        self.finish_usd(order_id, cost)
        return True

    def recover_at_start(self) -> None:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id,status FROM orders WHERE status IN ('reserved','running','received','uncertain')").fetchall()
        for row in rows:
            if row["status"] == "reserved":
                self.close(row["id"], "failed", "Сервис был перезапущен до отправки запроса.", "not_sent", release_usd=True)
            elif row["status"] == "received":
                self.settle_rubles(row["id"])
                self.schedule_usd(row["id"])
            else:
                self.uncertain(row["id"])

    async def run(self) -> None:
        while True:
            try:
                now = self.clock.now()
                with self.db.connect() as conn:
                    received = conn.execute("SELECT id FROM orders WHERE status='received' LIMIT 24").fetchall()
                    expired = conn.execute(
                        "SELECT id FROM orders WHERE status IN ('reserved','running','uncertain') AND expires_at<=? LIMIT 24",
                        (now,),
                    ).fetchall()
                    checks = conn.execute("SELECT * FROM orders WHERE usd_status='checking' AND usd_next<=? LIMIT 8", (now,)).fetchall()
                for row in received:
                    self.settle_rubles(row["id"])
                for row in expired:
                    self.close(row["id"], "unconfirmed", "Ответ не подтверждён. Рублёвый резерв освобождён.", "no_usage")
                    self.schedule_usd(row["id"])
                if checks:
                    await asyncio.gather(*(self.check_usd(row) for row in checks))
            except (sqlite3.Error, ValueError):
                log.warning("Order recovery will retry the current work.")
            await asyncio.sleep(0.25)

    async def wait_for_result(self, user_id: str, order_id: str) -> sqlite3.Row:
        until = asyncio.get_running_loop().time() + max(3, self.settings.openrouter_timeout + 4)
        while True:
            row = self.detail_row(user_id, order_id)
            if row["status"] in TERMINAL or row["status"] == "uncertain" or asyncio.get_running_loop().time() >= until:
                return row
            await asyncio.sleep(0.1)

    def set_fixture(self, model: str, action: str) -> None:
        if model not in DEMO_MODELS or action not in {"success", "hold", "release", "timeout", "fail", "missing_usage", "over_limit"}:
            raise Problem(400, "Неизвестный сценарий тестового ответа.")
        previous = self.test_gates.pop(model, None)
        if previous:
            previous.set()
        if action == "hold":
            self.test_gates[model] = asyncio.Event()
        self.test_actions[model] = "success" if action == "release" else action


def generation_id(value: Any) -> str | None:
    valid = provider_id_of(value)
    return valid if valid and valid.startswith("gen-") else None


def retry_after(value: str | None, now: float) -> float | None:
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
                return max(0, parsed.replace(tzinfo=timezone.utc).timestamp() - now)
            except (TypeError, ValueError, OverflowError):
                pass
    return None
