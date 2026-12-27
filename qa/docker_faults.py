"""Exercise the local bank emulator over HTTP and apply real Docker faults.

Every run creates its own Compose project with fresh volumes and loopback ports.
The report stores scenario IDs, payment/order IDs, balances, and timings only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import decimal
import http.client
import http.cookiejar
import json
import math
import os
import pathlib
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from base64 import b64encode
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import TypeVar

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEMO_CARD = {"card_number": "0000000000000001", "expiry": "12/39", "cvc": "000", "action": "pay"}
DEMO_AUTH = "Basic " + b64encode(b"demo-shop:demo-secret").decode("ascii")
T = TypeVar("T")
Money = decimal.Decimal


class QaFailure(RuntimeError):
    """Report a failure without placing raw responses or environment in logs."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QaFailure(message)


def eventually(description: str, action: Callable[[], T], ready: Callable[[T], bool], *,
               timeout: float = 25.0, interval: float = 0.18) -> T:
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = action()
            if ready(result):
                return result
        except (QaFailure, OSError):
            # The probe may temporarily fail while the target is down.
            pass
        left = deadline - time.monotonic()
        if left <= 0:
            raise QaFailure(f"Не дождались состояния: {description}")
        time.sleep(min(interval, left))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclasses.dataclass
class Reply:
    status: int
    payload: dict


class Client:
    """Loopback HTTP client. Unauthenticated local QA controls are separate."""

    def __init__(self, base: str):
        require(base.startswith("http://localhost:"), "Для QA нужен адрес localhost")
        self.base = base
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.cookies),
            NoRedirect(),
        )

    def request(self, method: str, path: str, *, data: dict | None = None,
                form: dict | None = None, expected: tuple[int, ...] | None = None,
                auth: bool = False, timeout: float = 8.0) -> Reply:
        require(path.startswith("/") and not path.startswith("//"), "Ожидается относительный HTTP-путь")
        headers = {"Accept": "application/json", "Origin": self.base}
        body = None
        if auth:
            headers["Authorization"] = DEMO_AUTH
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if form is not None:
            body = urllib.parse.urlencode(form).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(self.base + path, method=method, data=body, headers=headers)
        try:
            try:
                response = self.opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                status = response.code
                payload = response.read() if response.headers.get_content_type() == "application/json" else b""
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            raise QaFailure(f"Нет ответа {method} {urllib.parse.urlsplit(path).path}") from None
        route = urllib.parse.urlsplit(path).path
        if expected is not None:
            require(status in expected, f"{method} {route}: HTTP {status}, ожидалось {expected}")
        decoded = json.loads(payload) if payload else {}
        require(isinstance(decoded, dict), f"{method} {route}: ожидался JSON-объект")
        return Reply(status, decoded)

    def json(self, method: str, path: str, data: dict | None = None, *,
             expected: tuple[int, ...] = (200, 201, 202, 204), auth: bool = False) -> dict:
        return self.request(method, path, data=data, expected=expected, auth=auth).payload


def free_ports() -> tuple[int, int]:
    # Bind both together so they are distinct. Docker binds them immediately
    # after this function returns; a launch failure is reported without retries
    # on unrelated containers.
    with socket.socket() as first, socket.socket() as second:
        for holder in (first, second):
            holder.bind(("127.0.0.1", 0))
        return first.getsockname()[1], second.getsockname()[1]


def fixture_env(store_port: int, xkassa_port: int, secrets: pathlib.Path) -> dict[str, str]:
    blocked_prefixes = (
        "NEUROSLOP_", "XKASSA_", "YOOKASSA_", "OPENROUTER_", "COMPOSE_",
        "QA_", "PW_", "PLAYWRIGHT_", "DEBUG",
    )
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(blocked_prefixes)}
    env.pop("FORCE_COLOR", None)
    env.update({
        "COMPOSE_ANSI": "never",
        "NEUROSLOP_PORT": str(store_port),
        "XKASSA_PORT": str(xkassa_port),
        "NEUROSLOP_PUBLIC_URL": f"http://localhost:{store_port}",
        "NEUROSLOP_SECRETS_DIR": secrets.as_posix(),
        "NEUROSLOP_CBR_MODE": "fixture",
        "NEUROSLOP_PAYMENTS_MODE": "local",
        "NEUROSLOP_LIVE_ENABLED": "0",
        "NEUROSLOP_LIVE_API_ENABLED": "0",
        "NEUROSLOP_LIVE_BUDGET_USD": "0",
        "NEUROSLOP_TEST_CONTROLS": "1",
        "NEUROSLOP_RECONCILE_INTERVAL": "1",
        "NEUROSLOP_RECONCILE_PAGE_SIZE": "5",
        "NEUROSLOP_KASSA_TIMEOUT": "3",
        "NEUROSLOP_ORDER_TTL": "300",
        "NEUROSLOP_DEMO_DELAY_SECONDS": "1.2",
    })
    return env


