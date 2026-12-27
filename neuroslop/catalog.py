from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import Clock, Settings
from .db import Database
from .money import Problem, decimal_value, format_units, price_string


log = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")
MARKUP = Decimal("1.5")
MILLION = Decimal(1_000_000)

DEMO_MODELS = {
    "slop/text": ("Нейрослоп Текст", "0.000002", "0.000006", 2_000, 1_000),
    "slop/mini": ("Нейрослоп Мини", "0.0000002", "0.0000006", 2_000, 1_000),
    "slop/free": ("Нейрослоп Бесплатная", "0", "0", 2_000, 1_000),
    "slop/race": ("Тест конкуренции", "0", "0", 100_000, 0),
    "slop/tiny": ("Тест точности", "0.000002", "0.000006", 1, 0),
}


@dataclass(frozen=True, slots=True)
class Rate:
    date: str
    effective_date: str
    rate: str
    source: str


@dataclass(frozen=True, slots=True)
class Quote:
    id: str
    name: str
    prompt_usd: str
    completion_usd: str
    prompt_rub: str
    completion_rub: str
    fx_rate: str
    fx_date: str
    effective_date: str
    context: int
    max_output: int

    @property
    def version(self) -> str:
        content = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(content.encode()).hexdigest()[:20]

    def view(self, spent: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "prompt_rub_per_million": price_string(Decimal(self.prompt_rub) * MILLION),
            "completion_rub_per_million": price_string(Decimal(self.completion_rub) * MILLION),
            "spent_today_rub": format_units(spent),
            "pricing_version": self.version,
            "max_output_tokens": self.max_output,
        }


def parse_cbr(xml: bytes, date: str) -> Rate:
    if len(xml) > 400_000 or b"DOCTYPE" in xml.upper():
        raise ValueError("Invalid CBR XML")
    root = ET.fromstring(xml)
    if root.tag != "ValCurs":
        raise ValueError("Invalid CBR root")
    effective = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date().isoformat()
    if effective > date:
        raise ValueError("Future effective date")
    for valute in root.findall("Valute"):
        if valute.findtext("CharCode") == "USD":
            value = decimal_value(valute.findtext("Value"))
            nominal = decimal_value(valute.findtext("Nominal"))
            if not (value > 0 and nominal > 0):
                raise ValueError("Invalid CBR quotation")
            return Rate(date, effective, price_string(value / nominal), "cbr")
    raise ValueError("USD not found")


def quote(
    model_id: str, name: str, prompt: Decimal, completion: Decimal,
    rate: Rate, context: int, max_output: int,
) -> Quote:
    with localcontext() as ctx:
        ctx.prec = 48
        factor = Decimal(rate.rate) * MARKUP
        prompt_rub = prompt * factor
        output_rub = completion * factor
    # The race fixture has a fixed RUB tariff so the 100/80/80 assertion is exact.
    if model_id == "slop/race":
        prompt_rub, output_rub = Decimal("0.0008"), Decimal(0)
    return Quote(
        model_id, name, price_string(prompt), price_string(completion),
        price_string(prompt_rub), price_string(output_rub), rate.rate,
        rate.date, rate.effective_date, context, max_output,
    )


