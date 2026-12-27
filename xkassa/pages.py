"""HTML for the simulated checkout and the local delivery controls."""

import json
import sqlite3
from html import escape


def _layout(title: str, main: str, *, script: str = "", gateway: bool = False) -> str:
    scripts = f'<script src="{script}" defer></script>' if script else ""
    brand = '<span class="brand"><span class="mark" aria-hidden="true">X</span> X касса</span>'
    if not gateway:
        brand = '<a href="/" class="brand"><span class="mark" aria-hidden="true">X</span> X касса</a>'
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)} · X касса</title>
  <link rel="stylesheet" href="/assets/styles.css">
  {scripts}
</head>
<body{' class="gateway"' if gateway else ''}>
  <header class="masthead">
    <div class="frame masthead-inner">
      {brand}
      <span class="mode">{'Тестовая оплата' if gateway else 'Демонстрационный режим'}</span>
    </div>
  </header>
  <main class="frame">{main}</main>
  <footer class="frame footer">Стенд Нейрослопа · операции с тестовыми деньгами</footer>
</body>
</html>"""


def _money(minor: int) -> str:
    rubles, kopecks = divmod(minor, 100)
    return f"{rubles:,}".replace(",", " ") + f",{kopecks:02d} ₽"


def _summary(row: sqlite3.Row) -> str:
    payment_id = escape(row["id"])
    topup = json.loads(row["metadata"]).get("topup_id")
    topup_display = (
        f'<dt>Заявка Нейрослопа</dt><dd data-testid="checkout-topup-id">{escape(topup)}</dd>'
        if isinstance(topup, str)
        else ""
    )
    return f"""
    <aside class="summary" aria-label="Детали платежа">
      <p class="eyebrow">Нейрослоп</p>
      <p class="amount">{_money(row['amount_minor'])}</p>
      <p class="summary-title">Пополнение тестового баланса</p>
      <dl>
        <dt>Платёж</dt><dd data-testid="checkout-payment-id">{payment_id}</dd>
        {topup_display}
      </dl>
    </aside>"""


def checkout(row: sqlite3.Row, message: str | None = None) -> str:
    pid = escape(row["id"])
    return_link = escape(row["return_url"], quote=True)
    if row["status"] != "pending":
        paid = row["status"] == "succeeded"
        title = "Оплата прошла" if paid else "Платёж отменён"
        if paid:
            description = "X касса сохранила тестовый платёж. Статус пополнения можно посмотреть в Нейрослопе."
        elif row["cancellation_reason"] == "insufficient_funds":
            description = "Недостаточно средств на тестовой карте. Для оплаты создайте новое пополнение."
        else:
            description = "Оплату по этой заявке отменили. Деньги не списаны."
        result = f"""
        <section class="panel receipt" aria-labelledby="outcome">
          <p class="outcome {'successful' if paid else 'declined'}">{'Подтверждён' if paid else 'Отменён'}</p>
          <h1 id="outcome">{title}</h1>
          <p class="muted">{description}</p>
          <a class="button primary" href="{return_link}">Вернуться в Нейрослоп</a>
        </section>"""
        return _layout(title, f'<div class="checkout-grid">{_summary(row)}{result}</div>', gateway=True)

    error = f'<p class="problem" role="alert">{escape(message)}</p>' if message else ""
    heading = "Оплатить пополнение"
    form = f"""
    <section class="panel" aria-labelledby="checkout-heading">
      <h1 id="checkout-heading">{heading}</h1>
      <p class="muted intro">Выберите одну из двух вымышленных карт или заполните её поля вручную.</p>
      <div class="test-cards" aria-label="Варианты тестовой карты">
        <button type="button" class="test-card" aria-label="Карта с балансом" aria-pressed="false"
          data-card="0000000000000001">
          <span>Карта с балансом</span>
          <span class="card-caption"><span>•••• 0001</span><strong>Оплата пройдёт</strong></span>
        </button>
        <button type="button" class="test-card" aria-label="Карта без средств" aria-pressed="false"
          data-card="0000000000000002">
          <span>Карта без средств</span>
          <span class="card-caption"><span>•••• 0002</span><strong>Отказ</strong></span>
        </button>
      </div>
      {error}
      <form method="post" action="/checkout/{pid}" autocomplete="off">
        <label for="card-number">Номер карты</label>
        <input id="card-number" name="card_number" inputmode="numeric" placeholder="0000 0000 0000 0001"
          maxlength="19" required spellcheck="false">
        <div class="form-pair">
          <div>
            <label for="expiry">Срок действия</label>
            <input id="expiry" name="expiry" inputmode="numeric" placeholder="12/39"
              maxlength="7" required>
          </div>
          <div>
            <label for="cvc">CVC</label>
            <input id="cvc" name="cvc" type="password" inputmode="numeric" placeholder="000"
              maxlength="3" required>
          </div>
        </div>
        <p class="hint">Для обеих тестовых карт срок действия 12/39 и CVC 000.</p>
        <div class="actions">
          <button type="submit" class="button primary" name="action" value="pay">Оплатить</button>
          <button type="submit" class="button secondary" name="action" value="cancel"
            formnovalidate>Отменить платёж</button>
        </div>
      </form>
      <a class="leave-checkout" href="{return_link}">Вернуться к заявке</a>
    </section>"""
    return _layout(
        heading, f'<div class="checkout-grid">{_summary(row)}{form}</div>',
        script="/assets/checkout.js", gateway=True,
    )


def home(controls: bool) -> str:
    link = '<a class="button primary" href="/demo">Открыть панель уведомлений</a>' if controls else ""
    return _layout("Симулятор", f"""
        <section class="panel standalone">
          <h1>Симулятор платежей Нейрослопа</h1>
          <p class="muted">Форма оплаты открывается из заявки на пополнение в магазине.</p>
          {link}
        </section>""")


def not_found() -> str:
    return _layout("Платёж не найден", """
        <section class="panel standalone">
          <h1>Платёж не найден</h1>
          <p class="muted">Откройте заявку на пополнение в кабинете и воспользуйтесь ссылкой из неё.</p>
        </section>""")


MODE_NAMES = {"normal": "Отправлять", "hold": "Удерживать", "drop": "Терять"}
DELIVERY_NAMES = {
    "not_scheduled": "Ожидает оплаты", "held": "Удерживается", "pending": "Ожидает доставки",
    "dropped": "Потерян", "expired": "Срок доставки истёк", "delivered": "Доставлен",
}
PAYMENT_NAMES = {"pending": "Ожидает оплаты", "canceled": "Отменён", "succeeded": "Подтверждён"}


def _attempts(hook: dict) -> str:
    attempts = hook["attempts"]
    if not attempts:
        return '<p class="muted">Попыток пока нет.</p>'
    rows = []
    for attempt in reversed(attempts):
        state = f"HTTP {attempt['status_code']}" if attempt["status_code"] else "Ошибка соединения"
        mode = "Повтор вручную" if attempt["manual"] else "По очереди"
        rows.append(f"<li><span>{escape(attempt['attempted_at'])}</span><strong>{state}</strong><span>{mode}</span></li>")
    return f'<ul class="attempts">{"".join(rows)}</ul>'


def _delivery_item(row: sqlite3.Row, hook: dict) -> str:
    pid = escape(row["id"])
    status = row["status"]
    disabled = "disabled" if hook["state"] == "not_scheduled" else ""
    notice = f'<p class="hint">Повторов в очереди · {hook["batch_pending"]}</p>' if hook["batch_pending"] else ""
    action_labels = (
        ("release", "Доставить сейчас"), ("repeat", "Повторить дважды"),
        ("hold", "Задержать"), ("drop", "Потерять"),
    )
    buttons = "".join(
        f'<form method="post" action="/demo/hooks/{pid}/{key}">'
        f'<button type="submit" class="button secondary" {disabled if key == "repeat" else ""}>'
        f'{label}</button></form>'
        for key, label in action_labels
    )
    event = f'<code>{escape(hook["event"])}</code>' if hook["event"] else ""
    return f"""
    <article class="panel delivery-item" aria-label="Платёж {pid}">
      <div class="delivery-heading">
        <div><h2>{_money(row['amount_minor'])}</h2><p class="mono muted">{pid}</p></div>
        <div class="delivery-badges">
          <span class="outcome {'successful' if status == 'succeeded' else 'declined' if status == 'canceled' else ''}">{PAYMENT_NAMES[status]}</span>
          <span class="outcome">{DELIVERY_NAMES[hook['state']]}</span>
        </div>
      </div>
      <div class="delivery-actions">{buttons}</div>
      {notice}
      <details>
        <summary>Попытки доставки · {len(hook['attempts'])}</summary>
        {event}
        {_attempts(hook)}
      </details>
    </article>"""


def controls(rows: list[sqlite3.Row], hooks: dict, settings: dict) -> str:
    options = "".join(
        f'<button name="mode" value="{key}" class="button '
        f'{"primary" if settings["mode"] == key else "secondary"}" aria-pressed="'
        f'{"true" if settings["mode"] == key else "false"}">{label}</button>'
        for key, label in MODE_NAMES.items()
    )
    items = "".join(_delivery_item(row, hooks[row["id"]]) for row in rows)
    return _layout("Доставка уведомлений", f"""
    <div class="operator">
      <div class="operator-heading">
        <div><p class="eyebrow">Тестовый оператор</p><h1>Доставка уведомлений</h1></div>
        <a class="button secondary" href="/demo">Обновить список</a>
      </div>
      <section class="mode-panel" aria-label="Режим новых уведомлений">
        <div><h2>Новые уведомления</h2><p class="muted">Смена режима действует на платежи с ещё не созданным событием.</p></div>
        <form class="delivery-actions" method="post" action="/demo/mode">{options}</form>
      </section>
      <section class="delivery-list" aria-label="Платежи">
        {items or '<p class="panel muted">Платежей пока нет. Создайте пополнение в Нейрослопе.</p>'}
      </section>
    </div>""")
