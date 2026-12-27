import {
  amountInput, api, badge, byId, decimal, hasAmount, message, openCabinet, requestId, rub,
  showError, urlParams, usd, writeText,
} from "./core.js";
import { isPendingOrder, orderNotice, watchOrder } from "./order-progress.js";

const failedStates = new Set(["failed", "rejected", "review", "unconfirmed"]);

function prepareChat(user) {
  const form = byId("chat-form");
  const modelSelect = byId("chat-model");
  const composer = byId("chat-message");
  const submit = byId("send-chat");
  const error = byId("chat-error");
  const dialog = byId("live-dialog");
  const buttons = [...document.querySelectorAll("[data-mode]")];
  const reload = byId("reload-models");
  const liveLimit = byId("live-limit");
  const thread = byId("chat-thread");
  let mode = "demo";
  let models = [];
  let loading = false;
  let controller;
  let activeTurn;
  let submitting = false;
  let pendingRequest;
  let confirmedBody;

  function syncSubmit() {
    submit.disabled = submitting || loading || !modelSelect.value || !!activeTurn;
    submit.textContent = submitting ? "Отправляем…" : mode === "live" ? "К подтверждению" : "Отправить";
  }

  const model = () => models.find((entry) => entry.id === modelSelect.value);

  function renderRates() {
    const selected = model();
    writeText(byId("chat-quote-model"), selected?.id || "—");
    writeText(byId("chat-input-rate"), rub(selected?.prompt_rub_per_million, 0));
    writeText(byId("chat-output-rate"), rub(selected?.completion_rub_per_million, 0));
    message(byId("chat-rate-summary"), selected
      ? "За 1 млн · вход " + rub(selected.prompt_rub_per_million, 0) + " · выход " + rub(selected.completion_rub_per_million, 0)
      : "");
    syncSubmit();
  }

  function renderBudget() {
    const remaining = user.live_available_usd;
    const total = user.live_budget_usd == null ? "" : " из " + usd(user.live_budget_usd);
    message(byId("live-budget-hint"), mode !== "live" ? "" : remaining == null
      ? "Доступный бюджет будет проверен перед отправкой."
      : "В бюджете стенда доступно " + usd(remaining) + total + ".");
  }

  async function loadModels(nextMode, preferred = "") {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading = true;
    mode = nextMode;
    models = [];
    modelSelect.disabled = true;
    modelSelect.replaceChildren(new Option("Загружаем модели…", ""));
    renderRates();
    for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
    reload.hidden = true;
    message(error, "");

    const live = mode === "live";
    byId("live-limit-wrap").hidden = !live;
    liveLimit.disabled = !live;
    liveLimit.required = live;
    writeText(byId("chat-mode-note"), live
      ? "Запросы расходуют средства с ключа OpenRouter. Рубли в кабинете тестовые."
      : "Демо использует готовые ответы." + (user.live_enabled ? "" : " OpenRouter выключен в настройках сервера."));
    renderBudget();
    try {
      const list = await api("/api/models?" + new URLSearchParams({ mode }), { signal: request.signal });
      if (request !== controller) return;
      models = list.models ?? [];
      if (models.length) {
        modelSelect.replaceChildren(...models.map((entry) => new Option(entry.name && entry.name !== entry.id
          ? entry.name + " · " + entry.id : entry.id, entry.id)));
        if (models.some((entry) => entry.id === preferred)) modelSelect.value = preferred;
        modelSelect.disabled = false;
      } else {
        modelSelect.replaceChildren(new Option("Модели недоступны", ""));
      }
      const problem = list.error || list.fx?.error || (!models.length ? "Здесь пока нет доступных моделей." : "");
      message(error, problem);
      reload.hidden = !problem;
    } catch (failure) {
      if (request !== controller || failure.name === "AbortError") return;
      modelSelect.replaceChildren(new Option("Модели недоступны", ""));
      showError(failure, error);
      reload.hidden = false;
    } finally {
      if (request === controller) {
        loading = false;
        renderRates();
      }
    }
  }

  function addTurn(question, accepted) {
    const turn = byId("chat-turn-template").content.firstElementChild.cloneNode(true);
    const fields = Object.fromEntries([...turn.querySelectorAll("[data-turn]")].map((element) => [element.dataset.turn, element]));
    writeText(fields.question, question);
    fields.details.href = "/orders/" + encodeURIComponent(accepted.id);
    fields.details.hidden = false;
    byId("chat-empty").hidden = true;
    thread.append(turn);
    activeTurn = turn;

    function finishTurn() {
      if (activeTurn === turn) activeTurn = null;
      syncSubmit();
    }

    watchOrder(accepted.id, {
      initial: accepted,
      check: fields.check,
      render(order) {
        const pending = isPendingOrder(order);
        const hasUsage = order.prompt_tokens != null && order.completion_tokens != null;
        turn.dataset.status = order.status;
        writeText(fields.model, order.model);
        badge(fields.status, "order", order.status);
        if (pending && order.status !== "uncertain") writeText(fields.status, "Модель отвечает");
        message(fields.notice, orderNotice(order));
        message(fields.error, failedStates.has(order.status) ? order.reason || "Запрос не удалось завершить." : "");
        message(fields.response, order.response_text);
        message(fields.usage, hasUsage ? decimal(order.prompt_tokens) + " входных · " + decimal(order.completion_tokens) + " выходных токенов" : "");
        message(fields.charge, pending ? "" : rub(order.charged_rub ?? "0"));
        fields.check.hidden = !pending && order.usd_status !== "checking";
        if (!pending) finishTurn();
      },
      onError(failure) {
        if (failure.status === 401 || failure.status === 404) finishTurn();
        showError(failure, fields.error);
      },
      onWallet(wallet) {
        user.live_budget_usd = wallet.live_budget_usd;
        user.live_available_usd = wallet.live_available_usd;
        renderBudget();
      },
    });
    thread.parentElement.scrollTop = thread.parentElement.scrollHeight;
  }

  async function send(body) {
    if (submitting || activeTurn) return;
    const fingerprint = JSON.stringify(body);
    if (pendingRequest?.fingerprint !== fingerprint) pendingRequest = { fingerprint, id: requestId() };
    submitting = true;
    syncSubmit();
    message(error, "");
    try {
      const accepted = await api("/api/chat", { method: "POST", data: { ...body, request_id: pendingRequest.id } });
      if (!accepted.id) {
        message(error, "Ответ о создании заказа не получен. Повторите отправку того же сообщения.");
        return;
      }
      pendingRequest = null;
      const question = body.messages[0].content;
      if (composer.value.trim() === question) composer.value = "";
      addTurn(question, accepted);
      if (document.activeElement === submit || document.activeElement === document.body) composer.focus({ preventScroll: true });
    } catch (failure) {
      showError(failure, error);
      if (failure.status === 409) reload.hidden = false;
    } finally {
      submitting = false;
      syncSubmit();
    }
  }

  function requestBody() {
    const content = composer.value.trim();
    const selected = model();
    const limit = amountInput(byId("chat-limit").value, 9);
    if (!selected || !content) {
      message(error, "Выберите модель и введите сообщение.");
      return null;
    }
    if (limit === null) {
      message(error, "Укажите лимит в рублях числом с точностью до девяти знаков после запятой.");
      return null;
    }
    const body = { model: selected.id, messages: [{ role: "user", content }], limit_rub: limit };
    if (selected.pricing_version != null) body.pricing_version = selected.pricing_version;
    if (mode === "live") {
      const dollars = amountInput(liveLimit.value, 9);
      if (dollars === null || !hasAmount(dollars)) {
        message(error, "Укажите положительный лимит в USD.");
        liveLimit.focus();
        return null;
      }
      if (user.live_available_usd != null && Number(dollars) > Number(user.live_available_usd)) {
        message(error, "Лимит в USD превышает доступный бюджет стенда.");
        liveLimit.focus();
        return null;
      }
      body.live = true;
      body.limit_usd = dollars;
    }
    return body;
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const body = requestBody();
    if (!body) return;
    message(error, "");
    if (!body.live) {
      send(body);
      return;
    }
    confirmedBody = body;
    writeText(byId("confirm-model"), body.model);
    writeText(byId("confirm-rub"), rub(body.limit_rub));
    writeText(byId("confirm-usd"), usd(body.limit_usd));
    dialog.showModal();
  });
  composer.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !submit.disabled) {
      event.preventDefault();
      submit.click();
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
  dialog.addEventListener("cancel", () => { confirmedBody = null; });
  modelSelect.addEventListener("change", renderRates);
  buttons.find((button) => button.dataset.mode === "live").disabled = !user.live_enabled;
  for (const button of buttons) button.addEventListener("click", () => {
    if (button.dataset.mode !== mode) loadModels(button.dataset.mode);
  });
  reload.addEventListener("click", () => loadModels(mode, modelSelect.value));
  const initialMode = user.live_enabled && urlParams.get("mode") === "live" ? "live" : "demo";
  loadModels(initialMode, urlParams.get("model") || "");
}

try {
  prepareChat(await openCabinet());
} catch (error) {
  showError(error);
}
