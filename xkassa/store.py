"""Operator storage. Each domain change uses a short SQLite transaction."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterator
from uuid import uuid4

from .config import Config
from .contract import (
    DAY_US, APIError, ListRequest, PaymentRequest, format_amount, iso_time,
    json_string, make_cursor, timestamp,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
  id TEXT PRIMARY KEY,
  shop_id TEXT NOT NULL,
  amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
  status TEXT NOT NULL CHECK(status IN ('pending','succeeded','canceled')),
  created_at INTEGER NOT NULL,
  captured_at INTEGER,
  return_url TEXT NOT NULL,
  confirmation_url TEXT NOT NULL,
  description TEXT,
  metadata TEXT NOT NULL,
  payment_method TEXT,
  card_last4 TEXT,
  cancellation_party TEXT,
  cancellation_reason TEXT,
  delivery_override TEXT
);
CREATE INDEX IF NOT EXISTS payment_list_order ON payments(shop_id, created_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS creation_requests (
  shop_id TEXT NOT NULL,
  key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  initial_response TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (shop_id, key)
);
CREATE TABLE IF NOT EXISTS outbox (
  payment_id TEXT PRIMARY KEY REFERENCES payments(id),
  event TEXT NOT NULL,
  payload TEXT NOT NULL,
  event_at INTEGER NOT NULL,
  mode TEXT NOT NULL CHECK(mode IN ('normal','hold','drop')),
  state TEXT NOT NULL CHECK(state IN ('pending','held','dropped','delivered','expired')),
  next_attempt_at INTEGER,
  automatic_tries INTEGER NOT NULL DEFAULT 0,
  manual_remaining INTEGER NOT NULL DEFAULT 0,
  lease_until INTEGER,
  lease_token TEXT
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(state, next_attempt_at, event_at);
CREATE TABLE IF NOT EXISTS delivery_attempts (
  payment_id TEXT NOT NULL REFERENCES outbox(payment_id),
  number INTEGER NOT NULL,
  attempted_at INTEGER NOT NULL,
  status_code INTEGER,
  error TEXT,
  manual INTEGER NOT NULL CHECK(manual IN (0, 1)),
  PRIMARY KEY (payment_id, number)
);
CREATE TABLE IF NOT EXISTS demo_settings (
  shop_id TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'normal' CHECK(mode IN ('normal','hold','drop')),
  create_delay_seconds REAL NOT NULL DEFAULT 0,
  create_error INTEGER,
  list_error INTEGER,
  get_error INTEGER
);
"""

MODE_STATE = {"normal": "pending", "hold": "held", "drop": "dropped"}


@dataclass(frozen=True)
class Delivery:
    payment_id: str
    payload: str
    lease_token: str
    attempted_at: int
    manual: bool


