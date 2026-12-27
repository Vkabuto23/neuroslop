from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext


SCALE = 1_000_000_000
MAX_BALANCE = 10**18
MAX_RUB = Decimal("1000000")
MAX_USD = Decimal("10000")


class Problem(Exception):
    def __init__(self, status: int, detail: str, code: str = "invalid_request", order_id: str | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code
        self.order_id = order_id


def decimal_value(value: object) -> Decimal:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        raise ValueError("Expected decimal")
    raw = str(value).strip().replace(",", ".")
    if not raw or len(raw) > 48:
        raise ValueError("Expected decimal")
    try:
        number = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("Expected decimal") from exc
    if not number.is_finite() or (number and abs(number.adjusted()) > 30):
        raise ValueError("Decimal out of bounds")
    return number


def to_units(value: Decimal, rounding: str = ROUND_HALF_UP) -> int:
    with localcontext() as ctx:
        ctx.prec = 60
        amount = int((value * SCALE).to_integral_value(rounding=rounding))
    if abs(amount) > MAX_BALANCE:
        raise ValueError("Amount out of bounds")
    return amount


def rub_amount(value: object, *, topup: bool = False) -> int:
    try:
        amount = decimal_value(value)
        if not (0 < amount <= MAX_RUB if topup else 0 <= amount <= MAX_RUB):
            raise ValueError("Amount out of bounds")
        places = 2 if topup else 9
        if amount != amount.quantize(Decimal(1).scaleb(-places)):
            raise ValueError("Too many decimal places")
        return to_units(amount)
    except (ValueError, InvalidOperation) as exc:
        msg = "Введите сумму от 0,01 до 1 000 000 ₽ с точностью до копейки." if topup else "Укажите допустимый лимит в рублях."
        raise Problem(400, msg) from exc


def usd_amount(value: object, *, allow_zero: bool = False, ceiling: bool = False) -> int:
    amount = decimal_value(value)
    if not (0 <= amount <= MAX_USD if allow_zero else 0 < amount <= MAX_USD):
        raise ValueError("USD amount out of bounds")
    return to_units(amount, ROUND_CEILING if ceiling else ROUND_HALF_UP)


def as_decimal(value: int) -> Decimal:
    return Decimal(value).scaleb(-9)


def format_units(amount: int) -> str:
    whole, fraction = format(as_decimal(amount), "f").split(".")
    return whole + "." + fraction.rstrip("0").ljust(2, "0")


def price_string(value: Decimal) -> str:
    formatted = format(value, "f")
    return formatted.rstrip("0").rstrip(".") if "." in formatted else formatted


def calculate(prompt: int, completion: int, prompt_rub: str, completion_rub: str) -> tuple[Decimal, Decimal, int]:
    with localcontext() as ctx:
        ctx.prec = 60
        a = Decimal(prompt_rub) * prompt
        b = Decimal(completion_rub) * completion
        return a, b, to_units(a + b)
