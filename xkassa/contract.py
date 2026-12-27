"""The subset of YooKassa v3 used by the demo."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Mapping
from urllib.parse import urlsplit


DAY_US = 24 * 60 * 60 * 1_000_000
STATUS_VALUES = {"pending", "waiting_for_capture", "succeeded", "canceled"}
# Stay within the signed fixed-point balance range on the merchant side.
MAX_AMOUNT_MINOR = 900_000_000_000

ERRORS = {
    400: ("invalid_request", "Invalid request"),
    401: ("invalid_credentials", "Invalid credentials"),
    403: ("forbidden", "Forbidden"),
    404: ("not_found", "Not found"),
    429: ("too_many_requests", "Too many requests"),
    500: ("internal_server_error", "Internal server error"),
}


class APIError(Exception):
    def __init__(
        self, status: int, description: str | None = None, parameter: str | None = None
    ) -> None:
        self.status = status
        self.description = description
        self.parameter = parameter
        super().__init__(description or f"HTTP {status}")


def json_string(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def format_amount(minor: int) -> str:
    rubles, kopecks = divmod(minor, 100)
    return f"{rubles}.{kopecks:02d}"


def timestamp(moment: datetime) -> int:
    diff = moment - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return diff.days * DAY_US + diff.seconds * 1_000_000 + diff.microseconds


def iso_time(microseconds: int) -> str:
    seconds, micros = divmod(microseconds, 1_000_000)
    value = datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=micros)
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso_time(text: str, parameter: str) -> int:
    try:
        date = datetime.fromisoformat(text)
        if date.tzinfo is None or "T" not in text:
            raise ValueError
        return timestamp(date)
    except (ValueError, OverflowError) as error:
        raise APIError(
            400, "Use an ISO 8601 timestamp with timezone", parameter
        ) from error


def web_url(value: object, parameter: str) -> str:
    """Allow a browser return to a web address supplied by the demo shop."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise APIError(400, "A web URL is required", parameter)
    if re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise APIError(400, "Invalid web URL", parameter)
    try:
        url = urlsplit(value)
        _ = url.port
        if url.scheme not in {"http", "https"} or not url.hostname or url.username:
            raise ValueError
        if url.password is not None:
            raise ValueError
    except ValueError as error:
        raise APIError(400, "Use an HTTP(S) URL", parameter) from error
    return value


@dataclass(frozen=True)
class PaymentRequest:
    amount_minor: int
    return_url: str
    description: str | None
    metadata: dict[str, str | None]
    request_hash: str
    payment_method: str | None


def _read_amount(body: Mapping[str, object]) -> int:
    amount = body.get("amount")
    if not isinstance(amount, dict):
        raise APIError(400, "Amount is required", "amount")
    if amount.get("currency") != "RUB":
        raise APIError(400, "Currency must be RUB", "amount.currency")
    value = amount.get("value")
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}\.[0-9]{2}", value):
        raise APIError(400, "Use a decimal string with two digits", "amount.value")
    minor = int(value.replace(".", ""))
    if not 0 < minor <= MAX_AMOUNT_MINOR:
        raise APIError(400, "Amount is outside the supported range", "amount.value")
    return minor


def parse_payment(body: object) -> PaymentRequest:
    if not isinstance(body, dict):
        raise APIError(400, "Payment must be a JSON object")
    # The demo models one-stage redirect payments and never accepts PAN data via API.
    accepted = {
        "amount", "capture", "confirmation", "description",
        "metadata", "payment_method_data", "save_payment_method",
    }
    if set(body).difference(accepted):
        raise APIError(400, "Request contains an unsupported field")
    amount_minor = _read_amount(body)
    if body.get("capture") is not True:
        raise APIError(400, "Local checkout requires capture=true", "capture")
    if body.get("save_payment_method", False) is not False:
        raise APIError(400, "Saving a payment method is unavailable", "save_payment_method")
    confirmation = body.get("confirmation")
    if not isinstance(confirmation, dict) or confirmation.get("type") != "redirect":
        raise APIError(400, "Redirect confirmation is required", "confirmation.type")
    return_url = web_url(confirmation.get("return_url"), "confirmation.return_url")
    requested_method = body.get("payment_method_data")
    if requested_method is not None and requested_method != {"type": "bank_card"}:
        raise APIError(400, "Choose the test card on checkout", "payment_method_data")
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or len(metadata) > 16 or any(
        not 0 < len(key) <= 32 or (
            value is not None and (not isinstance(value, str) or len(value) > 512)
        )
        for key, value in metadata.items()
    ):
        raise APIError(400, "Invalid payment metadata", "metadata")
    description = body.get("description")
    if description is not None and (not isinstance(description, str) or len(description) > 128):
        raise APIError(400, "Use a description of at most 128 characters", "description")
    return PaymentRequest(
        amount_minor=amount_minor,
        return_url=return_url,
        description=description,
        metadata=metadata,
        request_hash=sha256(json_string(body).encode()).hexdigest(),
        payment_method="bank_card" if requested_method else None,
    )


def validate_idempotence_key(value: str | None) -> str:
    if not value or not re.fullmatch(r"[A-Za-z0-9+_.-]{1,64}", value):
        raise APIError(400, "Use an idempotence key of up to 64 characters", "Idempotence-Key")
    return value


DATE_FILTERS = {
    f"{field}.{op}": (field, sql_op)
    for field in ("created_at", "captured_at")
    for op, sql_op in (("gte", ">="), ("gt", ">"), ("lte", "<="), ("lt", "<"))
}


@dataclass(frozen=True)
class ListRequest:
    limit: int
    date_filters: list[tuple[str, str, int]]
    status: str | None
    payment_method: str | None
    cursor: tuple[int, str] | None
    filter_tag: str


def make_cursor(at: int, payment_id: str, filter_tag: str) -> str:
    value = json_string([at, payment_id, filter_tag]).encode()
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _read_cursor(token: str, filter_tag: str) -> tuple[int, str]:
    try:
        if not token or len(token) > 512:
            raise ValueError
        decoded = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        time_us, payment_id, tag = json.loads(decoded)
        if (
            type(time_us) is not int or not -(2**63) <= time_us < 2**63
            or not isinstance(payment_id, str)
            or not re.fullmatch(r"[a-f0-9-]{36}", payment_id)
            or tag != filter_tag
        ):
            raise ValueError
        return time_us, payment_id
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as error:
        raise APIError(400, "Invalid cursor or changed filters", "cursor") from error


def parse_list(params: Mapping[str, str]) -> ListRequest:
    limit = params.get("limit", "10")
    if not re.fullmatch(r"[0-9]{1,3}", limit) or not 1 <= int(limit) <= 100:
        raise APIError(400, "Limit must be between 1 and 100", "limit")
    status = params.get("status")
    if status is not None and status not in STATUS_VALUES:
        raise APIError(400, "Invalid payment status", "status")
    method = params.get("payment_method")
    if method is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", method):
        raise APIError(400, "Invalid payment method", "payment_method")
    dates = [
        (column, comparison, parse_iso_time(params[name], name))
        for name, (column, comparison) in DATE_FILTERS.items()
        if name in params
    ]
    filter_tag = sha256(json_string([dates, status, method]).encode()).hexdigest()[:16]
    cursor = _read_cursor(params["cursor"], filter_tag) if "cursor" in params else None
    return ListRequest(int(limit), dates, status, method, cursor, filter_tag)
