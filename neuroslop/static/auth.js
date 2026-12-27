import { api, byId, message, page, urlParams } from "./core.js";

const form = byId("auth-form");
const notice = byId("auth-error");
const submit = form.querySelector('button[type="submit"]');
const registering = page === "register";
const next = urlParams.get("next");

function destination() {
  if (next) {
    try {
      const url = new URL(next, location.origin);
      if (url.origin === location.origin && /^\/(?:operations|models|chat|keys|topups\/[^/]+|orders\/[^/]+)$/.test(url.pathname)) {
        return url.pathname + url.search;
      }
    } catch {
      // Invalid return paths fall back to the main chat.
    }
  }
  return "/chat";
}

if (next) {
  const switchLink = byId("auth-switch-link");
  switchLink.search = new URLSearchParams({ next: destination() });
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  const email = byId("auth-email").value.trim();
  const password = byId("auth-password").value;
  message(notice, "");
  submit.disabled = true;
  submit.textContent = registering ? "Создаём аккаунт…" : "Входим…";
  try {
    await api("/api/auth/" + page, { method: "POST", data: { email, password } });
    form.reset();
    location.replace(destination());
  } catch (error) {
    if (!registering && (error.status === 400 || error.status === 401 || error.status === 403)) {
      message(notice, "Проверьте электронную почту и пароль.");
    } else {
      message(notice, error.message);
    }
    submit.disabled = false;
    submit.textContent = registering ? "Зарегистрироваться" : "Войти";
  }
});
