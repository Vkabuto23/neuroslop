import {
  api, byId, copyText, create, dateTime, message, openCabinet, showError, toast, writeText,
} from "./core.js";

const rows = byId("keys-list");
const state = byId("keys-state");
const createKey = byId("open-key-dialog");
const form = byId("key-form");
const formDialog = byId("key-dialog");
const secretDialog = byId("secret-dialog");
const secretDisplay = byId("key-secret");
const revokeDialog = byId("revoke-dialog");
const confirmRevoke = byId("confirm-revoke");
let revokeTarget;
let requestingKey = false;

const apiAddress = location.origin + "/v1";
const body = JSON.stringify({ model: "slop/text", messages: [{ role: "user", content: "Привет!" }] });
const example = [
  "curl " + JSON.stringify(apiAddress + "/chat/completions") + " \\",
  '  -H "Authorization: Bearer $NEUROSLOP_API_KEY" \\',
  '  -H "Content-Type: application/json" \\',
  "  --data '" + body + "'",
].join("\n");
writeText(byId("api-address"), apiAddress);
writeText(byId("api-example"), example);

async function copy(value, success) {
  if (await copyText(value)) toast(success);
  else toast("Копирование недоступно. Выделите текст вручную.");
}

byId("copy-address").addEventListener("click", () => copy(apiAddress, "Адрес скопирован"));
byId("copy-example").addEventListener("click", () => copy(example, "Запрос скопирован"));
byId("copy-key-secret").addEventListener("click", () => copy(secretDisplay.textContent, "Ключ скопирован"));
byId("close-key-secret").addEventListener("click", () => secretDialog.close());
secretDialog.addEventListener("close", () => writeText(secretDisplay, ""));

function keyRow(key) {
  const item = create("li", "key-row");
  item.dataset.testid = "key-row";
  item.dataset.id = key.id;
  item.dataset.revoked = String(!!key.revoked_at);
  const title = create("div", "key-name");
  title.append(create("strong", "", key.name), create("span", "mono key-hint", key.hint));
  const label = key.revoked_at ? "Отозван" : key.allow_live ? "Демо и OpenRouter" : "Только демо";
  const tone = key.revoked_at ? "neutral" : key.allow_live ? "pending" : "success";
  item.append(title, create("span", "status status-" + tone, label), create("span", "subtle key-date", dateTime(key.created_at)));
  if (!key.revoked_at) {
    const action = create("button", "button button-small button-quiet danger-text", "Отозвать");
    action.type = "button";
    action.addEventListener("click", () => {
      revokeTarget = key.id;
      writeText(byId("revoke-context"), "Приложения с ключом «" + key.name + "» потеряют доступ.");
      message(byId("revoke-error"), "");
      revokeDialog.showModal();
    });
    item.append(action);
  }
  return item;
}

async function refreshKeys() {
  try {
    const data = await api("/api/keys");
    const keys = data.items ?? [];
    rows.replaceChildren(...keys.map(keyRow));
    message(state, keys.length ? "" : "Ключей пока нет. Создайте первый ключ для своего приложения.");
    rows.hidden = !keys.length;
  } catch (error) {
    if (error.status !== 401) message(state, error.message);
  }
}

createKey.addEventListener("click", () => {
  form.reset();
  message(byId("key-form-error"), "");
  formDialog.showModal();
});
byId("cancel-key").addEventListener("click", () => formDialog.close());
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (requestingKey) return;
  const name = byId("key-name").value.trim();
  if (!name) {
    message(byId("key-form-error"), "Введите название ключа.");
    return;
  }
  requestingKey = true;
  const submit = form.querySelector('button[type="submit"]');
  submit.disabled = true;
  message(byId("key-form-error"), "");
  try {
    const data = { name };
    if (!byId("key-live-label").hidden) data.allow_live = byId("key-live").checked;
    const key = await api("/api/keys", { method: "POST", data });
    formDialog.close();
    if (key.key) {
      writeText(secretDisplay, key.key);
      secretDialog.showModal();
    }
    refreshKeys();
  } catch (error) {
    showError(error, byId("key-form-error"));
  } finally {
    submit.disabled = false;
    requestingKey = false;
  }
});
byId("cancel-revoke").addEventListener("click", () => revokeDialog.close());
confirmRevoke.addEventListener("click", async () => {
  if (!revokeTarget) return;
  confirmRevoke.disabled = true;
  try {
    await api("/api/keys/" + encodeURIComponent(revokeTarget), { method: "DELETE" });
    revokeDialog.close();
    toast("Ключ отозван");
    refreshKeys();
  } catch (error) {
    showError(error, byId("revoke-error"));
  } finally {
    confirmRevoke.disabled = false;
  }
});

try {
  const user = await openCabinet();
  byId("key-live-label").hidden = !user.live_api_enabled;
  createKey.disabled = false;
  await refreshKeys();
} catch (error) {
  showError(error);
}
