export const byId = (id) => document.getElementById(id);
export const page = document.body.dataset.page;
export const recordId = document.body.dataset.recordId;
export const urlParams = new URLSearchParams(location.search);

export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
}

export function redirectToLogin() {
  const next = new URLSearchParams({ next: location.pathname + location.search });
  location.replace("/login?" + next);
}

export async function api(path, { method = "GET", data, signal } = {}) {
  const headers = { Accept: "application/json" };
  const options = { method, credentials: "same-origin", cache: "no-store", headers, signal };
  if (data !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError("Связь с сервисом прервалась. Проверьте соединение и попробуйте ещё раз.");
  }
  if (response.status === 204) return null;
  let result;
  if (response.headers.get("content-type")?.includes("json")) {
    try {
      result = await response.json();
    } catch {
      throw new ApiError("Сервис прислал неполный ответ.", response.status);
    }
  }
  if (!response.ok) {
    if (response.status === 401 && page !== "login" && page !== "register") redirectToLogin();
    const detail = result?.detail;
    const fallback = response.status === 404
      ? "Запись не найдена или недоступна с этого аккаунта."
      : "Сервис не смог выполнить запрос. Попробуйте ещё раз.";
    throw new ApiError(typeof detail === "string" ? detail : result?.error?.message || fallback, response.status);
  }
  if (!result) throw new ApiError("Сервис прислал ответ в неожиданном формате.", response.status);
  return result;
}

export function writeText(element, value) {
  const text = value ?? "";
  if (element.textContent !== text) element.textContent = text;
}

export function message(element, value) {
  if (!element) return;
  writeText(element, value);
  element.hidden = !value;
}

export function showError(error, element = byId("page-error")) {
  if (error.status !== 401 && error.name !== "AbortError") {
    message(element, error instanceof ApiError ? error.message : "Не удалось обновить страницу. Попробуйте ещё раз.");
  }
}

let toastTimer;
export function toast(value) {
  message(byId("toast"), value);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => message(byId("toast"), ""), 2700);
}

export function create(tag, className = "", value = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value) element.textContent = value;
  return element;
}

const decimals = /^([+-]?)(\d+)(?:\.(\d*))?(?:e([+-]?\d+))?$/i;

function decimalParts(value) {
  if (value === undefined || value === null || value === "") return null;
  const match = decimals.exec(String(value));
  if (!match) return null;
  const [, sign, whole, fraction = "", power = "0"] = match;
  const exponent = Number(power);
  if (!Number.isInteger(exponent) || Math.abs(exponent) > 42) return null;
  const digits = whole + fraction;
  const point = whole.length + exponent;
  const leading = point <= 0 ? "0" : digits.slice(0, point).padEnd(point, "0");
  const trailing = point <= 0 ? "0".repeat(-point) + digits : digits.slice(point);
  return {
    whole: leading.replace(/^0+(?=\d)/, ""),
    fraction: trailing.replace(/0+$/, ""),
    negative: sign === "-" && /[1-9]/.test(digits),
  };
}

export function decimal(value, minimum = 0) {
  const parts = decimalParts(value);
  if (!parts) return "—";
  const whole = parts.whole.replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");
  const fraction = parts.fraction.padEnd(minimum, "0");
  return (parts.negative ? "−" : "") + whole + (fraction ? "," + fraction : "");
}

export function rub(value, minimum = 2) {
  const number = decimal(value, minimum);
  return number === "—" ? number : number + " ₽";
}

export function usd(value) {
  const number = decimal(value, 2);
  return number === "—" ? number : "$" + number;
}

export function hasAmount(value) {
  const parts = decimalParts(value);
  return !!parts && /[1-9]/.test(parts.whole + parts.fraction);
}

export function amountInput(value, precision) {
  const cleaned = value.trim().replace(/[\s\u00a0\u202f]/g, "").replace(",", ".").replace(/^\./, "0.");
  if (!/^\d{1,12}(?:\.\d+)?$/.test(cleaned)) return null;
  const [,fraction = ""] = cleaned.split(".");
  if (fraction.length > precision) return null;
  const parts = decimalParts(cleaned);
  return parts.whole + (parts.fraction ? "." + parts.fraction : "");
}

