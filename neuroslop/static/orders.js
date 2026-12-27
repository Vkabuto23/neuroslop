import {
  amountInput, api, badge, byId, dateTime, decimal, hasAmount, message, openCabinet, page, readSession,
  recordId, requestId, rub, saveSession, showError, toast, unspent, updateWallet, urlParams, usd, writeText,
} from "./core.js";

const panel = byId("order-panel");
const orderError = byId("order-error");
const activeStates = new Set(["reserved", "running", "uncertain"]);
const budgetActiveStates = new Set(["reserved", "checking"]);

function detailsRow(row, field, value) {
  byId(row).hidden = !value;
  writeText(byId(field), value);
}

function orderNotice(order) {
  const hold = activeStates.has(order.status);
  if (order.status === "uncertain") {
    const deadline = order.check_until ? dateTime(order.check_until) : "";
    return deadline
      ? "Связь с моделью прервалась. Проверим результат до " + deadline + ". Пока резерв удерживается."
      : "Связь с моделью прервалась. Проверяем результат запроса.";
  }
  if (hold) return "Резерв освободится после расчёта. Заказ продолжит обрабатываться, если закрыть вкладку.";
  if (order.status === "unconfirmed") return "Ответ модели не сохранился. Резерв освобождён, списано 0 ₽.";
  return "";
}

function renderOrder(order) {
  panel.hidden = false;
  panel.dataset.status = order.status;
  byId("order-loading")?.setAttribute("hidden", "");
  writeText(byId("order-heading"), "Заказ № " + String(order.id).slice(0, 8));
  const channel = { chat: "Чат", api: "API" }[order.channel];
  const timestamp = order.created_at ? dateTime(order.created_at) : "";
  writeText(byId("order-meta"), [order.model, channel, timestamp].filter(Boolean).join(" · "));
  writeText(byId("order-id"), order.id);
  badge(byId("order-status"), "order", order.status);

  message(byId("order-message"), orderNotice(order));
  const hasFinalError = ["failed", "rejected", "review", "unconfirmed"].includes(order.status);
  message(orderError, hasFinalError ? order.reason || "Запрос не удалось завершить." : "");

  byId("order-response-wrap").hidden = !order.response_text;
  writeText(byId("order-response"), order.response_text || "");
  writeText(byId("order-charge"), rub(order.charged_rub ?? "0"));

  const hasUsage = order.prompt_tokens != null && order.completion_tokens != null;
  byId("usage-table").hidden = !hasUsage;
  if (hasUsage) {
    writeText(byId("order-input-tokens"), decimal(order.prompt_tokens));
    writeText(byId("order-output-tokens"), decimal(order.completion_tokens));
    writeText(byId("order-input-rate"), rub(order.prompt_rub_per_million, 0));
    writeText(byId("order-output-rate"), rub(order.completion_rub_per_million, 0));
    writeText(byId("order-input-cost"), rub(order.input_rub));
    writeText(byId("order-output-cost"), rub(order.output_rub));
  }
  writeText(byId("order-limit"), rub(order.limit_rub));
  detailsRow("order-hold-row", "order-hold", hasAmount(order.reserved_rub) ? rub(order.reserved_rub) : "");
  detailsRow("order-rate-row", "order-rate", order.fx_rate ? decimal(order.fx_rate) + " ₽/$" : "");
  const providerState = {
    held: "Часть бюджета в резерве",
    reserved: "Часть бюджета в резерве",
    checking: "Расход уточняется",
    pending: "Расход уточняется",
    review: "Нужна ручная проверка",
    manual: "Нужна ручная проверка",
    settled: "Расход подтверждён",
    released: "Резерв освобождён",
  }[order.usd_status];
  const providerAmount = order.charged_usd == null ? "" : usd(order.charged_usd);
  detailsRow("order-usd-row", "order-usd", [providerState, providerAmount].filter(Boolean).join(" · "));

  const unused = order.status === "paid" ? unspent(order.limit_rub, order.charged_rub) : null;
  message(byId("order-release"), unused ? "Неиспользованный резерв " + rub(unused) + " снова доступен." : "");

  const link = byId("order-details");
  if (link) {
    link.hidden = false;
    link.href = "/orders/" + encodeURIComponent(order.id);
  }
  const restart = byId("new-order");
  if (restart) restart.hidden = activeStates.has(order.status);
}

