from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def enabled(key: str, default: bool = False) -> bool:
    return os.getenv(key, "1" if default else "0").lower() in {"1", "true", "yes"}


def secret(file: str, fallback: str = "") -> str:
    if not file:
        return fallback
    path = Path(file)
    if path.is_file():
        return path.read_text(encoding="utf-8-sig").strip()
    return fallback


@dataclass(slots=True)
class Settings:
    db_path: str = ".data/neuroslop.sqlite3"
    public_url: str = "http://localhost:8000"
    payments_mode: str = "local"
    payments_url: str = "http://localhost:8001/v3"
    xkassa_public_url: str = "http://localhost:8001"
    payments_shop: str = "demo-shop"
    payments_secret: str = "demo-secret"
    kassa_timeout: float = 3
    reconcile_interval: float = 60
    reconcile_page_size: int = 100
    order_ttl: float = 300
    demo_delay: float = 1.2
    controls: bool = True
    fx_mode: str = "fixture"
    cbr_url: str = "https://www.cbr.ru/scripts/XML_daily.asp"
    live_enabled: bool = False
    live_api_enabled: bool = False
    live_budget: str = "0"
    openrouter_key: str = ""
    openrouter_url: str = "https://openrouter.ai/api/v1"
    openrouter_timeout: float = 45
    session_ttl: int = 60 * 60 * 24

    @classmethod
    def from_env(cls) -> Settings:
        mode = os.getenv("NEUROSLOP_PAYMENTS_MODE", "local")
        if mode not in {"local", "test"}:
            raise ValueError("NEUROSLOP_PAYMENTS_MODE must be local or test")
        live = enabled("NEUROSLOP_LIVE_ENABLED")
        fx_mode = os.getenv("NEUROSLOP_CBR_MODE", "auto")
        if fx_mode == "auto":
            fx_mode = "cbr" if live else "fixture"
        if fx_mode not in {"fixture", "cbr"}:
            raise ValueError("NEUROSLOP_CBR_MODE must be auto, fixture or cbr")
        credentials = "demo-secret" if mode == "local" else secret(
            os.getenv("NEUROSLOP_YOOKASSA_SECRET_FILE", ".secrets/yookassa.key")
        )
        payments_url = os.getenv("NEUROSLOP_PAYMENTS_API_URL") or (
            os.getenv("NEUROSLOP_XKASSA_API_URL", "http://localhost:8001/v3")
            if mode == "local" else "https://api.yookassa.ru/v3"
        )
        return cls(
            db_path=os.getenv("NEUROSLOP_DB", ".data/neuroslop.sqlite3"),
            public_url=os.getenv("NEUROSLOP_PUBLIC_URL", "http://localhost:8000").rstrip("/"),
            payments_mode=mode,
            payments_url=payments_url.rstrip("/"),
            xkassa_public_url=os.getenv("XKASSA_PUBLIC_URL", "http://localhost:8001").rstrip("/"),
            payments_shop=os.getenv("NEUROSLOP_PAYMENTS_SHOP_ID", "demo-shop"),
            payments_secret=credentials,
            kassa_timeout=float(os.getenv("NEUROSLOP_KASSA_TIMEOUT", "3")),
            reconcile_interval=float(os.getenv("NEUROSLOP_RECONCILE_INTERVAL", "60")),
            reconcile_page_size=max(1, min(100, int(os.getenv("NEUROSLOP_RECONCILE_PAGE_SIZE", "100")))),
            order_ttl=float(os.getenv("NEUROSLOP_ORDER_TTL", "300")),
            demo_delay=float(os.getenv("NEUROSLOP_DEMO_DELAY_SECONDS", "1.2")),
            controls=enabled("NEUROSLOP_TEST_CONTROLS", True),
            fx_mode=fx_mode,
            live_enabled=live,
            live_api_enabled=enabled("NEUROSLOP_LIVE_API_ENABLED"),
            live_budget=os.getenv("NEUROSLOP_LIVE_BUDGET_USD", "0"),
            openrouter_key=secret(os.getenv("NEUROSLOP_OPENROUTER_KEY_FILE", ".secrets/openrouter.key")),
        )

    @property
    def scope(self) -> str:
        return f"{self.payments_mode}:{self.payments_shop}"

    @property
    def operator_name(self) -> str:
        return "X касса" if self.payments_mode == "local" else "ЮKassa"

    @property
    def secure_cookie(self) -> bool:
        return urlsplit(self.public_url).scheme == "https"


class Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def now(self) -> float:
        return time.time() + self.offset


def iso_time(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
