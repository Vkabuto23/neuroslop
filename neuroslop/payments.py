from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .config import Clock, Settings, iso_time
from .db import Database
from .money import MAX_BALANCE, Problem, format_units, rub_amount


log = logging.getLogger(__name__)
KEY = re.compile(r"[A-Za-z0-9._+-]{1,128}\Z")
DAY = 24 * 60 * 60


def request_key(raw: Any) -> str:
    if raw is None:
        return uuid4().hex
    if not isinstance(raw, str) or not KEY.fullmatch(raw):
        raise Problem(400, "Неверный идентификатор попытки.")
    return raw


class OperatorError(Exception):
    def __init__(self, hint: str, *, retryable: bool, status: int = 0):
        super().__init__(hint)
        self.hint, self.retryable, self.status = hint, retryable, status


class PaymentClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.test_verified = False
        self.verify_lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(12)

    async def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self.settings.payments_shop or not self.settings.payments_secret:
            raise OperatorError("Проверьте реквизиты тестового оператора.", retryable=True, status=401)
        if self.settings.payments_mode == "test" and urlsplit(self.settings.payments_url).scheme != "https":
            raise OperatorError("Тестовый магазин ЮKassa требует HTTPS.", retryable=False, status=400)
        try:
            async with self.slots:
                response = await self.http.request(
                    method, f"{self.settings.payments_url}{path}",
                    auth=(self.settings.payments_shop, self.settings.payments_secret),
                    timeout=self.settings.kassa_timeout, **kwargs,
                )
        except httpx.HTTPError as exc:
            raise OperatorError("Платёжный оператор временно недоступен.", retryable=True) from exc
        status = response.status_code
        if status != 200:
            retryable = status >= 500 or status in {401, 403, 429}
            hint = (
                "Проверьте настройки доступа к платёжному оператору." if status in {401, 403}
                else f"Платёжный оператор ответил HTTP {status}."
            )
            raise OperatorError(hint, retryable=retryable, status=status)
        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Not an object")
            return body
        except ValueError as exc:
            raise OperatorError("Оператор вернул неполные данные.", retryable=True) from exc

    async def ensure_test_store(self) -> None:
        if self.settings.payments_mode != "test" or self.test_verified:
            return
        async with self.verify_lock:
            if self.test_verified:
                return
            settings = await self.request("GET", "/me")
            if settings.get("test") is not True or str(settings.get("account_id")) != self.settings.payments_shop:
                raise OperatorError("В настройках нужен именно тестовый магазин ЮKassa.", retryable=False, status=400)
            self.test_verified = True

    async def create(self, data: dict[str, Any], key: str) -> dict[str, Any]:
        await self.ensure_test_store()
        return await self.request("POST", "/payments", json=data, headers={"Idempotence-Key": key})

    async def get(self, payment_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/payments/{payment_id}")

    async def page(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.request("GET", "/payments", params=params)


def provider_id_of(value: Any) -> str | None:
    return value if isinstance(value, str) and KEY.fullmatch(value) else None


def metadata_id(payment: dict[str, Any]) -> str | None:
    value = payment.get("metadata")
    return provider_id_of(value.get("topup_id")) if isinstance(value, dict) else None


def time_from_provider(value: Any, default: float) -> float:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo:
                return parsed.timestamp()
        except (ValueError, OverflowError):
            pass
    return default


CANCEL_MESSAGES = {
    "insufficient_funds": "Недостаточно средств на карте.",
    "canceled_by_user": "Вы отменили платёж.",
    "canceled_by_merchant": "Платёж отменён.",
    "expired_on_confirmation": "Истекло время подтверждения платежа.",
}


class Payments:
    def __init__(self, db: Database, clock: Clock, settings: Settings, http: httpx.AsyncClient):
        self.db = db
        self.clock = clock
        self.settings = settings
        self.operator = PaymentClient(settings, http)
        self.scope = settings.scope
        self.creating: set[str] = set()
        self.enabled = settings.reconcile_interval > 0
        self.run_requested = self.enabled
        self.next_run = self.clock.now()

    def view(self, row: sqlite3.Row) -> dict[str, Any]:
        amount = row["amount"]
        local = row["scope"].startswith("local:")
        status = row["status"]
        checkout = None
        if status == "pending":
            checkout = self.verified_checkout(row["confirmation_url"], row["provider_id"], local=local)
            if row["confirmation_url"] and not checkout:
                status = "checking"
        return {
            "id": row["id"], "status": status, "kind": "topup",
            "amount_rub": format_units(amount),
            "credited_rub": format_units(amount if status == "credited" else 0),
            "confirmation_url": checkout, "provider_id": row["provider_id"],
            "operator_name": "X касса" if local else "ЮKassa",
            "source": row["source"], "reason": row["reason"], "reason_code": row["reason_code"],
            "created_at": iso_time(row["created_at"]), "paid_at": iso_time(row["paid_at"]),
            "credited_at": iso_time(row["credited_at"]),
        }

    def detail(self, user_id: str, topup_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM topups WHERE user_id=? AND id=?", (user_id, topup_id)).fetchone()
        if not row:
            raise Problem(404, "Заявка на пополнение не найдена.", "not_found")
        return self.view(row)

    def prepare(self, user_id: str, amount: int, attempt: str) -> tuple[str, bool]:
        now = self.clock.now()
        with self.db.connect(write=True) as conn:
            original = conn.execute(
                "SELECT id, amount, scope FROM topups WHERE user_id=? AND request_id=?", (user_id, attempt)
            ).fetchone()
            if original:
                if original["amount"] != amount or original["scope"] != self.scope:
                    raise Problem(409, "У этой попытки уже есть заявка с другими параметрами.", "idempotency_conflict")
                return original["id"], False
            topup_id = uuid4().hex
            body = {
                "amount": {"value": format_units(amount), "currency": "RUB"},
                "capture": True,
                "confirmation": {"type": "redirect", "return_url": self.settings.public_url + f"/topups/{topup_id}"},
                "description": "Пополнение Нейрослопа",
                "payment_method_data": {"type": "bank_card"},
                "metadata": {"topup_id": topup_id},
            }
            conn.execute(
                """INSERT INTO topups (id,user_id,request_id,scope,amount,status,body,idempotence_key,created_at,next_attempt)
                   VALUES (?,?,?,?,?,'creating',?,?,?,?)""",
                (topup_id, user_id, attempt, self.scope, amount, json.dumps(body, ensure_ascii=False), uuid4().hex, now, now),
            )
        return topup_id, True

    async def create(self, user_id: str, data: dict[str, Any]) -> dict[str, Any]:
        amount = rub_amount(data.get("amount"), topup=True)
        topup_id, new = self.prepare(user_id, amount, request_key(data.get("request_id")))
        if new:
            await self.create_at_operator(topup_id)
        return self.detail(user_id, topup_id)

    def matches(self, payment: dict[str, Any], row: sqlite3.Row) -> bool:
        amount = payment.get("amount")
        recipient = payment.get("recipient")
        try:
            return (
                payment.get("test") is True
                and metadata_id(payment) == row["id"]
                and isinstance(recipient, dict) and str(recipient.get("account_id")) == self.settings.payments_shop
                and isinstance(amount, dict) and amount.get("currency") == "RUB"
                and rub_amount(amount.get("value"), topup=True) == row["amount"]
            )
        except Problem:
            return False

    def issue(
        self, conn: sqlite3.Connection, provider_id: str, reason: str, row: sqlite3.Row | None
    ) -> None:
        conn.execute(
            """INSERT OR REPLACE INTO payment_issues (scope,provider_id,reason,topup_id,noticed_at)
               VALUES (?,?,?,?,?)""",
            (self.scope, provider_id, reason, row["id"] if row else None, self.clock.now()),
        )
        if row and row["status"] != "credited":
            conn.execute(
                "UPDATE topups SET status='conflict',reason=?,reason_code=? WHERE id=?",
                ("Параметры платежа требуют проверки.", reason, row["id"]),
            )

    def verified_checkout(self, url: Any, payment_id: str | None, *, local: bool) -> str | None:
        if not isinstance(url, str) or not payment_id or len(url) > 4000:
            return None
        if any(char.isspace() or ord(char) < 32 or char == "\\" for char in url):
            return None
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or port == 0:
            return None
        if local:
            # The operator's advertised browser URL is separate from its internal API endpoint.
            expected = f"{self.settings.xkassa_public_url.rstrip('/')}/checkout/{payment_id}"
            return url if url == expected and parsed.scheme in {"http", "https"} else None
        return url if parsed.scheme == "https" else None

    def checkout_url(self, payment: dict[str, Any]) -> str | None:
        confirm = payment.get("confirmation")
        if not isinstance(confirm, dict) or confirm.get("type") != "redirect":
            return None
        return self.verified_checkout(confirm.get("confirmation_url"), provider_id_of(payment.get("id")),
                                      local=self.settings.payments_mode == "local")

    async def create_at_operator(self, topup_id: str) -> None:
        if topup_id in self.creating:
            return
        self.creating.add(topup_id)
        try:
            with self.db.connect() as conn:
                row = conn.execute("SELECT * FROM topups WHERE id=? AND scope=?", (topup_id, self.scope)).fetchone()
            now = self.clock.now()
            if (
                not row or row["provider_id"] or row["status"] not in {"creating", "checking"}
                or now >= row["created_at"] + DAY or row["next_attempt"] > now
            ):
                return
            try:
                payment = await self.operator.create(json.loads(row["body"]), row["idempotence_key"])
                payment_id = provider_id_of(payment.get("id"))
                if payment_id is None:
                    raise OperatorError("Оператор не вернул ID платежа.", retryable=True)
                self.bind_created(topup_id, payment_id, payment)
            except OperatorError as exc:
                with self.db.connect(write=True) as conn:
                    conn.execute(
                        """UPDATE topups SET status=?,reason=?,reason_code=?,attempts=attempts+1,next_attempt=?
                           WHERE id=? AND provider_id IS NULL AND status IN ('creating','checking')""",
                        (
                            "checking" if exc.retryable else "failed", exc.hint, "operator_unavailable",
                            now + min(60, 2 ** min(row["attempts"], 6)), topup_id,
                        ),
                    )
        finally:
            self.creating.discard(topup_id)

    def bind_created(self, topup_id: str, payment_id: str, payment: dict[str, Any]) -> None:
        with self.db.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM topups WHERE id=?", (topup_id,)).fetchone()
            other = conn.execute("SELECT id FROM topups WHERE scope=? AND provider_id=?", (self.scope, payment_id)).fetchone()
            if (
                not row or not self.matches(payment, row) or row["provider_id"] not in (None, payment_id)
                or (other and other["id"] != topup_id)
            ):
                self.issue(conn, payment_id, "payment_binding_mismatch", row)
                return
            if row["status"] in {"credited", "canceled", "conflict"}:
                return
            url = self.checkout_url(payment) if payment.get("status") == "pending" else None
            conn.execute(
                """UPDATE topups SET provider_id=?, status=?, confirmation_url=?,
                   reason=NULL,reason_code=NULL WHERE id=?""",
                (payment_id, "pending" if url else "checking", url, topup_id),
            )
            if payment.get("status") != "pending" or not url:
                self.enqueue(conn, payment_id, "reconcile", topup_id, None)

    def apply_verified(self, payment_id: str, payment: dict[str, Any], source: str) -> bool:
        now = self.clock.now()
        topup_id = metadata_id(payment)
        with self.db.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM topups WHERE id=? AND scope=?", (topup_id, self.scope)).fetchone()
            other = conn.execute("SELECT id FROM topups WHERE scope=? AND provider_id=?", (self.scope, payment_id)).fetchone()
            if not row or not self.matches(payment, row) or payment.get("id") != payment_id:
                self.issue(conn, payment_id, "payment_data_mismatch", row)
                return False
            if row["provider_id"] not in (None, payment_id) or (other and other["id"] != row["id"]):
                self.issue(conn, payment_id, "payment_binding_mismatch", row)
                return False
            if row["status"] == "credited":
                return False
            if row["status"] == "conflict":
                return False
            state = payment.get("status")
            if row["status"] == "canceled":
                if state != "canceled":
                    self.issue(conn, payment_id, "terminal_status_mismatch", row)
                return False
            if state == "canceled" and payment.get("paid") is False:
                details = payment.get("cancellation_details")
                reason_code = details.get("reason") if isinstance(details, dict) else None
                msg = CANCEL_MESSAGES.get(reason_code, "Оператор отменил платёж.") if isinstance(reason_code, str) else "Оператор отменил платёж."
                conn.execute(
                    "UPDATE topups SET status='canceled',provider_id=?,reason=?,reason_code=? WHERE id=?",
                    (payment_id, msg, str(reason_code or "canceled")[:96], row["id"]),
                )
                return False
            if state in ("pending", "waiting_for_capture"):
                checkout = None
                if state == "pending":
                    checkout = self.checkout_url(payment) or self.verified_checkout(
                        row["confirmation_url"], payment_id, local=self.settings.payments_mode == "local",
                    )
                status = "pending" if checkout or state == "waiting_for_capture" else "checking"
                conn.execute(
                    """UPDATE topups SET status=?,provider_id=?,confirmation_url=?,reason=NULL,reason_code=NULL
                       WHERE id=?""",
                    (status, payment_id, checkout, row["id"]),
                )
                return False
            if state != "succeeded" or payment.get("paid") is not True:
                self.issue(conn, payment_id, "payment_state_mismatch", row)
                return False
            wallet = conn.execute("SELECT balance FROM wallets WHERE user_id=?", (row["user_id"],)).fetchone()
            if wallet["balance"] > MAX_BALANCE - row["amount"]:
                self.issue(conn, payment_id, "balance_limit", row)
                return False
            # The unique posting and balance update commit together, before acknowledging the webhook.
            conn.execute(
                """INSERT INTO ledger (user_id,entry_kind,delta,topup_id,provider_key,source,created_at)
                   VALUES (?,'credit',?,?,?,?,?)""",
                (row["user_id"], row["amount"], row["id"], f"{self.scope}:{payment_id}", source, now),
            )
            conn.execute("UPDATE wallets SET balance=balance+? WHERE user_id=?", (row["amount"], row["user_id"]))
            paid_at = time_from_provider(payment.get("captured_at") or payment.get("created_at"), now)
            conn.execute(
                "UPDATE topups SET status='credited',provider_id=?,source=?,paid_at=?,credited_at=?,reason=NULL,reason_code=NULL WHERE id=?",
                (payment_id, source, paid_at, now, row["id"]),
            )
            return True

    def enqueue(
        self, conn: sqlite3.Connection, payment_id: str, source: str,
        topup_id: str | None, run_id: str | None
    ) -> None:
        conn.execute(
            """INSERT INTO payment_checks (scope,provider_id,source,topup_id,run_id,next_at) VALUES (?,?,?,?,?,?)
               ON CONFLICT(scope,provider_id) DO UPDATE SET
               topup_id=COALESCE(payment_checks.topup_id,excluded.topup_id),
               run_id=COALESCE(excluded.run_id,payment_checks.run_id)""",
            (self.scope, payment_id, source, topup_id, run_id, self.clock.now()),
        )

    async def webhook(self, data: dict[str, Any]) -> None:
        obj = data.get("object")
        if data.get("type") != "notification" or not isinstance(obj, dict):
            raise Problem(400, "Неизвестный формат уведомления.")
        if data.get("event") not in {"payment.succeeded", "payment.canceled"}:
            return
        payment_id = provider_id_of(obj.get("id"))
        if not payment_id:
            raise Problem(400, "В уведомлении отсутствует корректный ID платежа.")
        try:
            verified = await self.operator.get(payment_id)
        except OperatorError as exc:
            with self.db.connect(write=True) as conn:
                if exc.retryable:
                    self.enqueue(conn, payment_id, "webhook", None, None)
                else:
                    self.issue(conn, payment_id, "payment_lookup_rejected", None)
            if exc.retryable:
                raise Problem(503, "Проверка уведомления отложена.", "operator_unavailable") from exc
            return
        self.apply_verified(payment_id, verified, "webhook")
        with self.db.connect(write=True) as conn:
            conn.execute("DELETE FROM payment_checks WHERE scope=? AND provider_id=?", (self.scope, payment_id))

    async def process_check(self, job: sqlite3.Row) -> None:
        payment_id = job["provider_id"]
        try:
            payment = await self.operator.get(payment_id)
        except OperatorError as exc:
            with self.db.connect(write=True) as conn:
                if exc.retryable:
                    conn.execute(
                        """UPDATE payment_checks SET attempts=attempts+1,next_at=?
                           WHERE scope=? AND provider_id=?""",
                        (self.clock.now() + min(60, 2 ** min(job["attempts"], 6)), self.scope, payment_id),
                    )
                    return
                self.issue(conn, payment_id, "payment_lookup_rejected", None)
            payment = None
        credited = self.apply_verified(payment_id, payment, job["source"]) if payment else False
        with self.db.connect(write=True) as conn:
            conn.execute("DELETE FROM payment_checks WHERE scope=? AND provider_id=?", (self.scope, payment_id))
            if credited and job["source"] == "reconcile":
                conn.execute("UPDATE reconcile_status SET recovered=recovered+1 WHERE scope=?", (self.scope,))

    async def drain_checks(self) -> None:
        with self.db.connect() as conn:
            jobs = conn.execute(
                "SELECT * FROM payment_checks WHERE scope=? AND next_at<=? ORDER BY next_at LIMIT 32",
                (self.scope, self.clock.now()),
            ).fetchall()
        if jobs:
            await asyncio.gather(*(self.process_check(j) for j in jobs))

    async def reconcile(self) -> None:
        cutoff = self.clock.now()
        run_id = uuid4().hex
        pages = found = 0
        with self.db.connect(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO reconcile_status (scope) VALUES (?)", (self.scope,))
            state = conn.execute("SELECT * FROM reconcile_status WHERE scope=?", (self.scope,)).fetchone()
            conn.execute(
                "UPDATE reconcile_status SET run_id=?,seen_at=?,pages=0,found=0,recovered=0,last_error=NULL WHERE scope=?",
                (run_id, cutoff, self.scope),
            )
            active = conn.execute(
                """SELECT id,provider_id,created_at FROM topups
                   WHERE scope=? AND status IN ('creating','checking','pending') ORDER BY created_at""",
                (self.scope,),
            ).fetchall()
        full = state["last_full"] is None or cutoff >= state["last_full"] + 3_600
        with self.db.connect() as conn:
            first = conn.execute("SELECT MIN(created_at) FROM topups WHERE scope=?", (self.scope,)).fetchone()[0]
        start = (first if first is not None else cutoff) if full else state["checkpoint"] or cutoff
        open_without_id = min((r["created_at"] for r in active if not r["provider_id"]), default=cutoff)
        lower = max(0, min(start, open_without_id) - 300)
        params = {
            "created_at.gte": iso_time(lower), "created_at.lt": iso_time(cutoff),
            "limit": self.settings.reconcile_page_size,
        }
        cursors: set[str] = set()
        try:
            while True:
                page = await self.operator.page(params)
                if page.get("type") != "list" or not isinstance(page.get("items"), list):
                    raise OperatorError("Некорректная страница списка платежей.", retryable=True)
                pages += 1
                with self.db.connect(write=True) as conn:
                    for item in page["items"]:
                        if not isinstance(item, dict):
                            continue
                        pid, tid = provider_id_of(item.get("id")), metadata_id(item)
                        if not pid or not tid:
                            continue
                        row = conn.execute("SELECT * FROM topups WHERE id=? AND scope=?", (tid, self.scope)).fetchone()
                        if not row or row["status"] in {"credited", "canceled", "conflict"}:
                            continue
                        self.enqueue(conn, pid, "reconcile", tid, run_id)
                        found += 1
                cursor = page.get("next_cursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or len(cursor) > 512 or cursor in cursors or pages >= 10_000:
                    raise OperatorError("Оператор вернул некорректный курсор списка.", retryable=True)
                cursors.add(cursor)
                params["cursor"] = cursor
        except OperatorError as exc:
            with self.db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE reconcile_status SET pages=?,found=?,last_error=? WHERE scope=?",
                    (pages, found, exc.hint, self.scope),
                )
            return
        with self.db.connect(write=True) as conn:
            for row in active:
                if row["provider_id"]:
                    self.enqueue(conn, row["provider_id"], "reconcile", row["id"], run_id)
            collisions = conn.execute(
                """SELECT topup_id FROM payment_checks WHERE scope=? AND topup_id IS NOT NULL
                   GROUP BY topup_id HAVING COUNT(*) > 1""", (self.scope,)
            ).fetchall()
            for collision in collisions:
                target = conn.execute("SELECT * FROM topups WHERE id=?", (collision["topup_id"],)).fetchone()
                self.issue(conn, target["provider_id"] or target["id"], "multiple_payments", target)
            # A failed page never advances the checkpoint. Candidates survive a restart independently.
            conn.execute(
                "UPDATE reconcile_status SET checkpoint=?,last_full=?,pages=?,found=?,last_error=NULL WHERE scope=?",
                (cutoff, cutoff if full else state["last_full"], pages, found, self.scope),
            )

    def diagnostics(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM reconcile_status WHERE scope=?", (self.scope,)).fetchone()
            pending = conn.execute("SELECT COUNT(*) FROM payment_checks WHERE scope=?", (self.scope,)).fetchone()[0]
        data = dict(row) if row else {"checkpoint": None, "pages": 0, "last_error": None}
        return {"enabled": self.enabled, "pending": pending, **data}

    async def run(self) -> None:
        while True:
            try:
                now = self.clock.now()
                if self.run_requested or (self.enabled and now >= self.next_run):
                    self.run_requested = False
                    self.next_run = now + max(1, self.settings.reconcile_interval)
                    await self.reconcile()
                await self.drain_checks()
                with self.db.connect() as conn:
                    creates = conn.execute(
                        """SELECT id FROM topups WHERE scope=? AND status IN ('creating','checking')
                           AND provider_id IS NULL AND next_attempt<=? AND created_at>?
                           ORDER BY next_attempt LIMIT 8""",
                        (self.scope, now, now - DAY),
                    ).fetchall()
                if creates:
                    await asyncio.gather(*(self.create_at_operator(row["id"]) for row in creates))
            except (sqlite3.Error, ValueError):
                log.warning("Payment recovery will retry the current work.")
            await asyncio.sleep(0.35)
