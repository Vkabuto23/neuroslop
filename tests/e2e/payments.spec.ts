import { expect, test } from "@playwright/test";
import {
  changeStoreService, composeProject, delivery, getTopup, history, xkassaPayment,
  xkassaPayments, money, readyStore, register, returnToStore, rows, secretAction, shownWallet, testControl, uiCheckout,
  uiPay, wallet,
} from "./fixtures";
import { origins } from "./origins";

test("P06 · Неверная сумма, затем быстрый повтор перехода", async ({ page }) => {
  await register(page.request);
  await page.goto("/topups/new");
  const amount = page.getByLabel("Сумма пополнения, ₽");
  const submit = page.getByRole("button", { name: "Перейти в X кассу", exact: true });
  await amount.fill("");
  await submit.click();
  const invalid = page.getByTestId("operation-error").or(page.locator("input:invalid"));
  await expect(invalid.first()).toBeVisible();
  await amount.fill("0");
  await submit.click();
  await expect(invalid.first()).toBeVisible();
  expect((await history(page.request)).filter(row => row.kind === "topup")).toHaveLength(0);

  await testControl(page.request, "xkassa", "faults", { create_delay_seconds: 0.6 });
  try {
    await amount.fill("1000");
    await submit.click({ clickCount: 2 });
    await expect(page).toHaveURL(url => url.origin === origins.xkassa &&
      /^\/checkout\/[^/]+$/.test(url.pathname));
    const operatorId = new URL(page.url()).pathname.split("/").pop()!;
    const payment = await xkassaPayment(page.request, operatorId);
    const topupId = payment.metadata.topup_id;
    expect(topupId).toBeTruthy();
    expect((await history(page.request)).filter(row => row.kind === "topup").map(row => row.id))
      .toEqual([topupId]);
    expect((await xkassaPayments(page.request)).filter(p => p.metadata.topup_id === topupId)
      .map(p => p.id)).toEqual([operatorId]);
  } finally {
    await testControl(page.request, "xkassa", "faults", { create_delay_seconds: 0 });
  }
});

test("P07 · Штатная оплата через форму и подтверждение после вебхука", async ({ page }) => {
  await register(page.request);
  await testControl(page.request, "store", "reconcile", { enabled: false });
  await testControl(page.request, "xkassa", "hooks/mode", { mode: "hold" });
  try {
    const paymentId = await uiCheckout(page, "1000");
    await uiPay(page);
    await expect(page.getByRole("link", { name: "Вернуться в Нейрослоп" })).toBeVisible();
    await expect.poll(async () => (await xkassaPayment(page.request, paymentId)).status)
      .toBe("succeeded");
    await expect.poll(async () => (await delivery(page.request, paymentId)).state).toBe("held");
    await returnToStore(page);
    await expect(page.getByText("Зачислим сумму, когда X касса подтвердит оплату.")).toBeVisible();
    await money(page.getByTestId("payment-credited"), 0, "оплата пока не зачислена");
    expect(Number((await wallet(page.request)).available_rub)).toBe(0);

    await testControl(page.request, "xkassa", "hooks/" + paymentId + "/release");
    await expect(page.getByTestId("payment-status")).toContainText(/зачислен/i, { timeout: 15_000 });
    await money(page.getByTestId("payment-credited"), 1000);
    await page.goto("/operations");
    await shownWallet(page, 1000, 0, 1000);
    await expect(rows(page, "topup")).toHaveCount(1);
    expect((await history(page.request)).filter(row => row.kind === "topup")
      .map(row => row.source)).toEqual(["webhook"]);
  } finally {
    await testControl(page.request, "xkassa", "hooks/mode", { mode: "normal" });
    await testControl(page.request, "store", "reconcile", { enabled: true });
  }
});

for (const variant of [
  { title: "отмена покупателем", type: "cancel" as const, reason: undefined },
  { title: "отказ из-за недостатка средств", type: "empty" as const, reason: "insufficient_funds" },
]) {
  test("P08 · Отмена в локальной X касса · " + variant.title, async ({ page }) => {
    await register(page.request);
    const paymentId = await uiCheckout(page, "90");
    await uiPay(page, variant.type);
    const canceled = await xkassaPayment(page.request, paymentId);
    expect(canceled.status).toBe("canceled");
    if (variant.reason) {
      expect(canceled.cancellation_details?.reason).toBe(variant.reason);
      await expect(page.getByText(/недостаточно средств на тестовой карте/i)).toBeVisible();
    }
    await returnToStore(page);
    await expect(page.getByTestId("payment-status")).toContainText(/отмен[её]н|отклон/i);
    await expect(page.getByText(variant.type === "cancel"
      ? "Платёж отменён на форме X кассы."
      : "Недостаточно средств на карте.", { exact: true })).toBeVisible();
    await money(page.getByTestId("payment-credited"), 0);
    await page.goto("/operations");
    await shownWallet(page, 0, 0, 0);
    const row = rows(page, "topup", canceled.metadata.topup_id);
    await expect(row).toHaveAttribute("data-status", "canceled");
  });
}

