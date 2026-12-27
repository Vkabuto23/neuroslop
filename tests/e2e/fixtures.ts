import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { expect, type APIRequestContext, type Page, type Locator } from "@playwright/test";
import { origins } from "./origins";

export type Wallet = {
  balance_rub: string;
  available_rub: string;
  reserved_rub: string;
};

export type Topup = {
  id: string;
  status: string;
  amount_rub: string;
  credited_rub?: string;
  provider_id?: string;
  confirmation_url?: string;
  source?: string;
};

export type Order = {
  id: string;
  status: string;
  model: string;
  channel?: string;
  charged_rub?: string;
};

type Payment = {
  id: string;
  status: string;
  metadata: { topup_id: string };
  confirmation?: { confirmation_url?: string; return_url?: string };
  cancellation_details?: { reason: string };
};

export type HistoryRow = {
  id: string;
  kind: "topup" | "order";
  status: string;
  amount_rub?: string;
  charged_rub?: string;
  source?: string;
  model?: string;
};

const storeHeaders = { Origin: origins.store };
const xkassaAuth = "Basic " + Buffer.from("demo-shop:demo-secret").toString("base64");

export function credentials() {
  return {
    email: "qa-" + randomUUID().slice(0, 15) + "@example.test",
    password: "Test-only!" + randomUUID(),
  };
}

export async function secretAction<T>(failure: string, action: () => Promise<T>): Promise<T> {
  try {
    return await action();
  } catch {
    // Transport errors can echo request headers or arguments. Preserve the
    // failed step's meaning without writing its temporary credentials.
    throw new Error(failure);
  }
}

export async function register(client: APIRequestContext) {
  const account = credentials();
  const response = await secretAction("Запрос регистрации тестового аккаунта не завершился", () =>
    client.post(origins.store + "/api/auth/register", {
    data: account,
    headers: storeHeaders,
  }));
  expect(response.status(), "регистрация тестового аккаунта").toBeLessThan(300);
  expect(response.status()).toBeGreaterThanOrEqual(200);
  const profileResponse = await client.get(origins.store + "/api/me");
  expect(profileResponse.status(), "тестовая сессия").toBe(200);
  const profile = await profileResponse.json();
  expect(profile.operator_name, "браузерные данные тестируются только в X касса").toBe("X касса");
  expect(profile.live_enabled, "платный OpenRouter выключен в тестовом стенде").toBe(false);
  return account;
}

export async function wallet(client: APIRequestContext): Promise<Wallet> {
  const response = await client.get(origins.store + "/api/me");
  expect(response.status(), "состояние кошелька").toBe(200);
  return await response.json();
}

export async function history(client: APIRequestContext): Promise<HistoryRow[]> {
  const response = await client.get(origins.store + "/api/history");
  expect(response.status(), "история аккаунта").toBe(200);
  const decoded = await response.json();
  return decoded.items;
}

export async function xkassaPayment(client: APIRequestContext, id: string): Promise<Payment> {
  const response = await client.get(origins.xkassa + "/v3/payments/" + id, {
    headers: { Authorization: xkassaAuth },
  });
  expect(response.status(), "платёж через публичный API оператора").toBe(200);
  return await response.json();
}

export async function xkassaPayments(client: APIRequestContext): Promise<Payment[]> {
  const payments: Payment[] = [];
  let cursor: string | undefined;
  const seen = new Set<string>();
  for (let attempts = 0; attempts < 500; attempts++) {
    const params = new URLSearchParams({ limit: "25" });
    if (cursor) params.set("cursor", cursor);
    const response = await client.get(origins.xkassa + "/v3/payments?" + params, {
      headers: { Authorization: xkassaAuth },
    });
    expect(response.status(), "страница платежей оператора").toBe(200);
    const page = await response.json();
    payments.push(...page.items);
    cursor = page.next_cursor ?? undefined;
    if (!cursor) return payments;
    if (seen.has(cursor)) throw new Error("Повтор курсора списка оператора");
    seen.add(cursor);
  }
  throw new Error("Список платежей не завершился за 500 страниц");
}

export async function getTopup(client: APIRequestContext, id: string): Promise<Topup> {
  const response = await client.get(origins.store + "/api/topups/" + id);
  expect(response.status(), "статус заявки").toBe(200);
  return await response.json();
}

export async function createTopup(client: APIRequestContext, amount: string): Promise<Topup> {
  const response = await client.post(origins.store + "/api/topups", {
    headers: storeHeaders,
    data: { amount, request_id: randomUUID() },
  });
  expect(response.status(), "создание тестовой заявки").toBeLessThan(300);
  expect(response.status()).toBeGreaterThanOrEqual(200);
  const created: Topup = await response.json();
  expect(created.id, "идентификатор заявки").toBeTruthy();
  let current = created;
  await expect.poll(async () => {
    current = await getTopup(client, created.id);
    return Boolean(current.provider_id && current.confirmation_url);
  }, { message: "форма оператора стала доступна" }).toBe(true);
  assertCheckout(current.confirmation_url!);
  return current;
}

