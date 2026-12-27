import { expect, test, type Locator, type Page } from "@playwright/test";
import {
  apiCompletion, chatForm, createKey, credentials, fund, getOrder, history, modelCalls, money,
  register, rows, secretAction, sendChat, shownWallet, submitDemoOrder, testControl,
} from "./fixtures";
import { origins } from "./origins";

function modelChatLink(page: Page, model: string) {
  const selector = "a[data-model=" + JSON.stringify(model) + "]";
  return page.getByRole("link", { name: /В чат/ }).and(page.locator(selector)).first();
}

async function orderDetails(page: Page, id: string) {
  const link = page.getByRole("link").and(page.locator('a[href="/orders/' + id + '"]')).first();
  await link.click();
  await expect(page).toHaveURL("/orders/" + id);
  await expect(page.getByTestId("order-panel")).toBeVisible();
}

test("P12 · Каталог, ставки и выбор модели", async ({ page }) => {
  await register(page.request);
  await page.goto("/models");
  const list = page.getByTestId("models-list");
  await expect(page.getByRole("heading", { name: "Текстовые модели" })).toBeVisible();
  await expect(list).toContainText("slop/text");
  await expect(list).toContainText("slop/mini");
  await expect(list).toContainText(/270[\s\u00a0\u202f]*₽/u);
  await expect(list).toContainText(/810[\s\u00a0\u202f]*₽/u);
  await expect(page.getByText(/1 млн токенов/i).first()).toBeVisible();
  await expect(page.getByText(/90[\s\u00a0\u202f]*₽/u).first()).toBeVisible();

  await modelChatLink(page, "slop/text").click();
  await expect(page).toHaveURL(url => url.pathname === "/chat" &&
    url.searchParams.get("model") === "slop/text");
  await expect(page.getByRole("combobox", { name: "Модель" })).toHaveValue("slop/text");
  await expect(page.getByLabel("Лимит на запрос, ₽")).toBeEnabled();
  await expect(page.getByRole("button", { name: "Отправить", exact: true })).toBeVisible();
});

test("P13 · Резерв и детали списания", async ({ page }) => {
  await register(page.request);
  await fund(page.request, "1000");
  await testControl(page.request, "store", "models/slop/text", { action: "hold" });
  try {
    await chatForm(page, "slop/text", "2", "Тест резервирования");
    const order = await sendChat(page);
    await page.goto("/operations");
    await shownWallet(page, 998, 2, 1000);
    await expect(rows(page, "order", order.id)).toBeVisible();
    await testControl(page.request, "store", "models/slop/text", { action: "release" });
    await expect.poll(async () => (await getOrder(page.request, order.id)).status).toBe("paid");

    await page.reload();
    await shownWallet(page, 998.65, 0, 998.65);
    await orderDetails(page, order.id);
    const panel = page.getByTestId("order-panel");
    await expect(panel).toContainText("slop/text");
    await expect(panel).toContainText(/2[\s\u00a0\u202f]?000/u);
    await expect(panel).toContainText(/1[\s\u00a0\u202f]?000/u);
    await expect(panel).toContainText(/270[\s\u00a0\u202f]*₽/u);
    await expect(panel).toContainText(/810[\s\u00a0\u202f]*₽/u);
    await money(page.getByTestId("order-input-cost"), 0.54);
    await money(page.getByTestId("order-output-cost"), 0.81);
    await money(page.getByTestId("order-charge"), 1.35);
  } finally {
    await testControl(page.request, "store", "models/slop/text", { action: "release" });
  }
});

test("P14 · Два заказа в двух вкладках одного аккаунта", async ({ context, page }) => {
  await register(page.request);
  await fund(page.request, "100");
  const before = await modelCalls(page.request, "slop/race");
  await testControl(page.request, "store", "models/slop/race", { action: "hold" });
  const other = await context.newPage();
  try {
    await Promise.all([
      chatForm(page, "slop/race", "80", "Первый заказ по 80 ₽"),
      chatForm(other, "slop/race", "80", "Второй заказ по 80 ₽"),
    ]);
    const result = await Promise.all([sendChat(page), sendChat(other)]);
    expect(new Set(result.map(order => order.id)).size).toBe(2);

    await page.goto("/operations");
    await shownWallet(page, 20, 80, 100);
    const orderRows = rows(page, "order");
    await expect(orderRows).toHaveCount(2);
    const rejected = orderRows.and(page.locator('[data-status="rejected"]'));
    await expect(rejected).toHaveCount(1);
    await expect(rejected).toContainText(/отклон|недостаточно/i);
    await testControl(page.request, "store", "models/slop/race", { action: "release" });
    await expect.poll(async () => (await history(page.request))
      .filter(row => row.kind === "order").map(row => row.status).sort()).toEqual(["paid", "rejected"]);

    await page.reload();
    await shownWallet(page, 20, 0, 20);
    const paid = rows(page, "order").and(page.locator('[data-status="paid"]'));
    await expect(paid).toHaveCount(1);
    await expect(paid).toContainText(/80(?:[.,]00)?[\s\u00a0\u202f]*₽/u);
    expect(await modelCalls(page.request, "slop/race") - before).toBe(1);
  } finally {
    await testControl(page.request, "store", "models/slop/race", { action: "release" });
    await other.close();
  }
});

