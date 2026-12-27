from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .money import format_units


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    hint TEXT NOT NULL,
    allow_live INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE INDEX IF NOT EXISTS keys_by_owner ON api_keys(user_id, created_at);
CREATE TABLE IF NOT EXISTS wallets (
    user_id TEXT PRIMARY KEY REFERENCES users(id),
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance BETWEEN 0 AND 1000000000000000000),
    reserved INTEGER NOT NULL DEFAULT 0 CHECK (reserved BETWEEN 0 AND balance)
);
CREATE TABLE IF NOT EXISTS topups (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    request_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL,
    body TEXT NOT NULL,
    idempotence_key TEXT NOT NULL UNIQUE,
    provider_id TEXT,
    confirmation_url TEXT,
    reason TEXT,
    reason_code TEXT,
    source TEXT,
    created_at REAL NOT NULL,
    paid_at REAL,
    credited_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL,
    UNIQUE (user_id, request_id),
    UNIQUE (scope, provider_id)
);
CREATE INDEX IF NOT EXISTS topups_by_owner ON topups(user_id, created_at);
CREATE INDEX IF NOT EXISTS topups_open ON topups(scope, status, next_attempt);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    request_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    channel TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    quote TEXT NOT NULL,
    limit_rub INTEGER NOT NULL CHECK (limit_rub >= 0),
    active_rub INTEGER NOT NULL CHECK (active_rub BETWEEN 0 AND limit_rub),
    amount_rub INTEGER NOT NULL DEFAULT 0 CHECK (amount_rub >= 0),
    initial_usd INTEGER NOT NULL DEFAULT 0,
    active_usd INTEGER NOT NULL DEFAULT 0 CHECK (active_usd >= 0),
    amount_usd INTEGER,
    usd_status TEXT NOT NULL,
    usd_key_id TEXT,
    usd_attempts INTEGER NOT NULL DEFAULT 0,
    usd_next REAL,
    generation_id TEXT UNIQUE,
    session_id TEXT NOT NULL UNIQUE,
    reason TEXT,
    reason_code TEXT,
    response_text TEXT,
    response_json TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    received_at REAL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    closed_at REAL,
    UNIQUE (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS orders_by_owner ON orders(user_id, created_at);
CREATE INDEX IF NOT EXISTS orders_recovery ON orders(status, expires_at);
CREATE INDEX IF NOT EXISTS orders_usd ON orders(usd_status, usd_next);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    entry_kind TEXT NOT NULL,
    delta INTEGER NOT NULL,
    topup_id TEXT UNIQUE REFERENCES topups(id),
    order_id TEXT UNIQUE REFERENCES orders(id),
    provider_key TEXT UNIQUE,
    source TEXT NOT NULL,
    created_at REAL NOT NULL,
    CHECK (
        (entry_kind = 'credit' AND delta > 0 AND topup_id IS NOT NULL AND order_id IS NULL)
        OR
        (entry_kind = 'debit' AND delta < 0 AND order_id IS NOT NULL AND topup_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS ledger_by_owner ON ledger(user_id, created_at);
CREATE TABLE IF NOT EXISTS fx_rates (
    date TEXT NOT NULL,
    source TEXT NOT NULL,
    official_date TEXT NOT NULL,
    rate TEXT NOT NULL,
    PRIMARY KEY (date, source)
);
CREATE TABLE IF NOT EXISTS payment_checks (
    scope TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    source TEXT NOT NULL,
    topup_id TEXT,
    run_id TEXT,
    next_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, provider_id)
);
CREATE INDEX IF NOT EXISTS checks_due ON payment_checks(scope, next_at);
CREATE TABLE IF NOT EXISTS payment_issues (
    scope TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    topup_id TEXT,
    noticed_at REAL NOT NULL,
    PRIMARY KEY (scope, provider_id, reason)
);
CREATE TABLE IF NOT EXISTS reconcile_status (
    scope TEXT PRIMARY KEY,
    checkpoint REAL,
    last_full REAL,
    run_id TEXT,
    seen_at REAL,
    pages INTEGER NOT NULL DEFAULT 0,
    found INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
PRAGMA user_version = 1;
"""


class Database:
    def __init__(self, path: str):
        self.path = Path(path)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                # The check and the write must share the same writer lock.
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()


def wallet_row(conn: sqlite3.Connection, user_id: str) -> dict[str, str]:
    row = conn.execute("SELECT balance, reserved FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
    return {
        "balance_rub": format_units(row["balance"]),
        "reserved_rub": format_units(row["reserved"]),
        "available_rub": format_units(row["balance"] - row["reserved"]),
    }