class Stand:
    def __init__(self, compose_file: pathlib.Path, temporary: pathlib.Path):
        require(compose_file.is_file(), "Файл Docker Compose не найден")
        self.project = "nsqa-" + uuid.uuid4().hex[:12]
        self.compose_file = compose_file
        secrets = temporary / "empty-secrets"
        secrets.mkdir()
        self.secrets = secrets
        self.env_file = temporary / ".env.qa"
        self.env_file.write_text("", encoding="utf-8")
        store_port, xkassa_port = free_ports()
        self.store_url = f"http://localhost:{store_port}"
        self.xkassa_url = f"http://localhost:{xkassa_port}"
        self.env = fixture_env(store_port, xkassa_port, secrets)
        self.xkassa = Client(self.xkassa_url)
        self.store = Client(self.store_url)
        self.started = False

    def execute(self, args: list[str], *, step: str, timeout: float = 30,
                passthrough: bool = False) -> str:
        # Never pass shell-expanded commands or include uncontrolled Docker
        # stderr in the handoff artifact.
        try:
            result = subprocess.run(
                args, cwd=ROOT, env=self.env, stdout=None if passthrough else subprocess.PIPE,
                stderr=None if passthrough else subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise QaFailure(f"Команда не завершилась: {step}") from None
        require(result.returncode == 0, f"{step}: код выхода {result.returncode}")
        return result.stdout or ""

    def docker(self, *args: str, timeout: float = 30) -> str:
        return self.execute(["docker", *args], step="docker " + args[0], timeout=timeout)

    def compose(self, *args: str, timeout: float = 30) -> str:
        require(bool(re.fullmatch(r"nsqa-[a-f0-9]{12}", self.project)),
                "Неверное имя временного Compose-проекта")
        return self.execute([
            "docker", "compose", "--project-name", self.project,
            "--file", str(self.compose_file), "--env-file", str(self.env_file), *args,
        ], step="docker compose " + args[0], timeout=timeout)

    def start(self) -> None:
        self.docker("info", "--format", "{{.OSType}}", timeout=10)
        config = json.loads(self.compose("config", "--format", "json"))
        require(set(config["services"]) == {"neuroslop", "xkassa"},
                "Тестовый Compose должен содержать только neuroslop и xkassa")
        for section in ("volumes", "networks"):
            for resource in config.get(section, {}).values():
                require(not resource.get("external") and
                        resource.get("name", "").startswith(self.project + "_"),
                        "Compose содержит том или сеть за пределами тестового проекта")
        for role, service in config["services"].items():
            for mount in service.get("volumes", ()):
                if mount.get("type") == "bind":
                    require(role == "neuroslop" and mount.get("target") == "/run/neuroslop"
                            and mount.get("read_only") and
                            pathlib.Path(mount["source"]).resolve() == self.secrets.resolve(),
                            "Тестовый Compose пытается примонтировать посторонние файлы")
        self.started = True   # A failed up may still have created resources.
        self.compose("up", "--detach", "--build", "--wait", "--wait-timeout", "65", timeout=420)
        self.healthy()

    def healthy(self) -> None:
        for role, client in (("neuroslop", self.store), ("xkassa", self.xkassa)):
            eventually(f"/healthz {role}", lambda: client.request("GET", "/healthz", timeout=1).status,
                       lambda status: status == 200)

    def cleanup(self) -> None:
        if self.started:
            # The project name is generated here and never read from the caller.
            self.compose("down", "--volumes", "--remove-orphans", timeout=45)
            self.started = False

    def container(self, role: str) -> str:
        require(role in {"neuroslop", "xkassa"}, "Неизвестный сервис QA")
        container = self.compose("ps", "--all", "--quiet", role).strip()
        require(bool(re.fullmatch(r"[a-f0-9]{12,64}", container)), "Нет одного контейнера сервиса")
        labels = self.docker(
            "inspect", "--format",
            '{{index .Config.Labels "com.docker.compose.project"}} '
            '{{index .Config.Labels "com.docker.compose.service"}}', container,
        ).strip()
        require(labels == f"{self.project} {role}", "Контейнер не принадлежит тестовому проекту")
        return container

    def network(self, container: str) -> str:
        value = self.docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", container)
        networks = json.loads(value)
        require(len(networks) == 1, "Ожидается одна сеть контейнера оператора")
        net = next(iter(networks))
        label = self.docker("network", "inspect", "--format",
                            '{{index .Labels "com.docker.compose.project"}}', net).strip()
        require(label == self.project, "Сеть не принадлежит тестовому проекту")
        return net

    def inside(self, role: str, method: str, path: str, data: dict | None = None) -> dict:
        # Loopback remains available inside the disconnected operator. This
        # still uses its public control API and never reads its volumes.
        self.container(role)
        code = (
            "import json,sys,urllib.request;"
            "body=None if sys.argv[3]=='null' else sys.argv[3].encode();"
            "r=urllib.request.Request('http://127.0.0.1:8000'+sys.argv[2],data=body,"
            "method=sys.argv[1],headers={'Content-Type':'application/json'});"
            "print(urllib.request.urlopen(r,timeout=4).read().decode())"
        )
        result = self.compose("exec", "-T", role, "python", "-c", code,
                              method, path, json.dumps(data), timeout=12)
        return json.loads(result)

    @contextlib.contextmanager
    def stopped_store(self) -> Iterator[None]:
        self.container("neuroslop")
        self.compose("stop", "neuroslop")
        try:
            yield
        finally:
            self.compose("start", "neuroslop")
            self.healthy()

    @contextlib.contextmanager
    def disconnected_xkassa(self) -> Iterator[None]:
        container = self.container("xkassa")
        network = self.network(container)
        self.docker("network", "disconnect", network, container)
        try:
            value = self.docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", container)
            require(network not in json.loads(value), "Оператор остался подключён к тестовой сети")
            yield
        finally:
            self.docker("network", "connect", "--alias", "xkassa", network, container)
            self.healthy()

    @contextlib.contextmanager
    def paused_xkassa(self) -> Iterator[None]:
        container = self.container("xkassa")
        self.compose("pause", "xkassa")
        try:
            paused = self.docker("inspect", "--format", "{{.State.Paused}}", container)
            require(paused.strip() == "true", "Docker не поставил оператора на паузу")
            yield
        finally:
            self.compose("unpause", "xkassa")
            self.healthy()

    def playwright(self) -> None:
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        require(npm is not None, "Для браузерных тестов требуется npm")
        self.env.update({
            "QA_APP_URL": self.store_url,
            "QA_XKASSA_URL": self.xkassa_url,
            "QA_COMPOSE_PROJECT": self.project,
            "QA_COMPOSE_FILE": str(self.compose_file),
            "QA_ENV_FILE": str(self.env_file),
        })
        require((ROOT / "node_modules" / "@playwright" / "test").is_dir(),
                "Сначала выполните npm ci и npx playwright install chromium")
        self.execute([npm, "run", "test:e2e"], step="Playwright", timeout=510, passthrough=True)


def account(stand: Stand) -> Client:
    user = Client(stand.store_url)
    user.json("POST", "/api/auth/register", {
        "email": f"qa-{uuid.uuid4().hex[:15]}@example.test",
        "password": "Disposable-test!" + uuid.uuid4().hex,
    })
    profile = user.json("GET", "/api/me")
    require(profile.get("operator_name") == "X касса" and profile.get("live_enabled") is False,
            "Для тестов нужен профиль X касса без платного OpenRouter")
    return user


def topup(user: Client, amount: str) -> dict:
    response = user.json("POST", "/api/topups", {"amount": amount, "request_id": str(uuid.uuid4())})
    topup_id = response.get("id")
    require(bool(topup_id), "Новая заявка не содержит ID")
    return eventually(
        f"ссылка на тестовую форму {topup_id}",
        lambda: user.json("GET", "/api/topups/" + topup_id),
        lambda item: bool(item.get("confirmation_url") and item.get("provider_id")),
    )


def pay(stand: Stand, request: dict) -> str:
    provider_id = request["provider_id"]
    target = urllib.parse.urlsplit(request["confirmation_url"])
    require(target.scheme + "://" + target.netloc == stand.xkassa_url, "Форма не принадлежит X касса")
    require(target.path == "/checkout/" + provider_id, "Форма относится к другому платежу")
    stand.xkassa.request("POST", target.path, form=DEMO_CARD, expected=(200, 302, 303))
    payment = stand.xkassa.json("GET", "/v3/payments/" + provider_id, auth=True)
    require(payment.get("status") == "succeeded", "Тестовая оплаченная карта не дала succeeded")
    require(payment.get("metadata", {}).get("topup_id") == request["id"],
            "привязка платежа к тестовой заявке нарушена")
    return provider_id


def ledger(user: Client) -> list[dict]:
    return user.json("GET", "/api/history")["items"]


def wallet(user: Client) -> dict:
    data = user.json("GET", "/api/me")
    return {key: data[key] for key in ("balance_rub", "available_rub", "reserved_rub")}


def check_wallet(user: Client, balance: Money, reserved: Money = Money("0")) -> dict:
    amounts = wallet(user)
    values = tuple(Money(amounts[field]) for field in ("balance_rub", "available_rub", "reserved_rub"))
    require(values == (balance, balance - reserved, reserved), "Суммы кошелька не сходятся")
    return amounts


def credited_topup(user: Client, topup_id: str) -> dict:
    return eventually(f"зачисление {topup_id}", lambda: user.json("GET", "/api/topups/" + topup_id),
                      lambda item: item["status"] == "credited")


def check_credit(user: Client, created: dict, payment_id: str, amount: Money,
                 source: str | None = None) -> dict:
    current = credited_topup(user, created["id"])
    require(current["provider_id"] == payment_id, "В заявке сохранён другой ID платежа")
    require(Money(current["credited_rub"]) == amount, "В заявке зачислена другая сумма")
    if source:
        require(current["source"] == source, "Отличается источник зачисления")
    rows = [row for row in ledger(user) if row["kind"] == "topup" and row["id"] == created["id"]]
    require(len(rows) == 1 and rows[0]["status"] == "credited", "В истории нет единственного зачисления")
    require(Money(rows[0]["amount_rub"]) == amount, "Сумма зачисления в истории не совпадает")
    require(rows[0]["source"] == current["source"], "Отличается источник в истории")
    return {"topup_id": created["id"], "payment_id": payment_id, "source": current["source"],
            "history_rows": len(rows), "amount_rub": str(amount)}


def operator_payments(stand: Stand, *, stat: str | None = None, limit: int = 5) -> tuple[list[dict], int]:
    seen: set[str] = set()
    rows: list[dict] = []
    cursor = None
    for page in range(1, 551):
        params = {"limit": str(limit)}
        if stat:
            params["status"] = stat
        if cursor:
            params["cursor"] = cursor
        result = stand.xkassa.json("GET", "/v3/payments?" + urllib.parse.urlencode(params), auth=True)
        require(result.get("type") == "list", "Оператор вернул неизвестный формат выдачи")
        rows.extend(result["items"])
        cursor = result.get("next_cursor")
        if not cursor:
            ids = [row["id"] for row in rows]
            require(len(ids) == len(set(ids)), "Повтор payment ID между страницами")
            return rows, page
        require(cursor not in seen, "Повтор курсора списка оператора")
        seen.add(cursor)
    raise QaFailure("Список платежей не завершился за 550 страниц")


def mode(stand: Stand, value: str) -> None:
    stand.xkassa.json("POST", "/__demo/hooks/mode", {"mode": value})


def attempts(stand: Stand, payment_id: str) -> list[int | None]:
    target = "/__demo/hooks/" + payment_id
    return [entry["status_code"] for entry in stand.xkassa.json("GET", target)["attempts"]]


def reconciliation(stand: Stand, **values) -> dict:
    if values:
        return stand.store.json("POST", "/__demo/reconcile", values)
    return stand.store.json("GET", "/__demo/reconcile")


def a47(stand: Stand) -> dict:
    user = account(stand)
    check_wallet(user, Money("0"))
    mode(stand, "hold")
    try:
        request = topup(user, "1000.00")
        with stand.stopped_store():
            try:
                status = stand.store.request("GET", "/healthz", timeout=1).status
            except QaFailure:
                status = None
            require(status != 200, "Магазин отвечает в период запланированной остановки")
            operator_id = pay(stand, request)
            require(not attempts(stand, operator_id), "Вебхук доставлялся в период удержания")

        before = check_credit(user, request, operator_id, Money("1000"), "reconcile")
        money_before = check_wallet(user, Money("1000"))
        require(not attempts(stand, operator_id), "Зачисление было проверено после уведомления")
        stand.xkassa.json("POST", f"/__demo/hooks/{operator_id}/repeat", {"count": 2})
        statuses = eventually("два поздних вебхука", lambda: attempts(stand, operator_id),
                              lambda values: values == [200, 200])
        after = check_credit(user, request, operator_id, Money("1000"), "reconcile")
        require(before == after, "Повторная доставка изменила запись или её источник")
        return {"store_health_while_stopped": status, "credited_before_delivery": before,
                "wallet_before_duplicates": money_before, "late_webhook_statuses": statuses,
                "credited_after_duplicates": after, "wallet_after_duplicates": check_wallet(user, Money("1000"))}
    finally:
        mode(stand, "normal")


def a48(stand: Stand) -> dict:
    user = account(stand)
    reconciliation(stand, enabled=False)
    mode(stand, "hold")
    try:
        request = topup(user, "101.25")
        operator_id = pay(stand, request)
        previous = reconciliation(stand)
        require("checkpoint" in previous, "Снимку сверки недостаёт checkpoint")
        checkpoint = previous["checkpoint"]
        with stand.disconnected_xkassa():
            # The operator's independently-running worker records a failed
            # attempt while only its Compose network is detached.
            stand.inside("xkassa", "POST", f"/__demo/hooks/{operator_id}/release", {})
            failed_delivery = eventually(
                "сетевой сбой отправки вебхука",
                lambda: stand.inside("xkassa", "GET", f"/__demo/hooks/{operator_id}"),
                lambda snapshot: any(item["status_code"] is None and item.get("error")
                                     for item in snapshot["attempts"]),
            )
            reconciliation(stand, run=True)
            failed_run = eventually("ошибка списка оператора в магазине",
                                    lambda: reconciliation(stand),
                                    lambda snapshot: bool(snapshot.get("last_error")))
            require(failed_run["checkpoint"] == checkpoint,
                    "Граница сверки изменилась после ошибки выгрузки")
            check_wallet(user, Money("0"))
            require(not any(row["status"] == "credited" for row in ledger(user)),
                    "Появилось зачисление при недоступном операторе")

        reconciliation(stand, run=True, enabled=True)
        after = check_credit(user, request, operator_id, Money("101.25"))
        statuses = eventually("доставка после восстановления сети",
                              lambda: attempts(stand, operator_id), lambda values: 200 in values)
        confirmed, pages = operator_payments(stand, stat="succeeded")
        require({item["id"] for item in confirmed if item.get("metadata", {}).get("topup_id") == request["id"]}
                == {after["payment_id"]}, "Несовпадение ID у оператора и в истории")
        return {"checkpoint_unchanged": failed_run["checkpoint"] == checkpoint,
                "operator_timeout_attempts": sum(item["status_code"] is None
                                                 for item in failed_delivery["attempts"]),
                "delivery_statuses": statuses, "split_reconciled": after,
                "operator_list_pages": pages, "wallet": check_wallet(user, Money("101.25"))}
    finally:
        reconciliation(stand, enabled=True)
        mode(stand, "normal")


def a49(stand: Stand) -> dict:
    user = account(stand)
    # This case isolates the lost create response. A concurrent successful
    # sweep could legitimately discover the ID before the operator is frozen.
    # Wait for the last explicit sweep to complete before creating this topup.
    reconciliation(stand, enabled=False)
    previous_run = reconciliation(stand).get("run_id")
    reconciliation(stand, run=True)
    eventually("окончание контрольной сверки перед паузой", lambda: reconciliation(stand),
               lambda snapshot: snapshot.get("run_id") not in (None, previous_run)
               and bool(snapshot.get("pages")) and snapshot.get("last_error") is None)
    known = {item["id"] for item in operator_payments(stand)[0]}
    stand.xkassa.json("POST", "/__demo/faults", {"create_delay_seconds": 18})
    start = time.monotonic()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(user.json, "POST", "/api/topups", {
                "amount": "50.75", "request_id": str(uuid.uuid4()),
            })

            def new_payments() -> list[dict]:
                return [item for item in operator_payments(stand)[0] if item["id"] not in known]

            saved = eventually("платёж записан до отправки ответа POST", new_payments,
                               lambda entries: len(entries) == 1, timeout=2.7, interval=0.07)[0]
            require(not result.done(), "Команда создания уже вернулась до паузы")
            saved_in = round(time.monotonic() - start, 3)
            with stand.paused_xkassa():
                initial = result.result(timeout=7)
                timed_out_in = round(time.monotonic() - start, 3)
                require(initial["id"] == saved["metadata"]["topup_id"],
                        "Заявка относится к другому платежу")
                require(initial["status"] in {"checking", "creating"} and not initial.get("confirmation_url"),
                        "Исход при потерянном ответе не помечен как неопределённый")
                check_wallet(user, Money("0"))

        stand.xkassa.json("POST", "/__demo/faults", {"create_delay_seconds": 0})
        reconciliation(stand, run=True)
        completed = eventually("возобновление исходной заявки",
                               lambda: user.json("GET", "/api/topups/" + initial["id"]),
                               lambda stored: bool(stored.get("confirmation_url")))
        require(completed["provider_id"] == saved["id"], "Тайм-аут создал новый платёж")
        pay(stand, completed)
        after = check_credit(user, completed, saved["id"], Money("50.75"))
        related = [item["id"] for item in operator_payments(stand)[0]
                   if item["metadata"].get("topup_id") == completed["id"]]
        require(related == [saved["id"]], "Оператор создал дубликат после тайм-аута")
        return {"payment_seen_before_http_response_seconds": saved_in,
                "timeout_seconds": timed_out_in, "status_while_paused": initial["status"],
                "same_payment_count": len(related), "confirmed": after,
                "wallet": check_wallet(user, Money("50.75"))}
    finally:
        stand.xkassa.json("POST", "/__demo/faults", {"create_delay_seconds": 0})
        reconciliation(stand, enabled=True)


def percentile(samples: list[float], share: float) -> float:
    return round(sorted(samples)[max(0, math.ceil(len(samples) * share) - 1)], 3)


def a50(stand: Stand) -> dict:
    users = [account(stand) for _ in range(3)]
    baseline: list[float] = []
    baseline_paid = [Money("0") for _ in users]
    mode(stand, "normal")
    reconciliation(stand, enabled=True)
    for idx in range(10):
        owner = idx % len(users)
        amount = Money("10.00") + idx
        started = time.monotonic()
        created = topup(users[owner], str(amount))
        payment_id = pay(stand, created)
        check_credit(users[owner], created, payment_id, amount)
        baseline_paid[owner] += amount
        baseline.append(time.monotonic() - started)

    burst_started = time.monotonic()
    mode(stand, "hold")
    reconciliation(stand, enabled=False)
    peak_funding: list[tuple[int, dict, str, Money, float]] = []
    peak_orders: list[tuple[int, str, float]] = []
    try:
        # Seed more payments than one reconciliation page while webhooks are held.
        def payment_work(index: int) -> tuple[int, dict, str, Money, float]:
            owner = index % len(users)
            started = time.monotonic()
            amount = Money("12.00") + (index // 4)
            created = topup(users[owner], str(amount))
            return owner, created, pay(stand, created), amount, time.monotonic() - started

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            peak_funding = list(pool.map(payment_work, range(30)))

        require(all(not attempts(stand, payment) for _, _, payment, _, _ in peak_funding),
                "Вебхук покинул удержание до контрольной сверки")
        expected_by_owner = [
            {record["id"] for n, record, _, _, _ in peak_funding if n == owner}
            for owner in range(len(users))
        ]
        reconciliation(stand, run=True)
        for owner, expected in enumerate(expected_by_owner):
            eventually(f"сверка платежей пользователя QA {owner + 1}",
                       lambda: {row["id"] for row in ledger(users[owner])
                                if row["kind"] == "topup" and row["status"] == "credited"},
                       lambda paid: expected <= paid)
        recovered_in = time.monotonic() - burst_started
        pass_state = reconciliation(stand)
        pages = pass_state.get("pages")
        require(isinstance(pages, int) and pages >= 2,
                "Сверка приложения не подтвердила многостраничный проход")

        def duplicates(payment_id: str) -> None:
            stand.xkassa.json("POST", f"/__demo/hooks/{payment_id}/repeat", {"count": 2})
            eventually(f"два HTTP 200 для {payment_id}", lambda: attempts(stand, payment_id),
                       lambda values: values == [200, 200], timeout=30)

        def order_work(index: int) -> tuple[int, str, float]:
            owner = index % len(users)
            user = users[owner]
            start = time.monotonic()
            started = user.json("POST", "/api/chat", {
                "model": "slop/text", "messages": [{"role": "user", "content": "QA пик нагрузки"}],
                "limit_rub": "2", "request_id": str(uuid.uuid4()),
            })
            order = started.get("order", started)
            order_id = order.get("id")
            require(bool(order_id), "Параллельный заказ не содержит ID")
            finished = eventually(f"завершение заказа {order_id}",
                                  lambda: user.json("GET", "/api/orders/" + order_id),
                                  lambda item: item["status"] == "paid")
            require(Money(finished["charged_rub"]) == Money("1.35"), "Неточный расход заказа под нагрузкой")
            return owner, order_id, time.monotonic() - start

        # Interleave requests and late notifications to verify contention in
        # the money log instead of benchmarking two independent phases.
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            deliveries = []
            orders = []
            for index, (_, _, payment_id, _, _) in enumerate(peak_funding):
                deliveries.append(pool.submit(duplicates, payment_id))
                if index < 12:
                    orders.append(pool.submit(order_work, index))
            peak_orders = [future.result() for future in orders]
            for future in deliveries:
                future.result()

        success, operator_pages = operator_payments(stand, stat="succeeded")
        selected = {item["id"]: item for item in success
                    if item.get("metadata", {}).get("topup_id") in set().union(*expected_by_owner)}
        require(set(selected) == {op for _, _, op, _, _ in peak_funding},
                "Множества успешных платежей оператора и ожидаемых зачислений расходятся")
        wallets = []
        order_ids = {order_id for _, order_id, _ in peak_orders}
        require(len(order_ids) == 12, "Дубликаты ID у заказов всплеска")
        for owner, user in enumerate(users):
            timeline = ledger(user)
            rows = [row for row in timeline if row["kind"] == "topup" and row["status"] == "credited"]
            counts = Counter(row["id"] for row in rows)
            require(all(counts[identity] == 1 for identity in expected_by_owner[owner]),
                    "Потерянная или повторная запись зачисления под нагрузкой")
            own_orders = {oid for n, oid, _ in peak_orders if n == owner}
            credited_orders = Counter(
                row["id"] for row in timeline if row["kind"] == "order" and row["status"] == "paid"
            )
            require(credited_orders == Counter(own_orders), "Неверная кратность заказов под нагрузкой")
            deposits = baseline_paid[owner] + sum(
                (rub for created_owner, _, _, rub, _ in peak_funding if created_owner == owner),
                Money("0"),
            )
            wallets.append({"test_owner": owner + 1, **check_wallet(user, deposits - Money("1.35") * len(own_orders))})

        for owner, created, payment, amount, _ in peak_funding:
            require(Money(selected[payment]["amount"]["value"]) == amount, "Оператор вернул другую сумму")
            check_credit(users[owner], created, payment, amount, "reconcile")
        peak_times = [seconds for _, _, _, _, seconds in peak_funding]
        order_times = [seconds for _, _, seconds in peak_orders]
        return {
            "baseline_operations": len(baseline),
            "baseline_credit_p50_seconds": percentile(baseline, 0.50),
            "baseline_credit_p95_seconds": percentile(baseline, 0.95),
            "peak_payments": len(peak_funding),
            "peak_payment_form_p50_seconds": percentile(peak_times, 0.50),
            "peak_payment_form_p95_seconds": percentile(peak_times, 0.95),
            "peak_credited_after_seconds": round(recovered_in, 3),
            "peak_parallel_orders": len(peak_orders),
            "peak_order_p50_seconds": percentile(order_times, 0.50),
            "peak_order_p95_seconds": percentile(order_times, 0.95),
            "duplicate_http_200": sum(sum(v == 200 for v in attempts(stand, p))
                                      for _, _, p, _, _ in peak_funding),
            "application_scanned_pages": pages,
            "operator_list_pages": operator_pages,
            "drained_in_seconds": round(time.monotonic() - burst_started, 3),
            "confirmed_operator_ids": sorted(selected),
            "confirmed_order_ids": sorted(order_ids),
            "wallets": wallets,
        }
    finally:
        mode(stand, "normal")
        reconciliation(stand, enabled=True)


SCENARIOS: dict[str, Callable[[Stand], dict]] = {
    "A47": a47, "A48": a48, "A49": a49, "A50": a50,
}


def write_report(destination: pathlib.Path, report: dict) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".pending.json")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)