test("P15 · Отказ модели и закрытие вкладки до ответа", async ({ context, page }) => {
  await register(page.request);
  await fund(page.request, "1000");
  await testControl(page.request, "store", "models/slop/text", { action: "fail" });
  try {
    await chatForm(page, "slop/text", "2", "Подтверждённый отказ модели");
    const failed = await sendChat(page);
    await expect.poll(async () => (await getOrder(page.request, failed.id)).status).toBe("failed");
    await page.goto("/operations");
    await shownWallet(page, 1000, 0, 1000);
    await orderDetails(page, failed.id);
    await expect(page.getByTestId("order-status")).toContainText(/отказ|ошиб/i);
    await money(page.getByTestId("order-charge"), 0);

    await testControl(context.request, "store", "models/slop/text", { action: "hold" });
    const closing = await context.newPage();
    await chatForm(closing, "slop/text", "2", "Ответ после закрытия вкладки");
    const kept = await sendChat(closing);
    await closing.close();
    await testControl(context.request, "store", "models/slop/text", { action: "release" });
    await expect.poll(async () => (await getOrder(context.request, kept.id)).status).toBe("paid");
    const reopened = await context.newPage();
    try {
      await reopened.goto("/operations");
      await shownWallet(reopened, 998.65, 0);
      await expect(rows(reopened, "order", kept.id)).toHaveCount(1);
      await expect(rows(reopened, "order", failed.id)).toHaveAttribute("data-status", "failed");
    } finally {
      await reopened.close();
    }
  } finally {
    await testControl(context.request, "store", "models/slop/text", { action: "release" });
  }
});

test("P16 · Обрыв и автоматическое истечение резерва", async ({ page }) => {
  await register(page.request);
  await fund(page.request, "1000");
  await testControl(page.request, "store", "models/slop/text", { action: "timeout" });
  const callsBefore = await modelCalls(page.request, "slop/text");
  try {
    await chatForm(page, "slop/text", "2", "Ответ с тайм-аутом");
    const started = await sendChat(page);
    await expect.poll(async () => (await getOrder(page.request, started.id)).status)
      .toBe("uncertain");

    await page.goto("/operations");
    await shownWallet(page, 998, 2, 1000);
    await orderDetails(page, started.id);
    await expect(page.getByTestId("order-status")).toContainText(/результат уточняется/i);
    await expect(page.getByTestId("order-panel")).toContainText(/срок|проверя|до\s/i);
    const before = (await history(page.request)).filter(row => row.kind === "order");
    await page.getByRole("button", { name: /Проверить (заказ|статус)/ }).click();
    await expect(page.getByTestId("order-status")).toContainText(/результат уточняется/i);

    await testControl(page.request, "store", "clock", { advance_seconds: 301 });
    await expect.poll(async () => (await getOrder(page.request, started.id)).status)
      .toBe("unconfirmed");
    await page.reload();
    await expect(page.getByTestId("order-status")).toContainText(/ответ не подтвержд[её]н/i);
    await money(page.getByTestId("order-charge"), 0);
    await page.goto("/operations");
    await shownWallet(page, 1000, 0, 1000);
    await expect(rows(page, "order", started.id)).toHaveCount(1);
    expect((await history(page.request)).filter(row => row.kind === "order")
      .map(row => row.id)).toEqual(before.map(row => row.id));
    expect(await modelCalls(page.request, "slop/text") - callsBefore).toBe(1);
  } finally {
    await testControl(page.request, "store", "clock", { reset: true });
    await testControl(page.request, "store", "models/slop/text", { action: "success" });
  }
});

