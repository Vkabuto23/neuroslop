from __future__ import annotations

import argparse
import asyncio
import json

import httpx

from .catalog import Catalog
from .config import Clock, Settings, iso_time
from .db import Database
from .money import format_units
from .orders import Orders


async def check(order: str, generation: str) -> bool:
    settings, clock = Settings.from_env(), Clock()
    db = Database(settings.db_path)
    db.initialize()
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as http:
        orders = Orders(db, clock, settings, Catalog(db, clock, settings, http), http)
        return await orders.resolve_manual(order, generation)


def main() -> int:
    parser = argparse.ArgumentParser(description="Сверить USD-расход по ID генерации из OpenRouter Logs.")
    parser.add_argument("--order", required=True, help="Сохранённый ID заказа")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--inspect", action="store_true", help="Показать метку попытки для поиска в Logs")
    action.add_argument("--generation", help="ID найденной генерации")
    args = parser.parse_args()
    if args.inspect:
        db = Database(Settings.from_env().db_path)
        db.initialize()
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=? AND mode='live'", (args.order,)).fetchone()
        if not row:
            print("Платный заказ с таким ID не найден.")
            return 1
        print(json.dumps({
            "order_id": row["id"], "model": row["model"], "created_utc": iso_time(row["created_at"]),
            "session_id": row["session_id"], "generation_id": row["generation_id"],
            "usd_status": row["usd_status"], "usd_reserved": format_units(row["active_usd"]),
            "usd_cost": format_units(row["amount_usd"]) if row["amount_usd"] is not None else None,
        }, ensure_ascii=False))
        return 0
    if asyncio.run(check(args.order, args.generation)):
        print("USD-расход подтверждён.")
        return 0
    print("Однозначная связь или конечная стоимость пока не подтверждены.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