class Store:
    def __init__(self, config: Config, clock: Callable[[], float] = time.time):
        self.config = config
        self.clock = clock

    def now(self) -> int:
        return round(self.clock() * 1_000_000)

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.config.db_path, timeout=4.0, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if not write:
                yield db
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def initialize(self) -> None:
        self.config.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO demo_settings (shop_id) VALUES (?)",
                (self.config.shop_id,),
            )

    def healthcheck(self) -> None:
        with self.connection() as db:
            db.execute("SELECT id FROM payments LIMIT 1").fetchone()

    def _payment(self, db: sqlite3.Connection, payment_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM payments WHERE id = ? AND shop_id = ?",
            (payment_id, self.config.shop_id),
        ).fetchone()
        if row is None:
            raise APIError(404, "Payment not found")
        return row

    def confirmation_url(self, payment_id: str) -> str:
        return f"{self.config.public_url.rstrip('/')}/checkout/{payment_id}"

    def payment_object(self, row: sqlite3.Row) -> dict:
        succeeded = row["status"] == "succeeded"
        result = {
            "id": row["id"],
            "status": row["status"],
            "amount": {"value": format_amount(row["amount_minor"]), "currency": "RUB"},
            "recipient": {"account_id": row["shop_id"], "gateway_id": row["shop_id"]},
            "created_at": iso_time(row["created_at"]),
            "paid": succeeded,
            "test": True,
            "refundable": succeeded,
            "metadata": json.loads(row["metadata"]),
        }
        if row["description"] is not None:
            result["description"] = row["description"]
        if row["status"] == "pending":
            result["confirmation"] = {
                "type": "redirect",
                # GET advertises the current address. POST replays use their original snapshot.
                "confirmation_url": self.confirmation_url(row["id"]),
            }
        if row["captured_at"] is not None:
            result["captured_at"] = iso_time(row["captured_at"])
            result["refunded_amount"] = {"value": "0.00", "currency": "RUB"}
        if row["payment_method"]:
            result["payment_method"] = {
                "id": row["id"],
                "type": row["payment_method"],
                "saved": False,
            }
            if row["card_last4"]:
                result["payment_method"]["card"] = {
                    "first6": "000000",
                    "last4": row["card_last4"],
                    "expiry_month": "12",
                    "expiry_year": "2039",
                    "card_type": "Unknown",
                }
        if row["cancellation_reason"]:
            result["cancellation_details"] = {
                "party": row["cancellation_party"],
                "reason": row["cancellation_reason"],
            }
        return result

    def get_payment(self, payment_id: str) -> dict:
        with self.connection() as db:
            return self.payment_object(self._payment(db, payment_id))

    def checkout(self, payment_id: str) -> sqlite3.Row:
        with self.connection() as db:
            return self._payment(db, payment_id)

    def create_payment(self, key: str, payment: PaymentRequest) -> dict:
        shop = self.config.shop_id
        with self.connection(write=True) as db:
            now = self.now()
            prior = db.execute(
                "SELECT * FROM creation_requests WHERE shop_id = ? AND key = ?",
                (shop, key),
            ).fetchone()
            if prior and now < prior["created_at"] + DAY_US:
                if prior["request_hash"] != payment.request_hash:
                    raise APIError(400, "Idempotence key reused with different data", "Idempotence-Key")
                return json.loads(prior["initial_response"])

            payment_id = str(uuid4())
            checkout_url = self.confirmation_url(payment_id)
            db.execute(
                """INSERT INTO payments
                   (id, shop_id, amount_minor, status, created_at, return_url,
                    confirmation_url, description, metadata, payment_method)
                   VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)""",
                (
                    payment_id, shop, payment.amount_minor, now, payment.return_url,
                    checkout_url, payment.description, json_string(payment.metadata),
                    payment.payment_method,
                ),
            )
            result = self.payment_object(self._payment(db, payment_id))
            db.execute(
                """INSERT INTO creation_requests
                   (shop_id, key, request_hash, initial_response, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(shop_id, key) DO UPDATE SET
                      request_hash = excluded.request_hash,
                      initial_response = excluded.initial_response,
                      created_at = excluded.created_at""",
                (shop, key, payment.request_hash, json_string(result), now),
            )
        return result

    def list_payments(self, request: ListRequest) -> dict:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        try:
            earliest = now.replace(year=now.year - 3)
        except ValueError:
            earliest = now.replace(year=now.year - 3, day=28)
        clauses = ["shop_id = ?", "created_at >= ?"]
        args: list[object] = [self.config.shop_id, timestamp(earliest)]
        if request.status is not None:
            clauses.append("status = ?")
            args.append(request.status)
        if request.payment_method is not None:
            clauses.append("payment_method = ?")
            args.append(request.payment_method)
        # Column names and comparisons come from the contract's fixed filter table.
        for column, comparison, value in request.date_filters:
            clauses.append(f"{column} {comparison} ?")
            args.append(value)
        if request.cursor is not None:
            clauses.append("(created_at, id) < (?, ?)")
            args.extend(request.cursor)
        args.append(request.limit + 1)
        where = " AND ".join(clauses)
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM payments WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                args,
            ).fetchall()
        selected = rows[:request.limit]
        result = {"type": "list", "items": [self.payment_object(row) for row in selected]}
        if len(rows) > request.limit:
            last = selected[-1]
            result["next_cursor"] = make_cursor(last["created_at"], last["id"], request.filter_tag)
        return result

    def _settings(self, db: sqlite3.Connection) -> sqlite3.Row:
        return db.execute(
            "SELECT * FROM demo_settings WHERE shop_id = ?", (self.config.shop_id,)
        ).fetchone()

    def settings(self) -> dict:
        with self.connection() as db:
            result = dict(self._settings(db))
            result.pop("shop_id")
            return result

    def set_mode(self, mode: str) -> None:
        with self.connection(write=True) as db:
            db.execute(
                "UPDATE demo_settings SET mode = ? WHERE shop_id = ?", (mode, self.config.shop_id)
            )

    def set_failures(self, changes: dict) -> dict:
        with self.connection(write=True) as db:
            current = dict(self._settings(db))
            current.update(changes)
            db.execute(
                """UPDATE demo_settings
                   SET create_delay_seconds=?, create_error=?, list_error=?, get_error=?
                   WHERE shop_id=?""",
                (
                    current["create_delay_seconds"], current["create_error"],
                    current["list_error"], current["get_error"], self.config.shop_id,
                ),
            )
        return self.settings()

    def settle(
        self, payment_id: str, last4: str | None, reason: str | None = None
    ) -> sqlite3.Row:
        """A terminal payment and its notification always commit together."""
        with self.connection(write=True) as db:
            row = self._payment(db, payment_id)
            if row["status"] != "pending":
                return row
            now = self.now()
            succeeded = reason is None
            status = "succeeded" if succeeded else "canceled"
            party = {"insufficient_funds": "payment_network", "canceled_by_merchant": "merchant"}
            db.execute(
                """UPDATE payments SET status=?, captured_at=?, payment_method=?, card_last4=?,
                   cancellation_party=?, cancellation_reason=? WHERE id=?""",
                (
                    status, now if succeeded else None, "bank_card" if last4 else row["payment_method"],
                    last4, party.get(reason), reason, payment_id,
                ),
            )
            row = self._payment(db, payment_id)
            mode = (row["delivery_override"] or self._settings(db)["mode"]) if self.config.controls else "normal"
            event = f"payment.{status}"
            payload = json_string({
                "type": "notification", "event": event, "object": self.payment_object(row),
            })
            db.execute(
                """INSERT INTO outbox
                   (payment_id, event, payload, event_at, mode, state, next_attempt_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (payment_id, event, payload, now, mode, MODE_STATE[mode],
                 now if mode == "normal" else None),
            )
            return row

    @staticmethod
    def _state(row: sqlite3.Row, now: int) -> str:
        if row["state"] in {"pending", "held"} and now >= row["event_at"] + DAY_US:
            return "expired"
        return row["state"]

    def change_delivery(self, payment_id: str, action: str, count: int = 1) -> dict:
        with self.connection(write=True) as db:
            self._payment(db, payment_id)
            row = db.execute("SELECT * FROM outbox WHERE payment_id=?", (payment_id,)).fetchone()
            now = self.now()
            if action == "repeat":
                if not row:
                    raise APIError(400, "This payment has no notification yet")
                if row["manual_remaining"] + count > 20:
                    raise APIError(400, "Wait for scheduled test replays")
                db.execute(
                    "UPDATE outbox SET manual_remaining=manual_remaining+? WHERE payment_id=?",
                    (count, payment_id),
                )
            else:
                mode = {"hold": "hold", "drop": "drop", "release": "normal"}[action]
                db.execute("UPDATE payments SET delivery_override=? WHERE id=?", (mode, payment_id))
                if row is not None and row["state"] != "delivered":
                    state = MODE_STATE[mode]
                    if state != "dropped" and now >= row["event_at"] + DAY_US:
                        state = "expired"
                    db.execute(
                        """UPDATE outbox SET mode=?, state=?, next_attempt_at=? WHERE payment_id=?""",
                        (mode, state, now if state == "pending" else None, payment_id),
                    )
        return self.hook_info(payment_id)

    def hook_info(self, payment_id: str) -> dict:
        with self.connection() as db:
            payment = self._payment(db, payment_id)
            row = db.execute("SELECT * FROM outbox WHERE payment_id=?", (payment_id,)).fetchone()
            if row is None:
                return {
                    "payment_id": payment_id,
                    "mode": payment["delivery_override"] or self._settings(db)["mode"],
                    "state": "not_scheduled", "event": None, "attempts": [],
                    "batch_pending": 0, "next_attempt_at": None, "event_at": None,
                }
            attempts = [
                {
                    "number": attempt["number"],
                    "attempted_at": iso_time(attempt["attempted_at"]),
                    "status_code": attempt["status_code"],
                    "error": attempt["error"],
                    "manual": bool(attempt["manual"]),
                }
                for attempt in db.execute(
                    "SELECT * FROM delivery_attempts WHERE payment_id=? ORDER BY number",
                    (payment_id,),
                )
            ]
            state = self._state(row, self.now())
            schedule = row["next_attempt_at"] if state == "pending" else None
            return {
                "payment_id": payment_id, "mode": row["mode"], "state": state,
                "event": row["event"], "event_at": iso_time(row["event_at"]),
                "next_attempt_at": iso_time(schedule) if schedule is not None else None,
                "attempts": attempts, "batch_pending": row["manual_remaining"],
            }

    def recent(self) -> list[sqlite3.Row]:
        with self.connection() as db:
            return db.execute(
                """SELECT * FROM payments WHERE shop_id=?
                   ORDER BY created_at DESC, id DESC LIMIT 50""",
                (self.config.shop_id,),
            ).fetchall()

    def claim(self, count: int = 4) -> list[Delivery]:
        with self.connection(write=True) as db:
            now = self.now()
            rows = db.execute(
                """SELECT outbox.* FROM outbox JOIN payments ON payments.id=outbox.payment_id
                   WHERE payments.shop_id=? AND (lease_until IS NULL OR lease_until<=?)
                   AND (manual_remaining>0 OR
                        (state='pending' AND next_attempt_at<=? AND event_at>?))
                   ORDER BY manual_remaining>0 DESC, COALESCE(next_attempt_at,event_at), event_at
                   LIMIT ?""",
                (self.config.shop_id, now, now, now - DAY_US, count),
            ).fetchall()
            jobs = []
            # An interrupted worker leaves its claim available again after the short lease.
            lease_until = now + round((self.config.delivery_timeout * 3 + 4) * 1_000_000)
            for row in rows:
                token = str(uuid4())
                db.execute(
                    "UPDATE outbox SET lease_token=?, lease_until=? WHERE payment_id=?",
                    (token, lease_until, row["payment_id"]),
                )
                jobs.append(
                    Delivery(row["payment_id"], row["payload"], token, now, row["manual_remaining"] > 0)
                )
            return jobs

    def finish(self, job: Delivery, status: int | None, error: str | None) -> None:
        with self.connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM outbox WHERE payment_id=? AND lease_token=?",
                (job.payment_id, job.lease_token),
            ).fetchone()
            if not row:
                return
            db.execute(
                """INSERT INTO delivery_attempts
                   (payment_id, number, attempted_at, status_code, error, manual)
                   SELECT ?, COALESCE(MAX(number),0)+1, ?, ?, ?, ?
                   FROM delivery_attempts WHERE payment_id=?""",
                (job.payment_id, job.attempted_at, status, error, int(job.manual), job.payment_id),
            )
            tries = row["automatic_tries"] + int(not job.manual)
            state = self._state(row, self.now())
            next_time = row["next_attempt_at"] if state == "pending" else None
            if status == 200:
                state, next_time = "delivered", None
            elif state == "pending" and not job.manual:
                max_index = len(self.config.retry_seconds) - 1
                delay = self.config.retry_seconds[min(tries - 1, max_index)]
                next_time = min(row["event_at"] + DAY_US, self.now() + delay * 1_000_000)
            db.execute(
                """UPDATE outbox SET state=?, next_attempt_at=?, automatic_tries=?,
                   manual_remaining=?, lease_token=NULL, lease_until=NULL WHERE payment_id=?""",
                (state, next_time, tries, row["manual_remaining"] - int(job.manual), job.payment_id),
            )
