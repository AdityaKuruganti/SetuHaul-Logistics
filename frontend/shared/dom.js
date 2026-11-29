// Safe DOM builder. Text only ever goes in through text nodes; there is no HTML-string path.
// h(tag, attrs, ...children): attrs is a plain object or null.
//   class, id, name, type, for, placeholder, title, role, href (only /app/..., #..., ?...), aria-*, data-*,
//   value / text, boolean attributes (disabled, checked, required, hidden, selected),
//   style as an object (set through the CSSOM, which the CSP allows), on: {event: fn} or onclick: fn (functions only).
const PLAIN = new Set(["class", "id", "name", "type", "for", "placeholder", "title", "role", "autocomplete", "autocapitalize",
  "spellcheck", "maxlength", "rows", "colspan", "min", "max", "step", "lang", "scope", "inputmode", "datetime"]);
const BOOL = new Set(["disabled", "checked", "required", "hidden", "selected", "autofocus", "open"]);
const SAFE_HREF = /^(\/app\/[A-Za-z0-9_\-./?=&%#]*|#[\w-]*|\?[\w\-=&%.]*)$/;
const BAD_TAGS = new Set(["script", "iframe", "object", "embed", "style", "link", "meta", "base"]);

export function h(tag, attrs, ...children) {
  if (typeof tag !== "string" || !/^[a-z][a-z0-9-]*$/.test(tag)) throw new Error(`bad tag: ${tag}`);
  if (BAD_TAGS.has(tag)) throw new Error(`tag not allowed: ${tag}`);
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs || {})) {
    if (val === null || val === undefined || val === false) continue;
    const lower = key.toLowerCase();
    if (lower === "innerhtml" || lower === "outerhtml") throw new Error(`attribute not allowed: ${key}`);
    if (lower === "on") {
      for (const [ev, fn] of Object.entries(val)) {
        if (typeof fn !== "function") throw new Error(`handler for ${ev} must be a function`);
        node.addEventListener(ev, fn);
      }
    } else if (lower.startsWith("on")) {
      if (typeof val !== "function") throw new Error(`string event handler not allowed: ${key}`);
      node.addEventListener(lower.slice(2), val);
    } else if (lower === "style") {
      if (typeof val !== "object") throw new Error("style must be an object (CSSOM only)");
      for (const [p, v] of Object.entries(val)) node.style.setProperty(p, String(v));
    } else if (lower === "href") {
      const href = String(val);
      if (!SAFE_HREF.test(href)) throw new Error(`href not allowed: ${href}`);
      node.setAttribute("href", href);
    } else if (lower === "text") {
      node.textContent = String(val);
    } else if (lower === "value") {
      node.value = String(val);
    } else if (BOOL.has(lower)) {
      node.setAttribute(lower, "");
    } else if (PLAIN.has(lower) || lower.startsWith("aria-") || lower.startsWith("data-")) {
      node.setAttribute(lower, String(val));
    } else {
      throw new Error(`attribute not allowed: ${key}`);
    }
  }
  append(node, children);
  return node;
}

function append(node, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false || child === true) continue;
    if (Array.isArray(child)) append(node, child);
    else if (child instanceof Node) node.append(child);
    else node.append(document.createTextNode(String(child)));
  }
}

export function clear(node, ...children) {
  node.replaceChildren();
  append(node, children);
  return node;
}
