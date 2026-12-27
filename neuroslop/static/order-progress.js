import { api, dateTime, toast, updateWallet } from "./core.js";

const activeStates = new Set(["reserved", "running", "uncertain"]);
const budgetActiveStates = new Set(["reserved", "checking"]);

export const isPendingOrder = (order) => activeStates.has(order.status);

export function orderNotice(order) {
  if (order.status === "uncertain") {
    return order.check_until
      ? "Связь с моделью прервалась. Проверим результат до " + dateTime(order.check_until) + ". Пока резерв удерживается."
      : "Связь с моделью прервалась. Проверяем результат запроса.";
  }
  if (isPendingOrder(order)) return "Резерв освободится после расчёта. Заказ продолжит обрабатываться, если закрыть вкладку.";
  if (order.status === "unconfirmed") return "Ответ модели не сохранился. Резерв освобождён, списано 0 ₽.";
  return "";
}

export function watchOrder(id, { check, initial, render, onError, onWallet }) {
  let latest = initial;
  let timer;
  let checking = false;
  let stopped = false;
  if (latest) render(latest);

  async function refresh(manual = false) {
    if (checking || stopped) return;
    clearTimeout(timer);
    checking = true;
    check.disabled = true;
    try {
      latest = await api("/api/orders/" + encodeURIComponent(id));
      render(latest);
      const wallet = await updateWallet();
      if (wallet) onWallet?.(wallet);
      if (manual) toast("Статус проверен");
    } catch (error) {
      stopped = error.status === 401 || error.status === 404;
      onError(error);
    } finally {
      checking = false;
      check.disabled = stopped;
      if (!stopped && (!latest || isPendingOrder(latest) || budgetActiveStates.has(latest.usd_status))) {
        timer = setTimeout(refresh, 1200);
      }
    }
  }

  check.addEventListener("click", () => refresh(true));
  refresh();
}
