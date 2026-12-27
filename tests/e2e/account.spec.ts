import { expect, test } from "@playwright/test";
import { apiCompletion, createKey, credentials, fund, history, register, rows, secretAction, shownWallet } from "./fixtures";
import { origins } from "./origins";

test("P01 · Регистрация и пустой кабинет", async ({ page }) => {
  const account = credentials();
  await page.goto("/register");
  await page.getByLabel("Электронная почта").fill(account.email);
  await secretAction("Не удалось ввести пароль тестового аккаунта", () =>
    page.getByLabel("Пароль", { exact: true }).fill(account.password));
  await page.getByRole("button", { name: "Зарегистрироваться" }).click();
  await expect(page).toHaveURL("/chat");
  await expect(page.getByRole("heading", { name: "Чат", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Напишите первое сообщение" })).toBeVisible();
  await shownWallet(page, 0, 0, 0);
  await page.getByRole("link", { name: "Операции", exact: true }).click();
  await expect(page).toHaveURL("/operations");
  await expect(page.getByRole("heading", { name: "История операций" })).toBeVisible();
  await shownWallet(page, 0, 0, 0);
  await expect(page.getByTestId("history-row")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Пополнить", exact: true })).toBeVisible();
  await expect(page.getByText(/операций пока нет|пока нет операций|история пуста/i)).toBeVisible();
});

test("P02 · Ошибка входа, выход и защита", async ({ page }) => {
  const account = await register(page.request);
  await page.request.post("/api/auth/logout", { headers: { Origin: origins.store } });
  await page.goto("/login");
  const email = page.getByLabel("Электронная почта");
  const password = page.getByLabel("Пароль", { exact: true });
  const signIn = page.getByRole("button", { name: "Войти", exact: true });
  await email.fill(account.email);
  await password.fill("FixtureBad!" + account.password.length);
  await signIn.click();
  const error = page.getByTestId("operation-error");
  await expect(error).toBeVisible();
  await expect(error).toContainText(/почт|парол|проверь|не удалось/i);
  await password.focus();
  await expect(password).toBeFocused();
  await secretAction("Не удалось ввести пароль тестового аккаунта", () => password.fill(account.password));
  await signIn.click();
  await expect(page).toHaveURL("/chat");
  await page.getByRole("button", { name: "Выйти", exact: true }).click();
  await expect(page).toHaveURL(/\/login/);
  await page.goto("/operations");
  await expect(page).toHaveURL(/\/login/);
  await expect(page.getByTestId("history-list")).not.toBeVisible();
});

test("P03 · Два изолированных аккаунта", async ({ browser, page }) => {
  await register(page.request);
  const a = await fund(page.request, "11.01");
  await createKey(page.request, "QA владелец Альфа");
  const other = await browser.newContext({ baseURL: origins.store });
  try {
    await register(other.request);
    const b = await fund(other.request, "22.02");
    await createKey(other.request, "QA владелец Бета");
    const pageB = await other.newPage();
    await Promise.all([page.goto("/operations"), pageB.goto("/operations")]);
    await shownWallet(page, 11.01, 0);
    await shownWallet(pageB, 22.02, 0);
    await expect(rows(page, "topup", a.id)).toBeVisible();
    await expect(rows(pageB, "topup", b.id)).toBeVisible();
    await expect(rows(pageB, "topup", a.id)).toHaveCount(0);

    await Promise.all([page.goto("/keys"), pageB.goto("/keys")]);
    await expect(page.getByText("QA владелец Альфа", { exact: true })).toBeVisible();
    await expect(pageB.getByText("QA владелец Бета", { exact: true })).toBeVisible();
    await expect(pageB.getByText("QA владелец Альфа", { exact: true })).toHaveCount(0);

    await pageB.goto("/topups/" + a.id);
    await expect(pageB.getByText("Заявка не найдена или недоступна.")).toBeVisible();
    await expect(pageB.getByTestId("payment-id")).not.toContainText(a.id);
    await pageB.goto("/topups/" + b.id);
    await expect(pageB.getByTestId("payment-status")).toContainText(/зачислен/i);
  } finally {
    await other.close();
  }
});

test("P04 · Ключ показан один раз", async ({ page }) => {
  await register(page.request);
  await page.goto("/keys");
  await page.getByRole("button", { name: "Создать ключ", exact: true }).click();
  await page.getByLabel("Название ключа").fill("QA одноразовый");
  await page.getByRole("button", { name: "Сгенерировать ключ" }).click();
  const firstView = page.getByRole("dialog", { name: "Сохраните ключ сейчас" });
  await expect.poll(() => firstView.isVisible(), { message: "одноразовое окно ключа" }).toBe(true);
  expect(await firstView.getByRole("button", { name: "Копировать ключ" }).isVisible(),
    "кнопка копирования доступна").toBe(true);
  expect(await firstView.getByTestId("key-secret").evaluate(element =>
    (element.textContent?.trim().length ?? 0) > 10), "секрет показан один раз").toBe(true);
  await firstView.getByRole("button", { name: "Закрыть", exact: true }).click();
  await expect.poll(async () => page.getByTestId("key-secret").evaluate(element =>
    element.textContent === ""), { message: "значение удалено из закрытого окна" }).toBe(true);
  await page.reload();
  await expect(page.getByText("QA одноразовый", { exact: true })).toBeVisible();
  await expect(firstView).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Копировать ключ" })).toHaveCount(0);
  await page.getByRole("button", { name: "Отозвать", exact: true }).click();
  await page.getByRole("dialog", { name: /Отозвать ключ/ })
    .getByRole("button", { name: "Подтвердить отзыв" }).click();
  const revokedRow = page.getByTestId("key-row").filter({ hasText: "QA одноразовый" });
  await expect(revokedRow).toHaveAttribute("data-revoked", "true");
  await expect(revokedRow).toContainText("Отозван");
  await expect(page.getByRole("button", { name: "Отозвать", exact: true })).toHaveCount(0);
});

test("P05 · Скопировать адрес и пример API", async ({ context, page }) => {
  await register(page.request);
  await fund(page.request, "5.00");
  const key = await createKey(page.request, "QA для cURL");
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: origins.store });
  await page.goto("/keys");
  const readClipboard = async () => await page.evaluate(() => navigator.clipboard.readText());
  await page.getByRole("button", { name: "Копировать адрес" }).click();
  await expect.poll(async () => {
    const address = await readClipboard();
    return address.startsWith(origins.store + "/v1") || address === origins.store;
  }, { message: "адрес в буфере указывает на локальный API" }).toBe(true);
  await page.getByRole("button", { name: "Копировать запрос" }).click();
  await expect.poll(async () => {
    const sample = await readClipboard();
    return sample.includes("/v1/chat/completions") && /Authorization:\s*Bearer/i.test(sample) &&
      /API_KEY|ВАШ_КЛЮЧ|YOUR[_ -]?(API[_ -]?)?KEY/i.test(sample) &&
      sample.includes("slop/text") && !sample.includes(key.secret);
  }, { message: "скопированный пример использует плейсхолдер, метод чата и демо-модель" }).toBe(true);
  const result = await apiCompletion(page.request, key.secret);
  expect(result.usage?.prompt_tokens).toBe(2000);
  expect(result.usage?.completion_tokens).toBe(1000);
  await page.goto("/operations");
  await expect(rows(page, "order")).toHaveCount(1);
  await expect(rows(page, "order")).toContainText(/\bAPI\b/i);
  await shownWallet(page, 3.65, 0);
  await expect.poll(async () => (await history(page.request))
    .filter(row => row.kind === "order").length).toBe(1);
});
