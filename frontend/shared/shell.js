// Shared app shell for the ops console and the traces screens: sidebar (brand, nav groups, user chip, theme, sign out)
// and an optional top bar (section eyebrow, live chip, facility-local clock). Text only goes in through h().
import { h } from "/app/shared/dom.js";
import { themeToggle } from "/app/shared/theme.js";

const initials = (name) => {
  const parts = String(name || "?").trim().split(/[\s._-]+/).filter(Boolean);
  return ((parts[0] || "?")[0] + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase();
};

/**
 * Sidebar nodes.
 *   tag: small context tag ("OPS" / "LEAD"); groups: [{eyebrow?, label?, items: [{key, label, href, icon}]}];
 *   active: the key of the current item; who: "name · ROLE" text (kept in data-testid=who); name: for the avatar;
 *   onLogout: click handler for Sign out.
 */
export function buildSidebar({ tag, groups, active, who, name, onLogout, navLabel }) {
  const nav = h("nav", { "aria-label": navLabel || "Console sections" },
    ...groups.map((g) => h("div", { class: "nav-group" },
      g.eyebrow ? h("div", { class: "eyebrow nav-eyebrow" }, g.eyebrow) : null,
      ...g.items.map((n) => h("a", { href: n.href, class: "nav-link" + (n.key === active ? " active" : ""), title: n.label,
        "data-testid": "nav-" + n.key, "aria-current": n.key === active ? "page" : null },
      h("span", { class: "ico ico-" + (n.icon || "board"), "aria-hidden": "true" }), h("span", { class: "label" }, n.label))))));
  const out = h("button", { type: "button", class: "secondary", "data-testid": "logout", title: "Sign out" },
    h("span", { class: "ico ico-logout", "aria-hidden": "true" }), h("span", { class: "label" }, "Sign out"));
  out.addEventListener("click", onLogout);
  return [
    h("a", { class: "brand", href: "/app/", "aria-label": "SetuHaul home" },
      h("span", { class: "logo-mark", "aria-hidden": "true" }, "S"), h("span", { class: "wordmark" }, "SetuHaul"),
      tag ? h("span", { class: "ctx-tag" }, tag) : null),
    nav,
    h("div", { class: "side-foot" },
      h("div", { class: "user-chip" }, h("span", { class: "avatar", "aria-hidden": "true" }, initials(name)),
        h("span", { class: "who", "data-testid": "who" }, who)),
      themeToggle(), out),
  ];
}

/** Top bar placed before `main` inside the content column: section eyebrow, live chip (shown once polling starts), clock. */
export function mountTopbar(main, { eyebrow, tz }) {
  if (!main || !main.parentElement || document.querySelector(".topbar")) return null;
  const clock = h("span", { class: "clock", "data-testid": "clock", title: "Facility time" });
  const bar = h("div", { class: "topbar" }, h("span", { class: "eyebrow" }, eyebrow || ""), h("span", { class: "spacer" }),
    h("span", { class: "live-chip" }, "Live"), clock);
  const tick = () => {
    let zone;
    try { zone = typeof tz === "function" ? tz() : tz; } catch { zone = undefined; }
    try {
      clock.textContent = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: zone || undefined }).format(new Date());
    } catch { clock.textContent = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date()); }
  };
  tick();
  setInterval(tick, 15000);
  main.parentElement.insertBefore(bar, main);
  return bar;
}