async function useLiveCatalogFixture(page: Page) {
  await page.route("**/api/me", async route => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ json: { ...body, live_enabled: true, live_api_enabled: true,
      live_budget_usd: "0.5", live_available_usd: "0.25" } });
  });
  await page.route("**/api/models*", async route => {
    const modelMode = new URL(route.request().url()).searchParams.get("mode");
    if (modelMode !== "live") {
      await route.continue();
      return;
    }
    await route.fulfill({ json: {
      mode: "live", fx: { rate: "90", date: "2026-01-21", effective_date: "2026-01-21",
        source: "fixture", error: null },
      models: [{ id: "slop/live-fixture", name: "Модель QA", prompt_rub_per_million: "270",
        completion_rub_per_million: "810", spent_today_rub: "0", pricing_version: "qa-live-1" }],
      error: null,
    }});
  });
}

test("P17 · Предупреждение о реальном расходе с UI-фикстурой", async ({ page }) => {
  await register(page.request);
  await fund(page.request, "1000");
  await useLiveCatalogFixture(page);
  let blockedLiveRequests = 0;
  await page.route("**/api/chat", async route => {
    const outgoing = route.request();
    if (outgoing.method() === "POST") {
      blockedLiveRequests++;
      await route.fulfill({ status: 422, json: { detail: "Превышен лимит реального расхода, USD." } });
      return;
    }
    await route.continue();
  });
  await page.goto("/chat");
  await page.getByRole("button", { name: "OpenRouter", exact: true }).click();
  await page.getByRole("combobox", { name: "Модель" }).selectOption("slop/live-fixture");
  await page.getByRole("textbox", { name: "Сообщение", exact: true }).fill("Только локальная проверка предупреждения");
  await page.getByLabel("Лимит на запрос, ₽").fill("2");
  const dollars = page.getByLabel("Лимит реального расхода, USD");
  const preview = page.getByRole("button", { name: "К подтверждению" });
  await dollars.fill("99");
  await preview.click();
  const confirm = page.getByRole("dialog", { name: "Подтвердить платный запрос" });
  if (await confirm.isVisible()) {
    await confirm.getByRole("button", { name: "Отправить через OpenRouter" }).click();
  }
  await expect.poll(async () => {
    const invalid = await dollars.evaluate(element => (element as HTMLInputElement).matches(":invalid"));
    const visibleError = await page.getByTestId("operation-error").first().isVisible();
    return invalid || visibleError;
  }, { message: "интерфейс сообщает о завышенном USD-лимите" }).toBe(true);
  if (await confirm.isVisible()) await page.keyboard.press("Escape");
  if (!(await dollars.isVisible())) {
    await page.getByRole("button", { name: "OpenRouter", exact: true }).click();
    await page.getByRole("combobox", { name: "Модель" }).selectOption("slop/live-fixture");
  }
  await dollars.fill("0.1");
  await preview.click();
  await expect(confirm).toBeVisible();
  await expect(confirm).toContainText(/рубли в кабинете тестовые/iu);
  await expect(confirm).toContainText(/реальн[а-яё]*|спиш/iu);
  await expect(confirm).toContainText(/RUB|₽/);
  await expect(confirm).toContainText(/USD|\$/);
  await confirm.getByRole("button", { name: "Вернуться в демо" }).click();
  await expect(page.getByRole("button", { name: "Отправить", exact: true })).toBeVisible();
  expect(blockedLiveRequests).toBeLessThanOrEqual(1);
  expect((await history(page.request)).filter(row => row.kind === "order")).toHaveLength(0);
});

test("P18 · Фильтры и списание меньше копейки", async ({ page }) => {
  await register(page.request);
  const topup = await fund(page.request, "20");
  const tiny = await submitDemoOrder(page.request, "slop/tiny", "1");
  const key = await createKey(page.request, "QA канал API");
  await apiCompletion(page.request, key.secret);
  const rejected = await submitDemoOrder(page.request, "slop/race", "80");
  await expect.poll(async () => (await getOrder(page.request, tiny.id)).status).toBe("paid");

  await page.goto("/operations");
  const modelFilter = page.getByRole("combobox", { name: "Модель", exact: true });
  await modelFilter.selectOption("slop/tiny");
  await expect(rows(page, "order")).toHaveCount(1);
  await expect(rows(page, "order", tiny.id)).toContainText(/0[,.]00027/u);
  await orderDetails(page, tiny.id);
  await expect(page.getByTestId("order-panel")).toContainText(/slop\/tiny|Вход|Выход/u);
  await money(page.getByTestId("order-charge"), 0.00027);

  await page.goto("/operations");
  await modelFilter.selectOption("slop/tiny");
  await page.getByRole("button", { name: "Сбросить фильтры" }).click();
  await expect(rows(page, "order")).toHaveCount(3);
  await expect(rows(page, "order", rejected.id)).toHaveAttribute("data-status", "rejected");
  await expect(rows(page, "topup", topup.id)).toHaveCount(1);
  await expect(rows(page, "order").filter({ hasText: /\bAPI\b/i })).toHaveCount(1);
});