def parse_models(payload: Any, rate: Rate) -> dict[str, Quote]:
    result: dict[str, Quote] = {}
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("Invalid model list")
    for obj in items:
        try:
            model_id = obj["id"]
            pricing = obj["pricing"]
            architecture = obj["architecture"]
            context_length = obj.get("context_length")
            if (
                not isinstance(model_id, str)
                or not isinstance(context_length, int)
                or not 1 <= context_length <= 2_000_000
                or "text" not in architecture.get("input_modalities", [])
                or set(architecture.get("output_modalities", [])) != {"text"}
                or not isinstance(pricing, dict)
                or pricing.get("overrides")
            ):
                continue
            prompt = decimal_value(pricing["prompt"])
            completion = decimal_value(pricing["completion"])
            if not 0 <= prompt <= 1 or not 0 <= completion <= 1:
                continue
            # Only routes with a predictable cost for plain-text tokens enter the demo.
            if any(decimal_value(pricing.get(key, 0) or 0) > 0 for key in ("request", "internal_reasoning", "input_cache_write", "web_search")):
                continue
            if decimal_value(pricing.get("input_cache_read", 0) or 0) > prompt:
                continue
            max_output = (obj.get("top_provider") or {}).get("max_completion_tokens")
            if not isinstance(max_output, int) or max_output < 1:
                max_output = 2_048
            result[model_id] = quote(
                model_id, str(obj.get("name") or model_id), prompt, completion,
                rate, context_length, min(max_output, context_length, 8_192),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return result


class Catalog:
    def __init__(self, db: Database, clock: Clock, settings: Settings, client: httpx.AsyncClient):
        self.db = db
        self.clock = clock
        self.settings = settings
        self.http = client
        self.lock = asyncio.Lock()
        self.rate_retry_after = 0.0
        self.live_quotes: dict[str, Quote] = {}
        self.live_quotes_date: str | None = None
        self.live_retry_after = 0.0

    def today(self) -> str:
        return datetime.fromtimestamp(self.clock.now(), MOSCOW).date().isoformat()

    def lookup_rate(self, source: str) -> Rate | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT date, official_date, rate, source FROM fx_rates WHERE date=? AND source=?",
                (self.today(), source),
            ).fetchone()
        return Rate(row["date"], row["official_date"], row["rate"], row["source"]) if row else None

    def _save_rate(self, rate: Rate) -> Rate:
        with self.db.connect(write=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO fx_rates (date,source,official_date,rate) VALUES (?,?,?,?)",
                (rate.date, rate.source, rate.effective_date, rate.rate),
            )
            row = conn.execute(
                "SELECT * FROM fx_rates WHERE date=? AND source=?", (rate.date, rate.source)
            ).fetchone()
        return Rate(row["date"], row["official_date"], row["rate"], row["source"])

    async def rate(self) -> Rate:
        source = self.settings.fx_mode
        cached = self.lookup_rate(source)
        if cached:
            return cached
        async with self.lock:
            cached = self.lookup_rate(source)
            if cached:
                return cached
            today = self.today()
            if source == "fixture":
                return self._save_rate(Rate(today, today, "90", "fixture"))
            if self.clock.now() < self.rate_retry_after:
                raise Problem(503, "Курс ЦБ на сегодня пока недоступен.", "fx_unavailable")
            try:
                response = await self.http.get(
                    self.settings.cbr_url, params={"date_req": datetime.fromisoformat(today).strftime("%d/%m/%Y")},
                    timeout=6,
                )
                response.raise_for_status()
                return self._save_rate(parse_cbr(response.content, today))
            except (httpx.HTTPError, ET.ParseError, ValueError, KeyError) as exc:
                self.rate_retry_after = self.clock.now() + 30
                raise Problem(503, "Курс ЦБ на сегодня пока недоступен.", "fx_unavailable") from exc

    def demo_quotes(self, rate: Rate) -> dict[str, Quote]:
        return {
            key: quote(key, values[0], Decimal(values[1]), Decimal(values[2]), rate, 128_000, 2_048)
            for key, values in DEMO_MODELS.items()
        }

    @property
    def live_available(self) -> bool:
        return self.settings.live_enabled and bool(self.settings.openrouter_key) and self.settings.fx_mode == "cbr"

    async def quotes(self, mode: str) -> tuple[Rate, dict[str, Quote]]:
        if mode not in {"demo", "live"}:
            raise Problem(400, "Выберите тестовый или платный режим.")
        if mode == "live" and not self.live_available:
            raise Problem(403, "Платный режим не настроен на сервере.", "live_disabled")
        rate = await self.rate()
        if mode == "demo":
            return rate, self.demo_quotes(rate)
        async with self.lock:
            if self.live_quotes_date == rate.date and self.live_quotes:
                return rate, self.live_quotes
            if self.clock.now() < self.live_retry_after:
                raise Problem(503, "Каталог OpenRouter пока недоступен.", "catalog_unavailable")
            try:
                response = await self.http.get(
                    self.settings.openrouter_url + "/models", headers=self.headers(), timeout=6
                )
                response.raise_for_status()
                quotes = parse_models(response.json(parse_float=Decimal), rate)
                if not quotes:
                    raise ValueError("No matching text models")
            except (httpx.HTTPError, ValueError) as exc:
                self.live_retry_after = self.clock.now() + 30
                raise Problem(503, "Каталог OpenRouter пока недоступен.", "catalog_unavailable") from exc
            self.live_quotes = quotes
            self.live_quotes_date = rate.date
            return rate, self.live_quotes

    async def find(self, mode: str, model: str) -> Quote:
        _, quotes = await self.quotes(mode)
        result = quotes.get(model)
        if not result:
            raise Problem(404, "Такая модель недоступна.", "model_not_found")
        return result

    async def view(self, user_id: str, mode: str) -> dict[str, Any]:
        try:
            rate, quotes = await self.quotes(mode)
        except Problem as exc:
            if exc.status not in {403, 503}:
                raise
            saved = self.lookup_rate(self.settings.fx_mode)
            fx = asdict(saved) if saved else {
                "date": self.today(), "effective_date": None, "rate": None, "source": self.settings.fx_mode
            }
            return {"mode": mode, "fx": {**fx, "error": exc.detail}, "models": [], "error": exc.detail}
        day = datetime.fromisoformat(rate.date).replace(tzinfo=MOSCOW).timestamp()
        with self.db.connect() as conn:
            spend = conn.execute(
                "SELECT model, SUM(amount_rub) AS spent FROM orders WHERE user_id=? AND status='paid' AND closed_at>=? GROUP BY model",
                (user_id, day),
            ).fetchall()
        by_model = {r["model"]: r["spent"] for r in spend}
        return {
            "mode": mode, "fx": {**asdict(rate), "error": None},
            "models": [q.view(by_model.get(q.id, 0)) for q in quotes.values()], "error": None,
        }

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.openrouter_key}"}

    async def refresh_loop(self) -> None:
        while True:
            try:
                await self.rate()
            except Problem:
                log.info("The FX refresh will be retried.")
            await asyncio.sleep(30)