test("P09 · Возврат и обновление pending без новой заявки", async ({ context, page }) => {
  await register(page.request);
  const paymentId = await uiCheckout(page, "55");
  const pending = await xkassaPayment(page.request, paymentId);
  expect(pending.status).toBe("pending");
  const topupId = pending.metadata.topup_id;
  const returnUrl = pending.confirmation?.return_url ?? (origins.store + "/topups/" + topupId);
  expect(new URL(returnUrl).origin).toBe(origins.store);

  await page.close();
  const reopened = await context.newPage();
  await reopened.goto(returnUrl);
  await reopened.reload();
  await reopened.getByRole("button", { name: "Проверить статус" }).click();
  await expect(reopened).toHaveURL("/topups/" + topupId);
  await expect(reopened.getByTestId("payment-status")).toContainText(/ожида|провер/i);
  await money(reopened.getByTestId("payment-credited"), 0);
  expect((await history(context.request)).filter(row => row.kind === "topup").map(row => row.id))
    .toEqual([topupId]);
});

test("P10 · Восстановление после простоя и две поздние доставки", async ({ page }) => {
  test.skip(!composeProject, "Для физической остановки запустите qa/docker_faults.py --suite browser");
  test.setTimeout(80_000);
  await register(page.request);
  await testControl(page.request, "xkassa", "hooks/mode", { mode: "hold" });
  let stopped = false;
  try {
    const paymentId = await uiCheckout(page, "1000");
    await changeStoreService("stop");
    stopped = true;
    const healthDuringStop = await page.request.get(origins.store + "/healthz", { timeout: 800 })
      .then(resp => resp.status()).catch(() => 0);
    expect(healthDuringStop).not.toBe(200);
    await uiPay(page);
    const completed = await xkassaPayment(page.request, paymentId);
    expect(completed.status).toBe("succeeded");
    const topupId = completed.metadata.topup_id;
    expect((await delivery(page.request, paymentId)).attempts).toHaveLength(0);

    await changeStoreService("start");
    stopped = false;
    await readyStore(page.request);
    await returnToStore(page);
    await expect(page.getByText("Восстановлено сверкой", { exact: true })).toBeVisible({
      timeout: 20_000,
    });
    await money(page.getByTestId("payment-credited"), 1000);
    expect((await getTopup(page.request, topupId)).source).toBe("reconcile");
    expect((await delivery(page.request, paymentId)).attempts).toHaveLength(0);

    await testControl(page.request, "xkassa", "hooks/" + paymentId + "/repeat", { count: 2 });
    await expect.poll(async () => (await delivery(page.request, paymentId)).attempts
      .map(attempt => attempt.status_code), { timeout: 18_000 }).toEqual([200, 200]);
    await page.goto("/operations");
    await expect(rows(page, "topup")).toHaveCount(1);
    await expect(rows(page, "topup", topupId)).toContainText("Восстановлено сверкой");
    await shownWallet(page, 1000, 0, 1000);
  } finally {
    if (stopped) {
      await changeStoreService("start");
      await readyStore(page.request);
    }
    await testControl(page.request, "xkassa", "hooks/mode", { mode: "normal" });
  }
});

test("P11 · Тайм-аут при переходе к оплате", async ({ page }) => {
  await register(page.request);
  await testControl(page.request, "store", "reconcile", { enabled: false });
  await testControl(page.request, "xkassa", "faults", { create_delay_seconds: 8 });
  try {
    await page.goto("/topups/new");
    await page.getByLabel("Сумма пополнения, ₽").fill("34");
    await page.getByRole("button", { name: "Перейти в X кассу", exact: true }).click();
    await expect(page).toHaveURL(/\/topups\/(?!new)[^/]+$/, { timeout: 12_000 });
    await expect(page.getByTestId("payment-status")).toContainText(/провер|неизвест|ожида/i);
    const id = new URL(page.url()).pathname.split("/").pop()!;
    await money(page.getByTestId("payment-credited"), 0);
    expect(Number((await wallet(page.request)).available_rub)).toBe(0);
    const saved = (await xkassaPayments(page.request)).filter(p => p.metadata.topup_id === id);
    expect(saved).toHaveLength(1);
    await testControl(page.request, "xkassa", "faults", { create_delay_seconds: 0 });
    await testControl(page.request, "store", "reconcile", { enabled: true, run: true });
    const check = page.getByRole("button", { name: "Проверить статус" });
    await check.click();
    const continuePayment = page.getByRole("link", { name: "Продолжить оплату" });
    await expect(continuePayment).toHaveAttribute("href", new RegExp("/checkout/" + saved[0].id), {
      timeout: 20_000,
    });
    await continuePayment.click();
    await expect(page).toHaveURL(origins.xkassa + "/checkout/" + saved[0].id);
    expect((await xkassaPayments(page.request)).filter(p => p.metadata.topup_id === id)).toHaveLength(1);
  } finally {
    await testControl(page.request, "xkassa", "faults", { create_delay_seconds: 0 });
    await testControl(page.request, "store", "reconcile", { enabled: true });
  }
});