async function tabsTo(page: Page, target: Locator) {
  await expect(target).toBeVisible();
  for (let index = 0; index < 30; index++) {
    if (await target.evaluate(element => element === document.activeElement)) break;
    await page.keyboard.press("Tab");
  }
  await expect(target).toBeFocused();
  expect(await target.evaluate(element => element.matches(":focus-visible"))).toBe(true);
}

test("P19 · Узкий экран и навигация клавиатурой", async ({ page }) => {
  const account = credentials();
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/register");
  await tabsTo(page, page.getByLabel("Электронная почта"));
  await page.keyboard.insertText(account.email);
  await tabsTo(page, page.getByLabel("Пароль", { exact: true }));
  await secretAction("Не удалось набрать пароль тестового аккаунта", () =>
    page.keyboard.insertText(account.password));
  await tabsTo(page, page.getByRole("button", { name: "Зарегистрироваться" }));
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL("/chat");
  await shownWallet(page, 0, 0, 0);
  await tabsTo(page, page.getByRole("link", { name: "Пополнить", exact: true }));
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/topups\/new$/);
  await tabsTo(page, page.getByLabel("Сумма пополнения, ₽"));
  await page.keyboard.insertText("10");
  await expect(page.getByLabel("Сумма пополнения, ₽")).toHaveValue("10");

  await fund(page.request, "10");
  const order = await submitDemoOrder(page.request, "slop/text");
  await expect.poll(async () => (await getOrder(page.request, order.id)).status).toBe("paid");
  await page.goto("/operations");
  await shownWallet(page, 8.65, 0, 8.65);
  const details = page.getByRole("link").and(page.locator('a[href="/orders/' + order.id + '"]'));
  await tabsTo(page, details.first());
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("order-panel")).toBeVisible();
  await money(page.getByTestId("order-charge"), 1.35);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2))
    .toBe(true);
});

test("P20 · Ожидание каталога, ошибка и восстановление", async ({ page }) => {
  await register(page.request);
  let deliverError!: () => void;
  const stalled = new Promise<void>(resolve => { deliverError = resolve; });
  try {
    await page.route("**/api/models*", async route => {
      await stalled;
      await route.fulfill({
        status: 503,
        json: { detail: "Нет действующего курса для расчёта.", error: "Нет действующего курса." },
      });
    });
    await page.goto("/models", { waitUntil: "domcontentloaded" });
    const status = page.getByTestId("catalog-state");
    await expect(status).toContainText(/загруз|загруж|ожидани|получаем/i);
    deliverError();
    await expect(status).toContainText(/нет действующего курса|ошиб|не удалось/i);
    await expect(page.getByRole("link", { name: "В чат", exact: true })).toHaveCount(0);
    await page.unroute("**/api/models*");
    await page.reload();
    await expect(page.getByTestId("models-list")).toContainText("slop/text");
    await modelChatLink(page, "slop/text").click();
    await expect(page.getByRole("combobox", { name: "Модель" })).toHaveValue("slop/text");
  } finally {
    deliverError();
  }
});