export function assertCheckout(url: string) {
  const target = new URL(url, origins.xkassa);
  expect(target.origin, "локальный оператор").toBe(origins.xkassa);
  expect(target.pathname).toMatch(/^\/checkout\/[^/]+$/);
}

export async function postConfirmation(
  client: APIRequestContext,
  topup: Topup,
  card: "funded" | "empty" = "funded",
) {
  assertCheckout(topup.confirmation_url!);
  const response = await client.post(topup.confirmation_url!, {
    form: {
      card_number: card === "funded" ? "0000000000000001" : "0000000000000002",
      expiry: "12/39",
      cvc: "000",
      action: "pay",
    },
    maxRedirects: 0,
  });
  expect([200, 302, 303]).toContain(response.status());
}

export async function fund(client: APIRequestContext, amount: string) {
  const topup = await createTopup(client, amount);
  await postConfirmation(client, topup);
  await expect.poll(async () => (await getTopup(client, topup.id)).status).toBe("credited");
  return await getTopup(client, topup.id);
}

export async function testControl(
  client: APIRequestContext,
  owner: "store" | "xkassa",
  path: string,
  data: Record<string, unknown> = {},
) {
  const response = await client.post(origins[owner] + "/__demo/" + path, { data });
  expect(response.status(), owner + " control /__demo/" + path).toBeLessThan(300);
  expect(response.status()).toBeGreaterThanOrEqual(200);
}

export async function delivery(client: APIRequestContext, paymentId: string) {
  const response = await client.get(origins.xkassa + "/__demo/hooks/" + paymentId);
  expect(response.status(), "состояние доставки эмулятора").toBe(200);
  return await response.json() as { state: string; attempts: { status_code: number | null }[] };
}

export async function getOrder(client: APIRequestContext, id: string): Promise<Order> {
  const response = await client.get(origins.store + "/api/orders/" + id);
  expect(response.status(), "тестовый заказ").toBe(200);
  return await response.json();
}

export async function modelCalls(client: APIRequestContext, model: string) {
  const response = await client.get(origins.store + "/__demo/models");
  expect(response.status(), "счётчик вызовов тестовой модели").toBe(200);
  const responseBody = await response.json();
  return Number(responseBody.calls[model] ?? 0);
}

export async function submitDemoOrder(
  client: APIRequestContext,
  model: string,
  rub = "2",
  content = "Сколько стоит этот тестовый запрос?",
) {
  const response = await client.post(origins.store + "/api/chat", {
    headers: storeHeaders,
    data: { model, messages: [{ role: "user", content }], limit_rub: rub, request_id: randomUUID() },
  });
  const result = await response.json();
  const order: Order = result.order ?? result;
  expect(Boolean(order.id), "ответ содержит ID заказа").toBe(true);
  return order;
}

export async function createKey(client: APIRequestContext, name: string) {
  const response = await client.post(origins.store + "/api/keys", {
    headers: storeHeaders,
    data: { name },
  });
  expect(response.status(), "создание тестового ключа").toBe(201);
  const result = await response.json();
  // Never send the full value to an assertion formatter or test attachments.
  expect(typeof result.key === "string" && result.key.length > 10, "ключ выдан").toBe(true);
  return { id: String(result.id), secret: String(result.key) };
}

export async function apiCompletion(client: APIRequestContext, secret: string) {
  const response = await secretAction("HTTP-запрос с временным API-ключом не завершился", () =>
    client.post(origins.store + "/v1/chat/completions", {
    headers: {
      Authorization: "Bearer " + secret,
      "X-Neuroslop-Limit-Rub": "2",
      "Idempotency-Key": randomUUID(),
    },
    data: { model: "slop/text", messages: [{ role: "user", content: "Привет!" }] },
  }));
  // Status-only errors keep authentication headers out of assertion output.
  expect(response.status(), "демо-запрос OpenAI-совместимого API").toBe(200);
  return await response.json();
}

export async function money(locator: Locator, expected: number, label = "денежное значение") {
  await expect(locator).toBeVisible();
  await expect.poll(async () => {
    const value = (await locator.innerText()).replace(/[−]/gu, "-").replace(/[^\d,.\-]/gu, "");
    return value ? Number(value.replace(",", ".")) : NaN;
  }, { message: label }).toBe(expected);
}

export async function shownWallet(page: Page, available: number, reserved: number, balance?: number) {
  await money(page.getByTestId("wallet-available"), available, "сумма доступна");
  await money(page.getByTestId("wallet-reserved"), reserved, "сумма в резерве");
  if (balance !== undefined) {
    await money(page.getByTestId("wallet-balance"), balance, "остаток баланса");
  }
}