// Format the unused portion of a reservation without rounding fractional kopecks.
export function unspent(limit, charge) {
  const left = decimalParts(limit);
  const right = decimalParts(charge);
  if (!left || !right || left.negative || right.negative) return null;
  const scale = Math.max(left.fraction.length, right.fraction.length);
  const toUnits = (parts) => BigInt(parts.whole + parts.fraction.padEnd(scale, "0"));
  const value = toUnits(left) - toUnits(right);
  if (value <= 0n) return null;
  if (scale === 0) return value.toString();
  const digits = value.toString().padStart(scale + 1, "0");
  return digits.slice(0, -scale) + "." + digits.slice(-scale);
}

const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
});

const dayFormat = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "numeric", month: "long", year: "numeric",
});

function dateFrom(value) {
  if (value === null || value === undefined || value === "") return null;
  const date = new Date(typeof value === "number" && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(date.valueOf()) ? null : date;
}

export function dateTime(value) {
  const date = dateFrom(value);
  return date ? dateFormat.format(date) : "—";
}

export function dateOnly(value) {
  const date = dateFrom(value);
  return date ? dayFormat.format(date) : "—";
}

export function safeCheckout(value) {
  try {
    const target = new URL(value);
    if (["http:", "https:"].includes(target.protocol) && !target.username && !target.password) return target.href;
  } catch {
    // A missing or malformed operator URL leaves the customer on the application.
  }
  return null;
}

export function requestId() {
  // randomUUID is restricted to secure contexts; getRandomValues also works on a local HTTP LAN.
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return [...crypto.getRandomValues(new Uint8Array(16))].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function readSession(key) {
  try {
    return JSON.parse(sessionStorage.getItem(key));
  } catch {
    return null;
  }
}

export function saveSession(key, value) {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Idempotency can still be maintained in the current page with storage disabled.
  }
}

const paymentStatuses = {
  creating: ["Создаём заявку", "pending"],
  checking: ["Проверяем платёж", "pending"],
  pending: ["Проверяем платёж", "pending"],
  credited: ["Зачислено", "success"],
  canceled: ["Платёж отменён", "error"],
  conflict: ["Нужна проверка", "pending"],
  failed: ["Оплата недоступна", "error"],
};
const orderStatuses = {
  reserved: ["В обработке", "pending"],
  running: ["В обработке", "pending"],
  paid: ["Оплачен", "success"],
  rejected: ["Отклонён", "error"],
  failed: ["Ошибка", "error"],
  uncertain: ["Результат уточняется", "pending"],
  unconfirmed: ["Ответ не подтверждён", "error"],
  review: ["Нужна проверка", "pending"],
};

export function statusLabel(kind, status, source) {
  if (kind === "topup" && status === "credited" && source === "reconcile") {
    return ["Восстановлено сверкой", "success"];
  }
  const statuses = kind === "topup" ? paymentStatuses : orderStatuses;
  return statuses[status] || ["Проверяем статус", "neutral"];
}

export function badge(element, kind, status, source) {
  const [label, tone] = statusLabel(kind, status, source);
  element.className = "status status-" + tone;
  writeText(element, label);
}

export function renderWallet(wallet) {
  if (!wallet) return;
  for (const element of document.querySelectorAll("[data-wallet]")) {
    writeText(element, rub(wallet[element.dataset.wallet]));
  }
}

export function renderOperator(user) {
  const name = user.operator_name || "X касса";
  for (const element of document.querySelectorAll("[data-operator-name]")) {
    writeText(element, name);
  }
  return name;
}

export async function openCabinet() {
  const user = await api("/api/me");
  renderWallet(user);
  renderOperator(user);
  const logout = byId("logout");
  if (logout) {
    logout.hidden = false;
    logout.addEventListener("click", async () => {
      logout.disabled = true;
      try {
        await api("/api/auth/logout", { method: "POST" });
        location.replace("/login");
      } catch (error) {
        showError(error);
        logout.disabled = false;
      }
    });
  }
  return user;
}

export async function updateWallet() {
  try {
    const user = await api("/api/me");
    renderWallet(user);
    return user;
  } catch {
    // Keep the last confirmed figures during a temporary request failure.
    return null;
  }
}

export async function copyText(value) {
  if (!value) return false;
  try {
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    const focused = document.activeElement;
    const field = create("textarea", "clipboard-target");
    field.value = value;
    (document.querySelector("dialog[open]") || document.body).append(field);
    try {
      field.select();
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      field.remove();
      focused?.focus();
    }
  }
}
