import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Config:
    db_path: Path = Path("data/xkassa.sqlite3")
    shop_id: str = "demo-shop"
    secret: str = field(default="demo-secret", repr=False)
    public_url: str = "http://localhost:8001"
    webhook_url: str = "http://neuroslop:8000/webhooks/payments"
    controls: bool = True
    delivery_timeout: float = 2.0
    poll_interval: float = 0.25
    retry_seconds: tuple[int, ...] = (1, 2, 5, 10, 30, 60)

    @classmethod
    def from_env(cls) -> "Config":
        secret_file = os.environ.get("XKASSA_SECRET_FILE")
        secret = (
            Path(secret_file).read_text(encoding="utf-8").strip()
            if secret_file
            else os.environ.get("XKASSA_SECRET", "demo-secret")
        )
        return cls(
            db_path=Path(os.environ.get("XKASSA_DB", "data/xkassa.sqlite3")),
            shop_id=os.environ.get("XKASSA_SHOP_ID", "demo-shop"),
            secret=secret,
            public_url=os.environ.get("XKASSA_PUBLIC_URL", "http://localhost:8001").rstrip("/"),
            webhook_url=os.environ.get(
                "XKASSA_WEBHOOK_URL", "http://neuroslop:8000/webhooks/payments"
            ),
            controls=os.environ.get("XKASSA_DEMO_CONTROLS", "1") == "1",
        )