test("P21 · Отдельный шлюз, чек и подтверждение после возврата", async ({ page }) => {
  await register(page.request);
  await testControl(page.request, "store", "reconcile", { enabled: false });
  await testControl(page.request, "xkassa", "hooks/mode", { mode: "hold" });
  try {
    await page.goto("/chat");
    await page.getByRole("link", { name: "Пополнить", exact: true }).click();
    await page.getByLabel("Сумма пополнения, ₽").fill("1000");
    await page.getByRole("button", { name: "Перейти в X кассу", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Оплатить пополнение" })).toBeVisible();
    const topupId = await page.getByTestId("checkout-topup-id").innerText();
    const paymentId = await page.getByTestId("checkout-payment-id").innerText();
    const topup = await getTopup(page.request, topupId);
    const payment = await xkassaPayment(page.request, paymentId);
    expect(topup.provider_id).toBe(paymentId);
    expect(payment.metadata.topup_id).toBe(topup.id);
    expect(topup.confirmation_url).toBe(payment.confirmation?.confirmation_url);
    expect(topup.confirmation_url).toBe(origins.xkassa + "/checkout/" + payment.id);
    expect(origins.xkassa).not.toBe(origins.store);
    await expect(page).toHaveURL(topup.confirmation_url!);

    await uiPay(page);
    await expect(page).toHaveURL(topup.confirmation_url!);
    await expect(page.getByRole("heading", { name: "Оплата прошла" })).toBeVisible();
    const returnUrl = origins.store + "/topups/" + topup.id;
    await expect(page.getByRole("link", { name: "Вернуться в Нейрослоп" })).toHaveAttribute("href", returnUrl);
    await returnToStore(page);
    await expect(page).toHaveURL(returnUrl);
    await money(page.getByTestId("payment-credited"), 0);
    await expect.poll(async () => (await delivery(page.request, payment.id)).state).toBe("held");
    expect(Number((await wallet(page.request)).available_rub)).toBe(0);

    await testControl(page.request, "xkassa", "hooks/" + payment.id + "/release");
    await expect(page.getByTestId("payment-status")).toContainText(/зачислен/i, { timeout: 15_000 });
    await testControl(page.request, "xkassa", "hooks/" + payment.id + "/repeat", { count: 2 });
    await expect.poll(async () => (await delivery(page.request, payment.id)).attempts
      .map(attempt => attempt.status_code), { timeout: 18_000 }).toEqual([200, 200, 200]);
    await page.getByRole("link", { name: "Операции", exact: true }).click();
    await expect(rows(page, "topup")).toHaveCount(1);
    await expect(rows(page, "topup", topup.id)).toBeVisible();
    await shownWallet(page, 1000, 0, 1000);
  } finally {
    await testControl(page.request, "xkassa", "hooks/mode", { mode: "normal" });
    await testControl(page.request, "store", "reconcile", { enabled: true });
  }
});

test("P22 · Кнопка браузера «Назад» сохраняет тот же платёж", async ({ page }) => {
  const account = await register(page.request);
  const paymentId = await uiCheckout(page, "150");
  const payment = await xkassaPayment(page.request, paymentId);
  const topupId = payment.metadata.topup_id;
  const checkoutUrl = page.url();
  await page.goBack();
  await expect(page).toHaveURL(origins.store + "/topups/" + topupId);
  const resume = page.getByRole("link", { name: "Продолжить оплату" });
  await expect(resume).toHaveAttribute("href", checkoutUrl);
  await money(page.getByTestId("payment-credited"), 0);
  await resume.click();
  await expect(page).toHaveURL(checkoutUrl);
  await expect(page.getByTestId("checkout-payment-id")).toHaveText(paymentId);
  await uiPay(page, "cancel");
  await page.request.post("/api/auth/logout", { headers: { Origin: origins.store } });
  await page.getByRole("link", { name: "Вернуться в Нейрослоп" }).click();
  await expect(page).toHaveURL(url => url.origin === origins.store && url.pathname === "/login" &&
    url.searchParams.get("next") === "/topups/" + topupId);
  await page.getByLabel("Электронная почта").fill(account.email);
  await secretAction("Не удалось ввести пароль тестового аккаунта", () =>
    page.getByLabel("Пароль", { exact: true }).fill(account.password));
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(origins.store + "/topups/" + topupId);
  await expect(page.getByTestId("payment-status")).toContainText(/отмен[её]н/i);
  expect((await xkassaPayments(page.request)).filter(p => p.metadata.topup_id === topupId)
    .map(p => p.id)).toEqual([paymentId]);
  expect((await history(page.request)).filter(row => row.kind === "topup").map(row => row.id))
    .toEqual([topupId]);
  expect(Number((await wallet(page.request)).available_rub)).toBe(0);
});