export function rows(page: Page, kind: "topup" | "order", id?: string) {
  const selector = '[data-testid="history-row"][data-kind="' + kind + '"]';
  if (!id) return page.locator(selector);
  return page.locator(selector + "[data-id=" + JSON.stringify(id) + "]");
}

export async function uiCheckout(page: Page, amount: string) {
  await page.goto("/topups/new");
  await page.getByLabel("Сумма пополнения, ₽").fill(amount);
  await page.getByRole("button", { name: "Перейти в X кассу", exact: true }).click();
  await expect(page).toHaveURL(url => url.origin === origins.xkassa &&
    /^\/checkout\/[^/]+$/.test(url.pathname));
  return new URL(page.url()).pathname.split("/").pop()!;
}

export async function uiPay(page: Page, type: "funded" | "empty" | "cancel" = "funded") {
  if (type !== "cancel") {
    const funded = type === "funded";
    await page.getByRole("button", {
      name: funded ? "Карта с балансом" : "Карта без средств",
    }).click();
    // Both card numbers are fixed fictional lab fixtures.
    await expect(page.getByLabel("Номер карты")).toHaveValue(funded ?
      /^0000\s?0000\s?0000\s?0001$/ : /^0000\s?0000\s?0000\s?0002$/);
  }
  const posted = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === origins.xkassa && url.pathname.startsWith("/checkout/") &&
      response.request().method() === "POST";
  });
  await page.getByRole("button", {
    name: type === "cancel" ? "Отменить платёж" : "Оплатить",
    exact: true,
  }).click();
  expect((await posted).status(), "X касса обработала браузерную форму").toBe(303);
  await expect(page.getByRole("link", { name: "Вернуться в Нейрослоп" })).toBeVisible();
}

export async function returnToStore(page: Page) {
  await page.getByRole("link", { name: "Вернуться в Нейрослоп" }).click();
  await expect(page).toHaveURL(url => url.origin === origins.store &&
    /^\/topups\/[^/]+$/.test(url.pathname));
}

export async function chatForm(page: Page, model: string, limit: string, content: string) {
  const chat = new URL("/chat", origins.store);
  chat.searchParams.set("model", model);
  await page.goto(chat.toString());
  const modelInput = page.getByRole("combobox", { name: "Модель" });
  await expect(modelInput).toBeEnabled();
  await expect(modelInput).toHaveValue(model);
  await page.getByLabel("Лимит на запрос, ₽").fill(limit);
  await page.getByRole("textbox", { name: "Сообщение", exact: true }).fill(content);
}

export async function sendChat(page: Page): Promise<Order> {
  const submitted = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === origins.store && url.pathname === "/api/chat" &&
      response.request().method() === "POST";
  });
  await page.getByRole("button", { name: "Отправить", exact: true }).click();
  const decoded = await (await submitted).json();
  const order: Order = decoded.order ?? decoded;
  expect(Boolean(order.id), "чат вернул ID заказа").toBe(true);
  return order;
}

const run = promisify(execFile);

// Only the ephemeral project made by the QA launcher can be stopped by P10.
export const composeProject = (() => {
  const name = process.env.QA_COMPOSE_PROJECT;
  if (!name) return undefined;
  if (!/^nsqa-[a-z0-9]{8,20}$/.test(name)) {
    throw new Error("P10 accepts only the dedicated nsqa-* Compose project");
  }
  return name;
})();

async function compose(args: string[]) {
  if (!composeProject) throw new Error("Для P10 требуется изолированный Compose-проект");
  const prefix = ["compose", "--project-name", composeProject];
  if (process.env.QA_COMPOSE_FILE) prefix.push("--file", process.env.QA_COMPOSE_FILE);
  if (process.env.QA_ENV_FILE) prefix.push("--env-file", process.env.QA_ENV_FILE);
  try {
    return await run("docker", [...prefix, ...args], { timeout: 25_000, windowsHide: true });
  } catch {
    // Compose errors can include inherited environment interpolation.
    throw new Error("Команда " + args[0] + " для тестового Compose-проекта завершилась ошибкой");
  }
}

export async function changeStoreService(action: "stop" | "start") {
  const result = await compose(["ps", "--all", "--quiet", "neuroslop"]);
  const container = result.stdout.trim();
  if (!/^[a-f0-9]{12,64}$/.test(container)) {
    throw new Error("У тестового проекта нет единственного контейнера neuroslop");
  }
  const resultInspect = await run("docker", [
    "inspect", "--format", '{{index .Config.Labels "com.docker.compose.project"}}', container,
  ], { timeout: 10_000, windowsHide: true });
  expect(resultInspect.stdout.trim(), "проект целевого контейнера").toBe(composeProject);
  await compose([action, "neuroslop"]);
}

export async function readyStore(client: APIRequestContext) {
  await expect.poll(async () => await client.get(origins.store + "/healthz", { timeout: 1200 })
    .then(resp => resp.status()).catch(() => 0), { timeout: 15_000 }).toBe(200);
}