test("P23 · Два независимых запроса в одной ленте", async ({ page }) => {
  await register(page.request);
  await fund(page.request, "1000");
  const messages: unknown[] = [];
  await page.route("**/api/chat", async route => {
    if (route.request().method() === "POST") messages.push(route.request().postDataJSON().messages);
    await route.continue();
  });
  await page.goto("/");
  await expect(page).toHaveURL("/chat");
  await expect(page.getByRole("heading", { name: "Напишите первое сообщение" })).toBeVisible();
  await page.getByRole("combobox", { name: "Модель" }).selectOption("slop/text");
  const composer = page.getByRole("textbox", { name: "Сообщение", exact: true });
  const firstQuestion = "Первое сообщение для проверки ленты";
  const secondQuestion = "Второе сообщение с новым вопросом";
  await composer.fill(firstQuestion);
  const first = await sendChat(page);
  const turns = page.getByTestId("chat-turn");
  await expect(turns.first().getByTestId("chat-question")).toHaveText(firstQuestion);
  await expect(turns.first().getByTestId("chat-response")).toBeVisible();
  await money(turns.first().getByTestId("chat-charge"), 1.35);
  await expect(composer).toHaveValue("");
  await composer.fill(secondQuestion);
  const second = await sendChat(page);
  await expect(turns).toHaveCount(2);
  await expect(turns.last().getByTestId("chat-question")).toHaveText(secondQuestion);
  await expect(turns.last().getByTestId("chat-response")).toBeVisible();
  await money(turns.last().getByTestId("chat-charge"), 1.35);
  await expect(turns.first().getByRole("link", { name: "Открыть расчёт" })).toHaveAttribute("href", "/orders/" + first.id);
  await expect(turns.last().getByRole("link", { name: "Открыть расчёт" })).toHaveAttribute("href", "/orders/" + second.id);
  expect(messages).toEqual([[{ role: "user", content: firstQuestion }], [{ role: "user", content: secondQuestion }]]);
  await shownWallet(page, 997.30, 0, 997.30);

  await page.reload();
  await expect(turns).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Напишите первое сообщение" })).toBeVisible();
  await page.getByRole("link", { name: "Операции", exact: true }).click();
  await expect(rows(page, "order")).toHaveCount(2);
  await expect(rows(page, "order", first.id)).toHaveAttribute("data-status", "paid");
  await expect(rows(page, "order", second.id)).toHaveAttribute("data-status", "paid");
  await shownWallet(page, 997.30, 0, 997.30);
});

test("P24 · На мобильном экране отмена live сохраняет черновик, проверка тайм-аута безопасна", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await register(page.request);
  await fund(page.request, "10");
  await useLiveCatalogFixture(page);
  let liveSubmissions = 0;
  let demoSubmissions = 0;
  await page.route("**/api/chat", async route => {
    if (route.request().method() === "POST") {
      if (route.request().postDataJSON().live) {
        liveSubmissions++;
        await route.abort();
        return;
      }
      demoSubmissions++;
    }
    await route.continue();
  });
  await testControl(page.request, "store", "models/slop/text", { action: "timeout" });
  try {
    await page.goto("/chat");
    const composer = page.getByRole("textbox", { name: "Сообщение", exact: true });
    const draft = "Сохрани этот черновик при смене режима";
    await composer.fill(draft);
    await page.getByRole("button", { name: "OpenRouter", exact: true }).click();
    await page.getByRole("combobox", { name: "Модель" }).selectOption("slop/live-fixture");
    await page.getByLabel("Лимит на запрос, ₽").fill("2");
    await page.getByLabel("Лимит реального расхода, USD").fill("0.10");
    await page.getByRole("button", { name: "К подтверждению" }).click();
    const confirm = page.getByRole("dialog", { name: "Подтвердить платный запрос" });
    await expect(confirm).toContainText("slop/live-fixture");
    await expect(confirm).toContainText("Резерв с тестового баланса");
    await expect(confirm).toContainText("OpenRouter расходует реальные средства на ключе");
    await money(confirm.locator("#confirm-rub"), 2);
    await money(confirm.locator("#confirm-usd"), 0.1);
    await confirm.getByRole("button", { name: "Вернуться в демо" }).click();
    await expect(confirm).not.toBeVisible();
    await expect(composer).toHaveValue(draft);
    expect(liveSubmissions).toBe(0);
    expect(demoSubmissions).toBe(0);

    await page.getByRole("combobox", { name: "Модель" }).selectOption("slop/text");
    const order = await sendChat(page);
    const turn = page.getByTestId("chat-turn");
    await expect(turn.getByTestId("chat-question")).toHaveText(draft);
    await expect(turn.getByTestId("chat-status")).toHaveText("Результат уточняется");
    await shownWallet(page, 8, 2, 10);
    await expect(turn.getByRole("link", { name: "Открыть расчёт" })).toHaveAttribute("href", "/orders/" + order.id);
    const readOrder = page.waitForResponse(response => response.url() === origins.store + "/api/orders/" + order.id &&
      response.request().method() === "GET");
    await turn.getByRole("button", { name: "Проверить заказ" }).click();
    expect((await readOrder).status()).toBe(200);
    await expect(page.getByText("Статус проверен", { exact: true })).toBeVisible();
    await expect(turn).toHaveCount(1);
    expect(liveSubmissions).toBe(0);
    expect(demoSubmissions).toBe(1);
    await shownWallet(page, 8, 2, 10);
    const fitsViewport = () => page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth);
    expect(await fitsViewport()).toBe(true);
    await page.setViewportSize({ width: 320, height: 812 });
    expect(await fitsViewport()).toBe(true);
  } finally {
    await testControl(page.request, "store", "models/slop/text", { action: "success" });
  }
});
