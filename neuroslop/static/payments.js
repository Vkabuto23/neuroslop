import {
  amountInput, api, badge, byId, dateTime, hasAmount, message, openCabinet, page, readSession,
  recordId, requestId, rub, safeCheckout, saveSession, showError, toast, updateWallet, writeText,
} from "./core.js";

function prepareTopup(user) {
  const form = byId("topup-form");
  const field = byId("topup-amount");
  const submit = form.querySelector('button[type="submit"]');
  const error = byId("topup-error");
  const presets = [...document.querySelectorAll("[data-amount]")];
  const storageKey = "ns:topup-attempt:" + user.id;
  let attempt = readSession(storageKey);
  let submitting = false;
  if (attempt?.amount) field.value = attempt.amount.replace(".", ",");

  function reflectAmount() {
    const amount = amountInput(field.value, 2);
    writeText(byId("topup-preview"), rub(amount));
    for (const preset of presets) preset.setAttribute("aria-pressed", String(amount === preset.dataset.amount));
  }

  for (const preset of presets) {
    preset.addEventListener("click", () => {
      field.value = preset.dataset.amount;
      message(error, "");
      reflectAmount();
    });
  }
  field.addEventListener("focus", () => field.select());
  field.addEventListener("input", reflectAmount);
  reflectAmount();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submitting) return;
    const amount = amountInput(field.value, 2);
    if (amount === null || !hasAmount(amount)) {
      message(error, "Введите сумму больше нуля с точностью до двух знаков после запятой.");
      field.focus();
      return;
    }
    message(error, "");
    if (attempt?.amount !== amount) {
      attempt = { amount, id: requestId() };
      saveSession(storageKey, attempt);
    }
    submitting = true;
    submit.disabled = true;
    submit.textContent = "Готовим оплату…";
    let navigating = false;
    try {
      const payment = await api("/api/topups", {
        method: "POST",
        data: { amount, request_id: attempt.id },
      });
      if (!payment.id) {
        message(error, "Заявка ещё не получена. Повторите проверку той же суммы.");
        return;
      }
      saveSession(storageKey, null);
      const checkout = payment.status === "pending" && safeCheckout(payment.confirmation_url);
      location.assign(checkout || "/topups/" + encodeURIComponent(payment.id));
      navigating = true;
    } catch (failure) {
      showError(failure, error);
    } finally {
      if (!navigating) {
        submit.disabled = false;
        submitting = false;
        submit.textContent = "Перейти к оплате";
      }
    }
  });
}

function trackPayment(user) {
  const check = byId("check-payment");
  const checkout = byId("open-checkout");
  const description = byId("payment-description");
  const panel = byId("payment-panel");
  const pending = new Set(["creating", "checking", "pending"]);
  let timer;
  let loading = false;
  let latest;

  function optional(id, value) {
    writeText(byId(id), value);
    byId(id + "-row").hidden = !value;
  }

  function render(payment) {
    latest = payment;
    panel.hidden = false;
    const name = payment.operator_name || user.operator_name || "X касса";
    badge(byId("payment-status"), "topup", payment.status, payment.source);
    writeText(byId("payment-amount"), rub(payment.amount_rub));
    writeText(byId("payment-credited"), rub(payment.credited_rub ?? "0"));
    writeText(byId("payment-id"), payment.id);
    optional("provider-id", payment.provider_id);
    optional("paid-at", payment.paid_at ? dateTime(payment.paid_at) : "");
    optional("credited-at", payment.credited_at ? dateTime(payment.credited_at) : "");
    optional("payment-source", { reconcile: "Сверка", webhook: "Уведомление " + name }[payment.source] || "");
    const waiting = pending.has(payment.status);
    const link = waiting && safeCheckout(payment.confirmation_url);
    checkout.hidden = !link;
    if (link) checkout.href = link;
    else checkout.removeAttribute("href");

    if (waiting) {
      writeText(description, "Зачислим сумму, когда " + name + " подтвердит оплату.");
      message(byId("payment-note"), "Статус обновится автоматически. Повторно платить не нужно.");
    } else if (payment.status === "credited") {
      writeText(description, "Деньги уже доступны на тестовом балансе.");
      message(byId("payment-note"), "");
    } else {
      const merchantCancellation = payment.status === "canceled" && payment.reason_code === "canceled_by_merchant";
      const reason = merchantCancellation
        ? (name === "X касса" ? "Платёж отменён на форме X кассы." : "Магазин отменил платёж.")
        : payment.reason;
      writeText(description, reason || (payment.status === "canceled" ? "Платёж отменён." : "Операция требует проверки."));
      message(byId("payment-note"), "");
    }
    message(byId("payment-error"), "");
  }

  async function refresh(manual = false) {
    if (loading) return;
    clearTimeout(timer);
    loading = true;
    check.disabled = true;
    let keepChecking = true;
    try {
      const payment = await api("/api/topups/" + encodeURIComponent(recordId));
      render(payment);
      keepChecking = pending.has(payment.status);
      await updateWallet();
      if (manual) toast("Статус проверен");
    } catch (failure) {
      if (failure.status === 404) {
        panel.hidden = true;
        checkout.hidden = true;
        writeText(description, "Заявка не найдена или недоступна.");
        keepChecking = false;
      } else {
        const errorTarget = latest ? byId("payment-error") : byId("page-error");
        showError(failure, errorTarget);
        keepChecking = failure.status !== 401 && (!latest || pending.has(latest.status));
      }
    } finally {
      loading = false;
      check.disabled = false;
      if (keepChecking) timer = setTimeout(refresh, 1800);
    }
  }

  check.addEventListener("click", () => refresh(true));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && latest && pending.has(latest.status)) refresh();
  });
  refresh();
}

try {
  const user = await openCabinet();
  if (page === "topup-new") prepareTopup(user);
  else trackPayment(user);
} catch (failure) {
  showError(failure);
}
