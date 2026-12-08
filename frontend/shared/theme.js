// Theme switch: dark is the default; the choice is kept in localStorage["sh-theme"]. Loaded first in every page's <head>.
import { h } from "/app/shared/dom.js";

const KEY = "sh-theme";

export function currentTheme() {
  try { return localStorage.getItem(KEY) === "light" ? "light" : "dark"; } catch { return "dark"; }
}

export function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
}

applyTheme(currentTheme());

/** A button that flips the theme. `compact` hides the text label (the icon stays; the name stays in aria-label). */
export function themeToggle() {
  const icon = h("span", { class: "ico", "aria-hidden": "true" });
  const text = h("span", { class: "label" });
  const btn = h("button", { type: "button", class: "secondary theme-toggle", "data-testid": "theme-toggle" }, icon, text);
  const paint = () => {
    const dark = currentTheme() === "dark";
    icon.className = "ico " + (dark ? "ico-sun" : "ico-moon");
    text.textContent = dark ? "Light theme" : "Dark theme";
    const name = dark ? "Switch to the light theme" : "Switch to the dark theme";
    btn.setAttribute("aria-label", name);
    btn.title = name;
  };
  btn.addEventListener("click", () => {
    const next = currentTheme() === "dark" ? "light" : "dark";
    try { localStorage.setItem(KEY, next); } catch { /* storage unavailable: the choice lasts for this page only */ }
    applyTheme(next);
    paint();
  });
  paint();
  return btn;
}
