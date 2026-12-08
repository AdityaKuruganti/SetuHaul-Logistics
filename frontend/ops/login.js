// Ops sign-in. Uses its own fetch (not the shared wrapper): a wrong password is a 401 here and must show a message,
// not bounce back to this same page. Messages come from the public /config map.
import { h, clear } from "/app/shared/dom.js";
import { getConfig } from "/app/shared/config.js";
import { themeToggle } from "/app/shared/theme.js";

const main = document.getElementById("main");
const params = new URLSearchParams(location.search);

function safeNext() {
  const next = params.get("next") || "";
  // only a same-origin /app/ path, never a protocol-relative or external URL
  return /^\/app\/[A-Za-z0-9_\-./?=&%]*$/.test(next) && !next.startsWith("//") && !/\/login(\.html)?($|\?)/.test(next)
    ? next : "/app/ops/board.html";
}

function newId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

const user = h("input", { name: "username", autocomplete: "username", required: true, "data-testid": "login-username" });
const pass = h("input", { name: "password", type: "password", autocomplete: "current-password", required: true, "data-testid": "login-password" });
const submit = h("button", { class: "big", type: "submit", "data-testid": "login-submit" }, "Sign in");
const box = h("div");
const form = h("form", { class: "login card" },
  h("span", { class: "logo-mark", "aria-hidden": "true" }, "S"),
  h("h1", null, "Sign in"), h("p", { class: "sub" }, "Ops console for SetuHaul staff."), box,
  h("label", null, "Username", user), h("label", null, "Password", pass), submit);
main.append(h("div", { class: "theme-float" }, themeToggle()), form);

function fail(text) {
  clear(box, h("div", { class: "flash err", role: "alert", "data-testid": "flash" }, text));
}

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  submit.disabled = true;
  try {
    const cfg = await getConfig();
    const res = await fetch("/api/v1/auth/login", {
      method: "POST", credentials: "include", cache: "no-store",
      headers: { "Content-Type": "application/json", Accept: "application/json, application/problem+json",
        "X-Request-ID": newId() },
      body: JSON.stringify({ username: user.value, password: pass.value }),
    });
    if (res.ok) {
      location.assign(safeNext());
      return;
    }
    let body = null;
    try { body = await res.json(); } catch { /* not JSON */ }
    const d = body && body.detail;
    const code = (body && body.outcome) || (d && d.outcome) || "";
    fail((cfg.messages && cfg.messages[code]) || (res.status === 429 ? "Too many failed attempts. Wait a while and try again." : "Sign-in failed. Check your details and try again."));
  } catch {
    fail("Could not reach the server. Try again.");
  } finally {
    submit.disabled = false;
  }
});
