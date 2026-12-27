import { badge, byId, dateTime, decimal, hasAmount, message, openCabinet, recordId, rub, showError, unspent, usd, writeText } from "./core.js";
import { orderNotice, watchOrder } from "./order-progress.js";

const panel = byId("order-panel");
const orderError = byId("order-error");

function detailsRow(row, field, value) {
  byId(row).hidden = !value;
  writeText(byId(field), value);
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

}

try {
  await openCabinet();
  watchOrder(recordId, {
    check: byId("check-order"),
    render: renderOrder,
    onError(error) {
      if (error.status === 404) {
        panel.hidden = true;
        byId("order-loading")?.setAttribute("hidden", "");
        message(byId("page-error"), "Заказ не найден или недоступен.");
      } else {
        showError(error, panel.hidden ? byId("page-error") : orderError);
      }
    },
  });
} catch (error) {
  showError(error);
}
