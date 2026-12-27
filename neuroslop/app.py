from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .auth import SESSION_COOKIE, Auth
from .catalog import Catalog
from .config import Clock, Settings
from .db import Database, wallet_row
from .money import Problem, decimal_value
from .orders import Orders
from .payments import Payments
from .web import router as web_router


log = logging.getLogger(__name__)
MAX_BODY = 128 * 1024


@dataclass(slots=True)
class State:
    db: Database
    settings: Settings
    clock: Clock
    auth: Auth
    payments: Payments
    catalog: Catalog
    orders: Orders


def state(req: Request) -> State:
    return req.app.state.neuroslop


def browser_origin(req: Request) -> None:
    origin = req.headers.get("origin")
    if req.headers.get("sec-fetch-site") == "cross-site":
        raise Problem(403, "Откройте действие из кабинета Нейрослопа.")
    if origin:
        expected = urlsplit(state(req).settings.public_url)
        allowed = {f"{expected.scheme}://{expected.netloc}", f"{req.url.scheme}://{req.url.netloc}"}
        if origin not in allowed:
            raise Problem(403, "Откройте действие из кабинета Нейрослопа.")


async def json_object(req: Request) -> dict[str, Any]:
    if req.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise Problem(415, "Передайте JSON с Content-Type application/json.")
    body = bytearray()
    async for chunk in req.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise Problem(413, "Слишком большой запрос.")
        body.extend(chunk)
    try:
        data = json.loads(body, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError("JSON object expected")
    except (ValueError, RecursionError) as exc:
        raise Problem(400, "Неверный формат JSON.") from exc
    return data


def controls(req: Request) -> State:
    s = state(req)
    if not s.settings.controls or s.settings.payments_mode != "local":
        raise Problem(404, "Страница не найдена.", "not_found")
    if req.method != "GET":
        browser_origin(req)
    return s


def current_user(req: Request) -> str:
    return state(req).auth.session_user(req.cookies.get(SESSION_COOKIE))


def account_view(s: State, uid: str) -> dict[str, Any]:
    with s.db.connect() as conn:
        user = conn.execute("SELECT id,email FROM users WHERE id=?", (uid,)).fetchone()
        wallet = wallet_row(conn, uid)
    return {
        **dict(user), **wallet, **s.orders.budget_view(), "operator_name": s.settings.operator_name,
        "mode": "demo", "payments_mode": s.settings.payments_mode,
    }


def session_response(s: State, uid: str, token: str, code: int) -> JSONResponse:
    response = JSONResponse(account_view(s, uid), status_code=code)
    response.set_cookie(
        SESSION_COOKIE, token, max_age=s.settings.session_ttl, httponly=True,
        secure=s.settings.secure_cookie, samesite="lax", path="/",
    )
    return response


def create_app(
    settings: Settings | None = None, *, clock: Clock | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    config = settings or Settings.from_env()
    app_clock = clock or Clock()
    db = Database(config.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.initialize()
        async with httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False) as http:
            auth = Auth(db, app_clock, config)
            payments = Payments(db, app_clock, config, http)
            catalog = Catalog(db, app_clock, config, http)
            orders = Orders(db, app_clock, config, catalog, http)
            app.state.neuroslop = State(db, config, app_clock, auth, payments, catalog, orders)
            orders.recover_at_start()
            workers = [
                asyncio.create_task(service()) for service in (payments.run, catalog.refresh_loop, orders.run)
            ]
            try:
                yield
            finally:
                active = workers + list(orders.tasks)
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)

    app = FastAPI(title="Нейрослоп", lifespan=lifespan)

    @app.middleware("http")
    async def response_headers(req: Request, call_next):
        response = await call_next(req)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if req.url.path.startswith(("/api/", "/v1/", "/__demo/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Problem)
    async def api_error(req: Request, exc: Problem):
        headers = {"X-Neuroslop-Order-Id": exc.order_id} if exc.order_id else None
        if req.url.path.startswith("/v1/"):
            kind = "authentication_error" if exc.status == 401 else ("server_error" if exc.status >= 500 else "invalid_request_error")
            return JSONResponse(
                {"error": {"message": exc.detail, "type": kind, "code": exc.code}},
                status_code=exc.status, headers=headers,
            )
        return JSONResponse(
            {"detail": exc.detail, "code": exc.code, **({"order_id": exc.order_id} if exc.order_id else {})},
            status_code=exc.status, headers=headers,
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def storage_error(req: Request, exc: sqlite3.OperationalError):
        log.warning("Storage was not available for a request.")
        return await api_error(req, Problem(503, "Хранилище занято. Повторите проверку чуть позже.", "storage_unavailable"))

    @app.get("/healthz")
    async def health():
        with db.connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "service": "neuroslop"}

    @app.post("/api/auth/register", status_code=201)
    async def register(req: Request) -> Response:
        browser_origin(req)
        s = state(req)
        uid, token = await s.auth.register(await json_object(req))
        return session_response(s, uid, token, 201)

    @app.post("/api/auth/login")
    async def login(req: Request) -> Response:
        browser_origin(req)
        s = state(req)
        uid, token = await s.auth.login(await json_object(req))
        return session_response(s, uid, token, 200)

    @app.post("/api/auth/logout", status_code=204)
    async def logout(req: Request) -> Response:
        browser_origin(req)
        s = state(req)
        s.auth.logout(req.cookies.get(SESSION_COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE, secure=s.settings.secure_cookie, httponly=True, samesite="lax")
        return response

    @app.get("/api/me")
    async def me(req: Request):
        return account_view(state(req), current_user(req))

    @app.get("/api/keys")
    async def keys(req: Request):
        return {"items": state(req).auth.list_keys(current_user(req))}

    @app.post("/api/keys", status_code=201)
    async def create_key(req: Request):
        browser_origin(req)
        s = state(req)
        user = current_user(req)
        return s.auth.create_key(user, await json_object(req), s.orders.live_available and config.live_api_enabled)

    @app.delete("/api/keys/{key_id}", status_code=204)
    async def revoke_key(req: Request, key_id: str) -> Response:
        browser_origin(req)
        state(req).auth.revoke_key(current_user(req), key_id)
        return Response(status_code=204)

    @app.get("/api/models")
    async def catalog(req: Request, mode: str = "demo"):
        return await state(req).catalog.view(current_user(req), mode)

    @app.get("/api/history")
    async def history(req: Request):
        user = current_user(req)
        s = state(req)
        with s.db.connect() as conn:
            wallet = wallet_row(conn, user)
            topups = conn.execute("SELECT * FROM topups WHERE user_id=? ORDER BY created_at DESC LIMIT 300", (user,)).fetchall()
            orders = conn.execute("SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 300", (user,)).fetchall()
        combined = [s.payments.view(r) for r in topups] + [s.orders.view(r) for r in orders]
        combined.sort(key=lambda i: (i["created_at"], i["id"]), reverse=True)
        return {"wallet": wallet, "items": combined}

    @app.post("/api/topups")
    async def topup(req: Request):
        browser_origin(req)
        user = current_user(req)
        result = await state(req).payments.create(user, await json_object(req))
        return JSONResponse(result, status_code=202 if result["status"] in {"checking", "creating"} else 201)

    @app.get("/api/topups/{topup_id}")
    async def topup_info(req: Request, topup_id: str):
        return state(req).payments.detail(current_user(req), topup_id)

    @app.post("/webhooks/payments", include_in_schema=False)
    async def webhook(req: Request) -> Response:
        await state(req).payments.webhook(await json_object(req))
        return Response(status_code=200)

    @app.post("/api/chat")
    async def chat(req: Request):
        browser_origin(req)
        user = current_user(req)
        orders = state(req).orders
        row = await orders.accept(user, await json_object(req), "chat", True)
        return JSONResponse(orders.view(row), status_code=200 if row["status"] in {"paid", "rejected"} else 202)

    @app.get("/api/orders/{order_id}")
    async def order_info(req: Request, order_id: str):
        orders = state(req).orders
        return orders.view(orders.detail_row(current_user(req), order_id))

    @app.post("/v1/chat/completions")
    async def chat_completions(req: Request):
        s = state(req)
        user, live_allowed = s.auth.api_key_user(req.headers.get("authorization"))
        data = await json_object(req)
        if attempt := req.headers.get("idempotency-key"):
            data["request_id"] = attempt
        if limit := req.headers.get("x-neuroslop-limit-rub"):
            data["limit_rub"] = limit
        if limit_usd := req.headers.get("x-neuroslop-limit-usd"):
            data["limit_usd"] = limit_usd
        if req.headers.get("x-neuroslop-live") in {"1", "true"}:
            data["live"] = True
        row = await s.orders.accept(user, data, "api", live_allowed and s.settings.live_api_enabled)
        result = await s.orders.wait_for_result(user, row["id"])
        if result["status"] != "paid":
            status = {
                "rejected": 402, "failed": 502, "uncertain": 504, "unconfirmed": 504, "review": 409
            }.get(result["status"], 504)
            raise Problem(
                status, result["reason"] or "Запрос ещё выполняется. Откройте заказ в кабинете.",
                result["reason_code"] or "order_pending", result["id"],
            )
        answer = {
            "id": "chatcmpl-" + result["id"],
            "object": "chat.completion", "created": int(result["created_at"]), "model": result["model"],
            **json.loads(result["response_json"]),
        }
        return JSONResponse(answer, headers={"X-Neuroslop-Order-Id": result["id"]})

    @app.get("/__demo/reconcile", include_in_schema=False)
    async def reconciliation_info(req: Request):
        return controls(req).payments.diagnostics()

    @app.post("/__demo/reconcile", include_in_schema=False)
    async def reconciliation_control(req: Request):
        s = controls(req)
        data = await json_object(req)
        if isinstance(data.get("enabled"), bool):
            s.payments.enabled = data["enabled"]
            s.payments.next_run = s.clock.now()
            if not s.payments.enabled:
                s.payments.run_requested = False
        if data.get("run") is True:
            s.payments.run_requested = True
        return s.payments.diagnostics()

    @app.post("/__demo/clock", include_in_schema=False)
    async def test_clock(req: Request):
        s = controls(req)
        data = await json_object(req)
        try:
            if data.get("reset") is True:
                s.clock.offset = 0.0
            else:
                seconds = decimal_value(data.get("advance_seconds"))
                if abs(seconds) > 31_536_000:
                    raise ValueError("Invalid clock offset")
                s.clock.offset += float(seconds)
        except ValueError as exc:
            raise Problem(400, "Укажите допустимое смещение часов.") from exc
        return {"offset_seconds": s.clock.offset}

    @app.get("/__demo/models", include_in_schema=False)
    async def model_stats(req: Request):
        return {"calls": controls(req).orders.calls}

    @app.post("/__demo/models/{model:path}", include_in_schema=False)
    async def model_fixture(req: Request, model: str):
        s = controls(req)
        data = await json_object(req)
        action = data.get("action")
        if not isinstance(action, str):
            raise Problem(400, "Укажите действие тестовой модели.")
        s.orders.set_fixture(model, action)
        return {"model": model, "action": action, "calls": s.orders.calls.get(model, 0)}

    assets = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=assets), name="static")
    app.include_router(web_router)
    return app


app = create_app()
