import asyncio
import base64
import binascii
import json
import logging
import math
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from hmac import compare_digest
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import pages
from .config import Config
from .contract import (
    ERRORS, APIError, json_string, parse_list, parse_payment, validate_idempotence_key,
)
from .store import Delivery, Store


LOG = logging.getLogger("xkassa")
CARDS = {
    "0000000000000001": ("0001", None),
    "0000000000000002": ("0002", "insufficient_funds"),
}
STATIC = Path(__file__).with_name("static")


def _basic_auth(request: Request, config: Config) -> None:
    try:
        scheme, encoded = request.headers.get("authorization", "").split()
        if scheme.lower() != "basic":
            raise ValueError
        decoded = base64.b64decode(encoded, validate=True)
        shop, secret = decoded.split(b":", 1)
    except (ValueError, binascii.Error):
        raise APIError(401) from None
    valid_id = compare_digest(shop, config.shop_id.encode())
    valid_secret = compare_digest(secret, config.secret.encode())
    if not valid_id or not valid_secret:
        raise APIError(401)


def _require_controls(config: Config) -> None:
    if not config.controls:
        raise APIError(404)


def _allow_browser_form(request: Request, config: Config) -> None:
    """Keep local forms from becoming a cross-origin mutation target."""
    origin = request.headers.get("origin")
    public = urlsplit(config.public_url)
    expected = {f"{public.scheme}://{public.netloc}", f"{request.url.scheme}://{request.url.netloc}"}
    if request.headers.get("sec-fetch-site") == "cross-site" and origin not in expected:
        raise APIError(403)
    if origin is not None and origin not in expected:
        raise APIError(403)


async def _body(request: Request, max_bytes: int = 64_000) -> bytes:
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > max_bytes:
            raise APIError(400, "Request body is too large")
        buffer.extend(chunk)
    return bytes(buffer)


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


def _reject_json_constant(_: str) -> None:
    raise ValueError


def _decode_json(body: bytes) -> dict:
    try:
        result = json.loads(body, parse_constant=_reject_json_constant)
        json_string(result).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        raise APIError(400, "Malformed JSON") from None
    if not isinstance(result, dict):
        raise APIError(400, "JSON object is required")
    return result


async def _json_body(request: Request) -> dict:
    if _content_type(request) != "application/json":
        raise APIError(415)
    return _decode_json(await _body(request))


async def _browser_fields(request: Request) -> dict:
    if _content_type(request) == "application/json":
        return _decode_json(await _body(request, 8_000))
    if _content_type(request) != "application/x-www-form-urlencoded":
        raise APIError(415)
    try:
        form = parse_qs((await _body(request, 8_000)).decode(), keep_blank_values=True, max_num_fields=16)
    except (ValueError, UnicodeError):
        raise APIError(400, "Malformed form") from None
    return {key: values[-1] for key, values in form.items()}


async def _send_webhook(client: httpx.AsyncClient, store: Store, job: Delivery) -> None:
    status_code, error = None, None
    try:
        # Only the configured destination is used. Reading the body of an ACK is unnecessary.
        async with client.stream(
            "POST", store.config.webhook_url, content=job.payload.encode("utf-8"),
            headers={"Content-Type": "application/json"}, follow_redirects=False,
        ) as response:
            status_code = response.status_code
            if status_code != 200:
                error = "http_error"
    except httpx.TimeoutException:
        error = "timeout"
    except httpx.RequestError:
        error = "network_error"
    store.finish(job, status_code, error)


async def dispatch_once(client: httpx.AsyncClient, store: Store) -> int:
    jobs = store.claim()
    await asyncio.gather(*(_send_webhook(client, store, job) for job in jobs))
    return len(jobs)


async def _deliver(client: httpx.AsyncClient, store: Store) -> None:
    while True:
        try:
            await dispatch_once(client, store)
        except sqlite3.OperationalError:
            LOG.warning("Payment webhook queue temporarily unavailable")
        await asyncio.sleep(store.config.poll_interval)


