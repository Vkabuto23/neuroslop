import { api, byId, create, dateOnly, decimal, message, openCabinet, rub, showError, urlParams, writeText } from "./core.js";

const state = byId("catalog-state");
const results = byId("model-results");
const rows = byId("model-rows");
const retry = byId("reload-catalog");
const note = byId("catalog-mode-note");
const buttons = [...document.querySelectorAll("[data-mode]")];
let current = "demo";
let request;

function modelRow(model, mode) {
  const row = create("tr");
  const modelCell = create("th", "model-cell");
  modelCell.scope = "row";
  modelCell.append(create("strong", "mono", model.id));
  if (model.name && model.name !== model.id) modelCell.append(create("small", "subtle", model.name));
  const prompt = create("td", "amount", rub(model.prompt_rub_per_million, 0));
  const completion = create("td", "amount", rub(model.completion_rub_per_million, 0));
  const spent = create("td", "amount", rub(model.spent_today_rub ?? "0"));
  prompt.dataset.label = "Вход";
  completion.dataset.label = "Выход";
  spent.dataset.label = "За сегодня";
  const action = create("td", "model-action");
  const link = create("a", "button button-quiet button-small", "В чат");
  link.href = "/chat?" + new URLSearchParams({ model: model.id, mode });
  link.dataset.model = model.id;
  action.append(link);
  row.append(modelCell, prompt, completion, spent, action);
  return row;
}

function sourceCaption(fx) {
  if (!fx?.rate) return "";
  const day = fx.effective_date || fx.date;
  const source = fx.source === "cbr" ? "ЦБ РФ" : "Тестовый курс";
  return [source + " " + decimal(fx.rate) + " ₽/$", day ? dateOnly(day) : "", "Наценка 50 %"].filter(Boolean).join(" · ");
}

async function load(mode) {
  current = mode;
  request?.abort();
  const controller = new AbortController();
  request = controller;
  for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  message(state, "Загружаем модели…");
  results.hidden = true;
  retry.hidden = true;
  try {
    const data = await api("/api/models?" + new URLSearchParams({ mode }), { signal: controller.signal });
    if (request !== controller) return;
    if (!data.models?.length) {
      message(state, data.error || data.fx?.error || "В этом режиме пока нет доступных текстовых моделей.");
      retry.hidden = false;
      return;
    }
    message(state, "");
    rows.replaceChildren(...data.models.map((model) => modelRow(model, mode)));
    writeText(byId("catalog-rates"), sourceCaption(data.fx));
    results.hidden = false;
    if (data.error || data.fx?.error) message(note, data.error || data.fx.error);
  } catch (error) {
    if (error.name === "AbortError" || error.status === 401) return;
    message(state, error.message);
    retry.hidden = false;
  }
}

try {
  const user = await openCabinet();
  buttons.find((button) => button.dataset.mode === "live").disabled = !user.live_enabled;
  if (!user.live_enabled) {
    message(note, "OpenRouter выключен. Для реальных запросов задайте ключ и бюджет на сервере.");
  }
  for (const button of buttons) button.addEventListener("click", () => load(button.dataset.mode));
  retry.addEventListener("click", () => load(current));
  load(user.live_enabled && urlParams.get("mode") === "live" ? "live" : "demo");
} catch (error) {
  showError(error);
}