def main() -> int:
    cli = argparse.ArgumentParser(description="Сбои Docker и Playwright на отдельном стенде Нейрослопа.")
    cli.add_argument("--suite", choices=["all", "faults", "browser"], default="faults")
    cli.add_argument("--case", choices=SCENARIOS, action="append", help="Выбрать один или несколько A47–A50")
    cli.add_argument("--compose-file", type=pathlib.Path, default=ROOT / "compose.yaml")
    cli.add_argument("--output", type=pathlib.Path, default=ROOT / "qa-artifacts" / "docker-report.json")
    args = cli.parse_args()
    require(not (args.case and args.suite == "browser"), "--case относится только к прогонам сбоев")

    report: dict = {"suite": args.suite, "started_utc": datetime.now(timezone.utc).isoformat(),
                    "scenarios": [], "cleanup": None}
    failed = False
    with tempfile.TemporaryDirectory(prefix="neuroslop-qa-") as directory:
        stand = Stand(args.compose_file.resolve(), pathlib.Path(directory))
        report["compose_project"] = stand.project
        print(f"Тестовый Compose-проект {stand.project}", flush=True)
        try:
            stand.start()
            selected = (args.case or tuple(SCENARIOS)) if args.suite != "browser" else ()
            for identity in selected:
                started = time.monotonic()
                print(f"{identity} начат", flush=True)
                entry = {"id": identity}
                try:
                    entry["evidence"] = SCENARIOS[identity](stand)
                    entry["status"] = "passed"
                except QaFailure as error:
                    entry.update(status="failed", failure=str(error))
                    failed = True
                except Exception as error:
                    # Implementation errors can include raw HTTP content.
                    # Format only the exception's type in the shared report.
                    entry.update(status="failed", failure=type(error).__name__)
                    failed = True
                entry["duration_seconds"] = round(time.monotonic() - started, 3)
                report["scenarios"].append(entry)
                print(f"{identity} {entry['status']} {entry['duration_seconds']} с", flush=True)
                if "failure" in entry:
                    print(entry["failure"], flush=True)
                write_report(args.output, report)
            if args.suite in {"all", "browser"}:
                started = time.monotonic()
                try:
                    stand.playwright()
                    report["playwright"] = {"status": "passed"}
                except QaFailure as error:
                    report["playwright"] = {"status": "failed", "failure": str(error)}
                    failed = True
                report["playwright"]["duration_seconds"] = round(time.monotonic() - started, 3)
        except QaFailure as error:
            report["setup_failure"] = str(error)
            print(error, flush=True)
            failed = True
        finally:
            try:
                stand.cleanup()
                report["cleanup"] = "passed"
            except QaFailure as error:
                report["cleanup"] = {"status": "failed", "reason": str(error)}
                failed = True
            report["finished_utc"] = datetime.now(timezone.utc).isoformat()
            write_report(args.output, report)
    print(f"Отчёт {args.output}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
