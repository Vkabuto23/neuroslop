from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import sqlite3
from typing import Any
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from .config import Clock, Settings, iso_time
from .db import Database
from .money import Problem


SESSION_COOKIE = "neuroslop_session"
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PASSWORDS = PasswordHasher()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, db: Database, clock: Clock, settings: Settings):
        self.db = db
        self.clock = clock
        self.settings = settings
        self.dummy_hash: str | None = None

    async def register(self, data: dict[str, Any]) -> tuple[str, str]:
        raw_email = data.get("email")
        password = data.get("password")
        mail = raw_email.strip().casefold() if isinstance(raw_email, str) else ""
        if len(mail) > 254 or not EMAIL.fullmatch(mail):
            raise Problem(400, "Введите действительный адрес электронной почты.")
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise Problem(400, "Пароль должен содержать от 8 до 128 символов.")
        digest = await asyncio.to_thread(PASSWORDS.hash, password)
        user_id, token = uuid4().hex, secrets.token_urlsafe(32)
        now = self.clock.now()
        try:
            with self.db.connect(write=True) as conn:
                conn.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (user_id, mail, digest, now))
                conn.execute("INSERT INTO wallets (user_id) VALUES (?)", (user_id,))
                conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash(token), user_id, now + self.settings.session_ttl))
        except sqlite3.IntegrityError as exc:
            raise Problem(409, "Аккаунт с таким адресом уже существует.") from exc
        return user_id, token

    async def login(self, data: dict[str, Any]) -> tuple[str, str]:
        mail = data.get("email")
        password = data.get("password")
        if not isinstance(mail, str) or not isinstance(password, str) or len(mail) > 254 or len(password) > 128:
            raise Problem(401, "Неверная почта или пароль.", "invalid_credentials")
        with self.db.connect() as conn:
            user = conn.execute(
                "SELECT id, password_hash FROM users WHERE email = ?", (mail.strip().casefold(),)
            ).fetchone()
        if not user and not self.dummy_hash:
            self.dummy_hash = await asyncio.to_thread(PASSWORDS.hash, secrets.token_urlsafe(24))
        try:
            valid = await asyncio.to_thread(PASSWORDS.verify, user["password_hash"] if user else self.dummy_hash, password)
        except VerificationError:
            valid = False
        if not user or not valid:
            raise Problem(401, "Неверная почта или пароль.", "invalid_credentials")
        token = secrets.token_urlsafe(32)
        now = self.clock.now()
        with self.db.connect(write=True) as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash(token), user["id"], now + self.settings.session_ttl))
        return user["id"], token

    def session_user(self, token: str | None) -> str:
        if token and len(token) <= 128:
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT user_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
                    (token_hash(token), self.clock.now()),
                ).fetchone()
            if row:
                return row["user_id"]
        raise Problem(401, "Войдите в личный кабинет.", "authentication_required")

    def logout(self, token: str | None) -> None:
        if token and len(token) <= 128:
            with self.db.connect(write=True) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))

    def list_keys(self, user_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM api_keys WHERE user_id = ? ORDER BY created_at DESC, id DESC", (user_id,)
            ).fetchall()
        return [self.key_view(row) for row in rows]

    def create_key(self, user_id: str, data: dict[str, Any], live_allowed: bool) -> dict[str, Any]:
        name = data.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 96:
            raise Problem(400, "Введите название ключа от 1 до 96 символов.")
        allow_live = data.get("allow_live") is True
        if allow_live and not live_allowed:
            raise Problem(403, "Платный доступ через API выключен на сервере.")
        token = "ns_" + secrets.token_urlsafe(32)
        key_id = uuid4().hex
        with self.db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (key_id, user_id, name.strip(), token_hash(token), "ns_…" + token[-4:], allow_live, self.clock.now()),
            )
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return {**self.key_view(row), "key": token}

    def revoke_key(self, user_id: str, key_id: str) -> None:
        with self.db.connect(write=True) as conn:
            changed = conn.execute(
                "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ? AND user_id = ?",
                (self.clock.now(), key_id, user_id),
            ).rowcount
            if not changed:
                raise Problem(404, "Ключ не найден.", "not_found")

    def api_key_user(self, authorization: str | None) -> tuple[str, bool]:
        if authorization and len(authorization) <= 160:
            header_type, _, token = authorization.partition(" ")
            if header_type.lower() == "bearer" and token.startswith("ns_"):
                with self.db.connect() as conn:
                    row = conn.execute(
                        "SELECT user_id, allow_live FROM api_keys WHERE token_hash = ? AND revoked_at IS NULL",
                        (token_hash(token),),
                    ).fetchone()
                if row:
                    return row["user_id"], bool(row["allow_live"])
        raise Problem(401, "Неверный или отозванный API-ключ.", "invalid_api_key")

    @staticmethod
    def key_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"], "name": row["name"], "hint": row["hint"],
            "created_at": iso_time(row["created_at"]), "revoked_at": iso_time(row["revoked_at"]),
            "allow_live": bool(row["allow_live"]),
        }