function orderTracker(onChange, onMissing, onWallet) {
  let target;
  let polling;
  let timer;
  let last;

  async function refresh(manual = false) {
    if (!target || polling === target) return;
    clearTimeout(timer);
    const id = target;
    polling = id;
    const check = byId("check-order");
    check.disabled = true;
    try {
      const current = await api("/api/orders/" + encodeURIComponent(id));
      if (id !== target) return;
      last = current;
      renderOrder(current);
      onChange(current);
      const wallet = await updateWallet();
      if (id === target && wallet) onWallet?.(wallet);
      if (manual) toast("Статус проверен");
    } catch (error) {
      if (id !== target) return;
      if (error.status === 404) {
        target = null;
        panel.hidden = true;
        byId("order-loading")?.setAttribute("hidden", "");
        message(byId("page-error"), "Заказ не найден или недоступен.");
        onMissing();
      } else {
        showError(error, panel.hidden ? byId("page-error") : orderError);
      }
    } finally {
      if (polling === id) polling = null;
      if (id === target) {
        check.disabled = false;
        if (!last || activeStates.has(last.status) || budgetActiveStates.has(last.usd_status)) {
          timer = setTimeout(refresh, 1200);
        }
      }
    }
  }

  byId("check-order").addEventListener("click", () => refresh(true));
  document.addEventListener("visibilitychange", () => {
    if (target && !document.hidden) refresh();
  });

  return {
    watch(id, first) {
      clearTimeout(timer);
      target = id;
      last = first || null;
      if (first?.id && first?.status) renderOrder(first);
      refresh();
    },
    clear() {
      clearTimeout(timer);
      target = null;
      last = null;
      panel.hidden = true;
    },
  };
}

