import {
  api, badge, byId, create, dateTime, hasAmount, message, openCabinet, renderWallet, rub, showError, writeText,
} from "./core.js";

const rows = byId("history-list");
const state = byId("history-state");
const count = byId("history-count");
const kind = byId("filter-kind");
const model = byId("filter-model");
const source = byId("filter-source");
const clear = byId("clear-filters");
let items = [];
let previousList;
let refreshing = false;

function applicableSource(item) {
  return item.kind === "topup" ? item.source : item.channel;
}

function sourceName(item) {
  return { reconcile: "Сверка", webhook: "Вебхук", chat: "Чат", api: "API" }[applicableSource(item)] || "";
}

function rowFor(item) {
  const topup = item.kind === "topup";
  const row = create("li");
  Object.assign(row.dataset, { testid: "history-row", kind: item.kind, id: item.id, status: item.status });
  const link = create("a", "history-row");
  link.href = (topup ? "/topups/" : "/orders/") + encodeURIComponent(item.id);
  const glyph = create("span", "row-glyph " + (topup ? "row-glyph-credit" : ""), topup ? "+" : "↗");
  glyph.setAttribute("aria-hidden", "true");
  const details = create("span", "history-copy");
  const name = topup ? "Пополнение" : item.model || "Запрос к модели";
  details.append(create("strong", "history-title", name));
  const when = dateTime(item.credited_at || item.created_at);
  const metadata = [when !== "—" ? when : "", sourceName(item), "№ " + String(item.id).slice(0, 8)].filter(Boolean);
  details.append(create("span", "history-meta", metadata.join(" · ")));
  const status = create("span");
  badge(status, item.kind, item.status, item.source);
  const charged = topup ? (item.status === "credited" ? item.amount_rub : "0") : item.charged_rub ?? "0";
  const prefix = hasAmount(charged) ? (topup ? "+" : "−") : "";
  const money = create("span", "history-amount amount " + (prefix === "+" ? "credit-amount" : ""), prefix + rub(charged));
  const arrow = create("span", "row-arrow", "›");
  arrow.setAttribute("aria-hidden", "true");
  link.append(glyph, details, status, money, arrow);
  row.append(link);
  return row;
}

function render() {
  const active = kind.value || model.value || source.value;
  clear.hidden = !active;
  const filtered = items.filter((item) =>
    (!kind.value || item.kind === kind.value) &&
    (!model.value || item.model === model.value) &&
    (!source.value || applicableSource(item) === source.value)
  );
  writeText(count, "Найдено: " + filtered.length);
  rows.replaceChildren(...filtered.map(rowFor));
  rows.hidden = !filtered.length;
  if (filtered.length) {
    state.hidden = true;
  } else {
    state.replaceChildren();
    state.append(create("h3", "", active ? "Ничего не найдено" : "Операций пока нет"));
    state.append(create("p", "subtle", active ? "Сбросьте фильтры, чтобы показать всю историю." : "Первое пополнение или запрос появится здесь."));
    state.hidden = false;
  }
}

function syncModels() {
  const selected = model.value;
  const names = [...new Set(items.map((item) => item.model).filter(Boolean))].sort();
  const all = new Option("Все модели", "");
  model.replaceChildren(all, ...names.map((name) => new Option(name, name)));
  if (names.includes(selected)) model.value = selected;
}

async function refresh(first = false) {
  if (refreshing) return;
  refreshing = true;
  try {
    const data = await api("/api/history");
    renderWallet(data.wallet);
    const list = JSON.stringify(data.items);
    if (list !== previousList) {
      previousList = list;
      items = data.items;
      syncModels();
      render();
    }
  } catch (error) {
    if (first) {
      if (error.status !== 401) message(state, error.message);
    } else {
      showError(error);
    }
  } finally {
    refreshing = false;
  }
}

for (const filter of [kind, model, source]) filter.addEventListener("change", render);
clear.addEventListener("click", () => {
  for (const filter of [kind, model, source]) filter.value = "";
  render();
  kind.focus();
});

try {
  const user = await openCabinet();
  const option = source.querySelector('option[value="webhook"]');
  option.textContent = "Уведомление " + (user.operator_name || "X касса");
  await refresh(true);
  setInterval(() => { if (!document.hidden) refresh(); }, 4200);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
} catch (error) {
  showError(error);
}