def create_app(
    config: Config | None = None,
    *,
    clock: Callable[[], float] = time.time,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
    run_dispatcher: bool = True,
) -> FastAPI:
    settings = config or Config.from_env()
    store = Store(settings, clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.initialize()
        async with httpx.AsyncClient(
            timeout=settings.delivery_timeout, trust_env=False, transport=webhook_transport,
        ) as client:
            worker = asyncio.create_task(_deliver(client, store)) if run_dispatcher else None
            try:
                yield
            finally:
                if worker:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker

    app = FastAPI(title="X касса · Нейрослоп", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store = store
    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

    @app.middleware("http")
    async def safe_browser_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Preserve the Origin of a same-origin form submission in Chromium.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(APIError)
    async def api_error(request: Request, error: APIError) -> Response:
        if request.url.path.startswith("/checkout/") and error.status == 404:
            return HTMLResponse(pages.not_found(), status_code=404)
        if error.status not in ERRORS:
            return Response(status_code=error.status)
        code, default = ERRORS[error.status]
        payload = {
            "type": "error", "id": str(uuid4()), "code": code,
            "description": error.description or default,
        }
        if error.parameter is not None:
            payload["parameter"] = error.parameter
        headers = {"WWW-Authenticate": 'Basic realm="X kassa"'} if error.status == 401 else None
        return JSONResponse(payload, status_code=error.status, headers=headers)

    @app.exception_handler(sqlite3.Error)
    async def database_error(_: Request, __: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            {"type": "error", "id": str(uuid4()), "code": "internal_server_error",
             "description": "Payment storage temporarily unavailable"},
            status_code=500,
        )

    @app.get("/healthz")
    def health():
        store.healthcheck()
        return {"status": "ok"}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/", response_class=HTMLResponse)
    def home():
        return HTMLResponse(pages.home(settings.controls))

    @app.post("/v3/payments")
    async def create_payment(request: Request):
        _basic_auth(request, settings)
        if _content_type(request) != "application/json":
            raise APIError(415)
        key = validate_idempotence_key(request.headers.get("idempotence-key"))
        parsed = parse_payment(await _json_body(request))
        demo = store.settings() if settings.controls else {}
        error = demo.get("create_error")
        if error in {403, 429}:
            raise APIError(error)
        result = store.create_payment(key, parsed)
        delay = demo.get("create_delay_seconds", 0)
        if delay:
            # The payment can already be read while the sender is waiting for its POST response.
            await asyncio.sleep(delay)
        if error == 500:
            raise APIError(500)
        return result

    @app.get("/v3/payments")
    def list_payments(request: Request):
        _basic_auth(request, settings)
        if settings.controls and (failure := store.settings()["list_error"]):
            raise APIError(failure)
        return store.list_payments(parse_list(request.query_params))

    @app.get("/v3/payments/{payment_id}")
    def get_payment(request: Request, payment_id: str):
        _basic_auth(request, settings)
        if settings.controls and (failure := store.settings()["get_error"]):
            raise APIError(failure)
        return store.get_payment(payment_id)

    @app.get("/checkout/{payment_id}", response_class=HTMLResponse)
    def checkout(payment_id: str):
        return HTMLResponse(pages.checkout(store.checkout(payment_id)))

    @app.post("/checkout/{payment_id}", response_class=HTMLResponse)
    async def checkout_action(request: Request, payment_id: str):
        _allow_browser_form(request, settings)
        row = store.checkout(payment_id)
        if row["status"] != "pending":
            return RedirectResponse(f"/checkout/{row['id']}", status_code=303)
        fields = await _browser_fields(request)
        action = fields.get("action", "pay")
        if action == "cancel":
            store.settle(payment_id, None, "canceled_by_merchant")
        elif action == "pay":
            number, expiry, cvc = (fields.get(k) for k in ("card_number", "expiry", "cvc"))
            card = CARDS.get(number.replace(" ", "").replace("-", "")) if isinstance(number, str) else None
            valid_expiry = isinstance(expiry, str) and expiry.replace(" ", "") in {"12/39", "1239", "12/2039"}
            if card is None or not valid_expiry or cvc != "000":
                return HTMLResponse(
                    pages.checkout(row, "Выберите тестовую карту и проверьте срок действия и CVC."),
                    status_code=400,
                )
            store.settle(payment_id, *card)
        else:
            return HTMLResponse(pages.checkout(row, "Выберите оплату или отмену."), status_code=400)
        return RedirectResponse(f"/checkout/{row['id']}", status_code=303)

    @app.get("/demo", response_class=HTMLResponse)
    def demo_panel():
        _require_controls(settings)
        rows = store.recent()
        return HTMLResponse(pages.controls(
            rows, {row["id"]: store.hook_info(row["id"]) for row in rows}, store.settings(),
        ))

    @app.post("/demo/mode")
    async def mode_form(request: Request):
        _require_controls(settings)
        _allow_browser_form(request, settings)
        mode = (await _browser_fields(request)).get("mode")
        if mode not in ("normal", "hold", "drop"):
            raise APIError(400, "Unknown delivery mode", "mode")
        store.set_mode(mode)
        return RedirectResponse("/demo", status_code=303)

    @app.post("/demo/hooks/{payment_id}/{action}")
    async def hook_form(request: Request, payment_id: str, action: str):
        _require_controls(settings)
        _allow_browser_form(request, settings)
        if action not in ("hold", "drop", "release", "repeat"):
            raise APIError(404)
        store.change_delivery(payment_id, action, 2 if action == "repeat" else 1)
        return RedirectResponse("/demo", status_code=303)

    @app.post("/__demo/hooks/mode")
    async def hook_mode(request: Request):
        _require_controls(settings)
        _allow_browser_form(request, settings)
        mode = (await _json_body(request)).get("mode")
        if mode not in ("normal", "hold", "drop"):
            raise APIError(400, "Unknown delivery mode", "mode")
        store.set_mode(mode)
        return {"mode": mode}

    @app.get("/__demo/hooks/{payment_id}")
    def get_hook(payment_id: str):
        _require_controls(settings)
        return store.hook_info(payment_id)

    @app.post("/__demo/hooks/{payment_id}/{action}")
    async def modify_hook(request: Request, payment_id: str, action: str):
        _require_controls(settings)
        _allow_browser_form(request, settings)
        if action not in ("hold", "drop", "release", "repeat"):
            raise APIError(404)
        count = 1
        if action == "repeat":
            raw = await _body(request, 8_000)
            body = _decode_json(raw) if raw else {}
            value = body.get("count", request.query_params.get("count", 1))
            if value not in tuple(range(1, 21)) and value not in tuple(map(str, range(1, 21))):
                raise APIError(400, "Replay count must be between 1 and 20", "count")
            if type(value) not in (int, str):
                raise APIError(400, "Replay count must be an integer", "count")
            count = int(value)
        return store.change_delivery(payment_id, action, count)

    @app.get("/__demo/faults")
    def read_faults():
        _require_controls(settings)
        return store.settings()

    @app.post("/__demo/faults")
    async def faults(request: Request):
        _require_controls(settings)
        _allow_browser_form(request, settings)
        body = await _json_body(request)
        if "create_delay_seconds" in body:
            delay = body["create_delay_seconds"]
            if type(delay) not in (int, float) or not 0 <= delay <= 120 or not math.isfinite(delay):
                raise APIError(400, "Delay must be between 0 and 120 seconds", "create_delay_seconds")
        for field in ("create_error", "list_error", "get_error"):
            if field in body and body[field] not in (403, 429, 500, None):
                raise APIError(400, "Use HTTP 403, 429, 500 or null", field)
        if set(body).difference({"create_delay_seconds", "create_error", "list_error", "get_error"}):
            raise APIError(400, "Unknown fault setting")
        return store.set_failures(body)

    return app


app = create_app()