function prepareChat(user) {
  const form = byId("chat-form");
  const field = byId("chat-model");
  const submit = byId("send-chat");
  const error = byId("chat-error");
  const description = byId("chat-mode-note");
  const dialog = byId("live-dialog");
  const modeButtons = [...document.querySelectorAll("[data-mode]")];
  const loadAgain = byId("reload-models");
  const liveLimit = byId("live-limit");
  const attemptKey = "ns:active-order:" + user.id;
  let formMode = "demo";
  let models = [];
  let loading = false;
  let controller;
  let currentOrder;
  let submitting = false;
  let pendingRequest;
  let confirmedBody;

  const tracker = orderTracker(
    (order) => {
      currentOrder = order;
      syncSubmit();
    },
    () => {
      currentOrder = null;
      saveSession(attemptKey, null);
      syncSubmit();
    },
    (wallet) => {
      user.live_available_usd = wallet.live_available_usd;
      user.live_budget_usd = wallet.live_budget_usd;
      if (formMode === "live") showLiveBudget();
    },
  );

  function syncSubmit() {
    submit.disabled = submitting || loading || !field.value || activeStates.has(currentOrder?.status);
    if (!submitting) submit.textContent = formMode === "live" ? "К подтверждению" : "Отправить в демо";
  }

  function showModelRate() {
    const model = models.find((entry) => entry.id === field.value);
    const rates = model
      ? "Вход " + rub(model.prompt_rub_per_million, 0) + " · Выход " + rub(model.completion_rub_per_million, 0) + " за 1 млн"
      : "У модели отдельные тарифы на вход и выход.";
    writeText(byId("chat-rates"), rates);
    syncSubmit();
  }

  function showLiveBudget() {
    const remaining = user.live_available_usd;
    if (remaining == null) {
      message(byId("live-budget-hint"), "Доступный бюджет будет проверен перед отправкой.");
      return;
    }
    const total = user.live_budget_usd == null ? "" : " из " + usd(user.live_budget_usd);
    message(byId("live-budget-hint"), "В бюджете стенда доступно " + usd(remaining) + total + ".");
  }

  async function loadModels(mode, modelId = "") {
    controller?.abort();
    const currentController = new AbortController();
    controller = currentController;
    loading = true;
    formMode = mode;
    models = [];
    field.disabled = true;
    field.replaceChildren(new Option("Загружаем модели…", ""));
    syncSubmit();
    for (const button of modeButtons) button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
    loadAgain.hidden = true;
    message(error, "");
    const live = mode === "live";
    byId("live-limit-wrap").hidden = !live;
    liveLimit.disabled = !live;
    liveLimit.required = live;
    description.className = "notice " + (live ? "notice-warning" : "notice-soft");
    if (live) {
      message(description, "Реальные запросы расходуют средства с ключа OpenRouter. Рубли в кабинете тестовые.");
      showLiveBudget();
    } else {
      const note = user.live_enabled ? "" : " OpenRouter выключен в настройках сервера.";
      message(description, "В демо используются готовые ответы." + note);
    }
    try {
      const list = await api("/api/models?" + new URLSearchParams({ mode }), { signal: currentController.signal });
      if (controller !== currentController) return;
      models = list.models ?? [];
      if (models.length) {
        field.replaceChildren(...models.map((model) => new Option(model.name && model.name !== model.id
          ? model.name + " · " + model.id : model.id, model.id)));
        if (models.some((model) => model.id === modelId)) field.value = modelId;
        field.disabled = false;
      } else {
        field.replaceChildren(new Option("Модели недоступны", ""));
      }
      const reason = list.error || list.fx?.error || (!models.length ? "Здесь пока нет доступных моделей." : "");
      if (reason) {
        message(error, reason);
        loadAgain.hidden = false;
      }
    } catch (failure) {
      if (controller !== currentController || failure.name === "AbortError") return;
      field.replaceChildren(new Option("Модели недоступны", ""));
      showError(failure, error);
      loadAgain.hidden = false;
    } finally {
      if (controller === currentController) {
        loading = false;
        showModelRate();
      }
    }
  }

  function clearOrder() {
    tracker.clear();
    currentOrder = null;
    saveSession(attemptKey, null);
    const url = new URL(location.href);
    url.searchParams.delete("order");
    history.replaceState(null, "", url);
    syncSubmit();
  }

  function remember(id) {
    const url = new URL(location.href);
    url.searchParams.set("order", id);
    history.replaceState(null, "", url);
    saveSession(attemptKey, id);
  }

  function focusOrder() {
    const heading = byId("order-heading");
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
    panel.scrollIntoView({ block: "nearest", behavior: "instant" });
  }

  async function send(body) {
    if (submitting) return;
    const fingerprint = JSON.stringify(body);
    if (pendingRequest?.fingerprint !== fingerprint) pendingRequest = { fingerprint, id: requestId() };
    submitting = true;
    syncSubmit();
    submit.textContent = "Отправляем…";
    message(error, "");
    try {
      const accepted = await api("/api/chat", {
        method: "POST",
        data: { ...body, request_id: pendingRequest.id },
      });
      if (!accepted.id) {
        message(error, "Ответ о создании заказа не получен. Повторите отправку того же запроса.");
        return;
      }
      pendingRequest = null;
      currentOrder = accepted;
      remember(accepted.id);
      tracker.watch(accepted.id, accepted);
      focusOrder();
      updateWallet();
    } catch (failure) {
      showError(failure, error);
      if (failure.status === 409) loadAgain.hidden = false;
    } finally {
      submitting = false;
      syncSubmit();
    }
  }

  function prepareRequest() {
    const content = byId("chat-message").value.trim();
    const model = models.find((item) => item.id === field.value);
    const limit = amountInput(byId("chat-limit").value, 9);
    if (!model || !content) {
      message(error, "Выберите модель и введите сообщение.");
      return null;
    }
    if (limit === null) {
      message(error, "Укажите лимит в рублях числом с точностью до девяти знаков после запятой.");
      return null;
    }
    const body = { model: model.id, messages: [{ role: "user", content }], limit_rub: limit };
    if (model.pricing_version != null) body.pricing_version = model.pricing_version;
    if (formMode === "live") {
      const limitUsd = amountInput(liveLimit.value, 9);
      if (limitUsd === null || !hasAmount(limitUsd)) {
        message(error, "Укажите положительный лимит в USD.");
        liveLimit.focus();
        return null;
      }
      if (user.live_available_usd != null && Number(limitUsd) > Number(user.live_available_usd)) {
        message(error, "Лимит в USD превышает доступный бюджет стенда.");
        liveLimit.focus();
        return null;
      }
      body.live = true;
      body.limit_usd = limitUsd;
    }
    return body;
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const body = prepareRequest();
    if (!body) return;
    if (body.live) {
      confirmedBody = body;
      writeText(byId("confirm-rub"), rub(body.limit_rub));
      writeText(byId("confirm-usd"), usd(body.limit_usd));
      dialog.showModal();
    } else {
      send(body);
    }
  });
  byId("confirm-live").addEventListener("click", () => {
    const body = confirmedBody;
    confirmedBody = null;
    dialog.close();
    if (body) send(body);
  });
  byId("cancel-live").addEventListener("click", () => {
    confirmedBody = null;
    dialog.close();
    loadModels("demo");
  });
  dialog.addEventListener("close", () => { confirmedBody = null; });
  byId("new-order").addEventListener("click", () => {
    clearOrder();
    byId("chat-message").value = "";
    byId("chat-message").focus();
  });
  field.addEventListener("change", showModelRate);
  modeButtons.find((button) => button.dataset.mode === "live").disabled = !user.live_enabled;
  for (const button of modeButtons) button.addEventListener("click", () => {
    if (button.dataset.mode !== formMode) loadModels(button.dataset.mode);
  });
  loadAgain.addEventListener("click", () => loadModels(formMode, field.value));
  const preferred = urlParams.get("model");
  const mode = user.live_enabled && urlParams.get("mode") === "live" ? "live" : "demo";
  loadModels(mode, preferred || "");
  const openOrder = urlParams.get("order") || (!preferred && readSession(attemptKey));
  if (openOrder) {
    currentOrder = { status: "running" };
    syncSubmit();
    tracker.watch(openOrder);
  }
}

try {
  const user = await openCabinet();
  if (page === "chat") prepareChat(user);
  else orderTracker(() => {}, () => {}).watch(recordId);
} catch (error) {
  showError(error);
}
