# SetuHaul "Orbit" UI: design spec

A visual redesign only. Every screen keeps its data, actions, API calls, roles, `data-testid` hooks, ARIA and test-asserted
text. Nothing about booking, capacity or permissions changes.

Look: **mission control**. Dark-first glass panels over a deep-space background with a soft aurora, cyan-to-violet
accents, glowing status chips, crisp numbers. A "Daylight" light theme is one click away.

## 1. Hard constraints

- **CSP** (docker/Caddyfile): `style-src 'self'`, `script-src 'self'`, `img-src 'self' data:`, default `'self'`.
  - No inline `<style>` or `style="..."` in HTML, no inline `<script>`, no CDN, no web fonts from other hosts.
  - Inline styles set through the CSSOM from JS (`h(..., {style: {...}})`) are fine (the timeline already does this).
  - Icons: SVG files in `frontend/shared/icons/` (24×24, `stroke="currentColor"`, 1.75 stroke, round caps), shown with
    CSS `mask-image: url(/app/shared/icons/<name>.svg)` on an element with `background: currentColor`.
    `h()` cannot create SVG elements; do not add an innerHTML path.
- **Keep** every `data-testid`, `data-*` hook, element type the tests locate (`tr[data-shipment]`, `summary`,
  `tr[data-step]`, `option`, `main img`, …), `aria-*`, `role`, and the visible wording tests assert.
- **Touch targets** stay ≥ 44 px. Keyboard focus is always visible. Text contrast ≥ WCAG AA (4.5:1 body, 3:1 large).
- `prefers-reduced-motion: reduce` turns off every animation and transition.
- No new runtime dependencies in `frontend/` (no build step, no npm). Plain ES modules and CSS.
- Do not touch `src/setuhaul/web/` (legacy Jinja UI, not deployed) or `SetuHaul_Data_Package/`.

## 2. Tokens (`frontend/shared/base.css`, `:root` = dark default; `[data-theme=light]` overrides)

| Token | Dark (default) | Light "Daylight" | Use |
|---|---|---|---|
| `--bg-0` | `#05070D` | `#F3F6FB` | page |
| `--bg-1` | `#0A0F1C` | `#FFFFFF` | solid panels, inputs base |
| `--surface` | `rgba(17,24,39,.58)` | `rgba(255,255,255,.72)` | glass panels |
| `--surface-2` | `rgba(30,41,59,.55)` | `rgba(241,245,249,.9)` | raised / hover |
| `--stroke` | `rgba(148,163,184,.14)` | `rgba(15,23,42,.10)` | hairlines |
| `--stroke-2` | `rgba(148,163,184,.28)` | `rgba(15,23,42,.18)` | inputs, emphasis |
| `--text` | `#E6EDF7` | `#0B1220` | body |
| `--text-2` | `#9AA8BC` | `#475569` | secondary |
| `--text-3` | `#64748B` | `#64748B` | hints, eyebrow |
| `--cyan` | `#22D3EE` | `#0891B2` | brand, focus, links |
| `--indigo` | `#6366F1` | `#4F46E5` | gradient mid |
| `--violet` | `#A78BFA` | `#7C3AED` | gradient end, completed |
| `--mint` | `#34D399` | `#059669` | ok, in progress |
| `--amber` | `#FBBF24` | `#B45309` | warn, held, estimated |
| `--orange` | `#FB923C` | `#C2410C` | requested |
| `--rose` | `#FB7185` | `#E11D48` | error, safety, unfit |
| `--grad-brand` | `linear-gradient(135deg,#22D3EE 0%,#6366F1 55%,#A78BFA 100%)` | same, darker stops `#0891B2,#4F46E5,#7C3AED` | primary buttons, active nav bar, KPI numbers |
| `--radius` / `--radius-sm` / `--radius-lg` | `14px` / `10px` / `20px` | same | |
| `--blur` | `blur(16px) saturate(140%)` | same | glass |
| `--glow` | `0 0 0 1px rgba(34,211,238,.35),0 0 24px rgba(34,211,238,.22)` | `0 0 0 1px rgba(8,145,178,.35),0 6px 20px rgba(8,145,178,.15)` | focus, active, hover |
| `--shadow` | `0 10px 30px rgba(0,0,0,.35)` | `0 8px 24px rgba(15,23,42,.08)` | panels |

Keep the **existing variable names** the JS and old rules use, mapped onto the new palette, so nothing breaks:
`--bg --fg --muted --card --line --brand --ok --warn --err` and the booking states
`--free --held --requested --confirmed --progress --done --blocked`.

Booking-state colours (timeline, legend, pills): free = `--surface-2`; held = amber; requested = orange, dashed
border; confirmed = cyan→indigo gradient; in progress = mint; completed (unloaded) = violet; blocked = slate hatch;
unfit = rose outline glow.

**Background** (body, fixed): two radial aurora glows (cyan top-left, violet top-right, ~12% alpha) plus a faint 40 px
grid (`linear-gradient` lines at ~3% alpha) faded out with a radial mask. Light theme: same, at half strength.

**Type**: `"Inter","Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,Roboto,sans-serif`; IDs, plates,
times and money in mono `"JetBrains Mono","Cascadia Code",ui-monospace,Consolas,monospace` with `tabular-nums`.
Headings weight 650, letter-spacing −0.01em. **Eyebrow** labels (`.eyebrow`, table headers, KPI labels): .72rem,
uppercase, letter-spacing .12em, `--text-3`.

**Theme switch**: `frontend/shared/theme.js` sets `document.documentElement.dataset.theme` from
`localStorage["sh-theme"]` (`dark` default) and exposes a toggle button builder. Load it first in every page's `<head>`
(`<script type="module" src="/app/shared/theme.js">`); the dark default means no flash for most users.

## 3. Components (classes in base.css)

| Component | Spec |
|---|---|
| `.card` (glass panel) | `--surface` + `backdrop-filter: var(--blur)`, 1 px `--stroke`, `--radius`, `--shadow`, inset top highlight `inset 0 1px 0 rgba(255,255,255,.04)`, padding 16–20 px. `.card.flag`: rose stroke + rose glow. |
| Buttons | Primary (`button`, `.btn`, `.primary`): `--grad-brand`, white text, weight 600, hover lifts 1 px + glow. `.secondary`: glass, `--stroke-2`, hover cyan stroke. `.danger`: rose gradient. `.keep`: mint tint. `.big`: full width 56 px. Disabled: 45% opacity, no glow. |
| Inputs, selects, textareas | `--bg-1` at 70%, `--stroke-2`, `--radius-sm`; focus: cyan border + `--glow`. Labels as eyebrow text above. |
| `.pill` (status chip) | Rounded, .75rem, 600; tinted background (accent at ~14%), accent text, 6 px dot `::before` in currentColor. `.ok` mint, `.warn` amber, `.err` rose, default slate. HIGH/CRITICAL priority: amber / rose with soft glow. |
| Tables | No outer border; sticky header row in eyebrow style on `--surface-2`; rows separated by `--stroke` hairlines; hover row tint `rgba(34,211,238,.05)`; numbers right-aligned tabular mono where they are numbers; `tr.errrow` rose tint. Wrap wide tables in `.scroll` with a thin scrollbar. |
| Flash toast | Glass, top-centre, 4 px left accent (mint / rose), icon, slide-down 180 ms; still click-to-dismiss; keep `data-testid=flash`, `data-ok`. |
| `.banner` | Rose glass with a pulsing dot. |
| KPI tiles (`.tiles`, `.kpi`) | Glass tiles; eyebrow label; value 1.9rem weight 700 in `--grad-brand` gradient text; optional small delta line in `--text-2`. |
| Legend | Chips with a 10 px colour square. |
| Timeline | Dark track (`--surface-2`), slots as subtle segments, bars rounded 8 px with state fills and a soft glow; sticky dock labels; hour ruler in mono; a cyan "now" line with glow when the day shown is today. |
| Waterfall / hbar | Track `--surface-2`; fills are gradients by category: app cyan, db amber, llm mint, tool violet, wait slate. |
| `details/summary` | Summary as a row with a rotating chevron icon. |
| Scrollbars | Thin, `--stroke-2` thumb. |
| Motion | Panels fade-up 180 ms (stagger ≤ 3 items), live dot pulse 2 s, hover transitions 150 ms. None with reduced motion. |

## 4. Shell (ops console + traces; one shared builder `frontend/shared/shell.js`)

- **Sidebar** (248 px, glass, full height): logo mark (CSS gradient rounded-square with a white "S" glyph or an icon) +
  "SetuHaul" wordmark + small context tag ("OPS" / "LEAD"); nav items with icon + label; active item = glass highlight +
  3 px `--grad-brand` bar on the left + glow; `aria-current="page"` kept. Lead-only links (Traces, Costs, Prices) in a
  second group headed by an eyebrow "Insights".
- **Sidebar foot**: user chip (initials avatar in a gradient ring, name, role badge; keeps `data-testid=who` with the
  same text `name · ROLE`), theme toggle, Sign out (keeps `data-testid=logout`).
- **Top bar** (inside the content column): eyebrow with the section, `h1` page title, right side a live chip
  ("● Live" pulsing mint while polling is on) and the facility-local clock (mono). Keep the existing `h1` text.
- **Responsive**: ≥ 1200 px full sidebar; 900–1199 px icon rail (72 px, labels as tooltips via `title`); < 900 px the
  sidebar becomes a top bar with a horizontally scrolling nav row. Nav links keep `data-testid=nav-<key>`.
- Page HTML: `<body class="app">` → `<aside id="top" class="sidebar">` (keep id `top` so `$("#top")` still works) +
  `<div class="content"><main id="main">`. `#toast` stays.

## 5. Screens

| Screen | Treatment |
|---|---|
| Landing `index.html` | Full-height hero on the aurora: logo mark, "SetuHaul" in large gradient text, tagline "Every dock. Every truck. One live view.", four glass portal cards (icon, title, one line, arrow) with hover glow; keep `data-testid=link-*`. |
| Login | Split screen: left hero (headline, three feature lines with icons, faint animated aurora); right glass sign-in card. Same fields and test ids. Mobile: card only. |
| Board | KPI strip computed client-side from the rows already loaded (e.g. Orders · Booking needed · Booked · Flags) — no new API. Filters in a glass toolbar. Table: shipment id mono, status chips, priority chips, actions cell intact. |
| Approvals | Each item a glass card with a 3 px left accent by kind (booking needed = cyan, requested = orange); option chips; buttons on the right. |
| Dock timeline | Section 3 timeline; legend chips; facility/date toolbar. |
| Gate and docks | Kanban columns Expected / In yard / At dock / Leaving, each with a coloured top line and a count badge; truck cards with the plate in a mono "number plate" chip; alerts as a banner. |
| Escalations | Cards with a severity accent (E5 safety = rose, pulsing dot), age shown mono, actions aligned right. |
| Shipment page | Hero header: shipment id large mono, status / priority chips, key facts in a KV grid; panels (booking, handover, tracking, facility, chat, delete) as glass cards in a responsive 2-column grid. |
| Suggest slot / slot picker | Options as selectable glass cards (selected = cyan glow). |
| Traces list / request / chat run / order | Tables per section 3; waterfall gradient bars; graph path as connected chips. |
| Costs / order cost / prices | KPI tiles for totals; hbar gradient fills; "estimated" pill amber outline. |
| Track portal (customers) | Centered hero: logo, "Track your order", large tracking-id input with glow and a gradient button. Journey as a vertical timeline: done = mint check node, current = cyan pulsing node, upcoming = hollow node; confirmed window in a big mono "boarding pass" card. Keep every test id. |
| Driver chat (Gradio, phone-first) | Dark theme via a Gradio theme + CSS: aurora background, header with logo + "Driver" + online dot; sign-in as a glass card; booking card as a glass "ticket" (dock and window in big mono); driver bubbles right with `--grad-brand`, assistant bubbles left glass with the sender label as an eyebrow; quick actions as pill chips; sticky composer with a round gradient send button. Handlers, outputs and their order unchanged. |

## 6. Work split (files each agent owns; no one edits another's files)

| Agent | Owns |
|---|---|
| A: design system + shell | `frontend/shared/base.css` (rewrite), `frontend/shared/theme.js`, `frontend/shared/shell.js`, `frontend/shared/icons/*`, nav/header code in `frontend/ops/core.js` and `frontend/traces/lib.js` (header only), the `<head>`/layout skeleton of every `frontend/**/*.html`, `frontend/index.html`, `frontend/login.html`, `frontend/ops/login.js` (visual only), `tests/frontend/test_ui_screenshots.py` |
| B: ops screens | `frontend/ops/*.js` except `core.js` header and `login.js`; `frontend/ops/ops.css` |
| C: traces and costs | `frontend/traces/*.js` except the header in `lib.js`; new `frontend/traces/traces.css` |
| D: consumer | `driver_app/` (styling only), then `frontend/track/*` + new `frontend/track/track.css` |

## 7. Verification (each agent, for its area)

1. `pytest -m browser tests/frontend -q` green (needs `TEST_DATABASE_URL`, see below), plus `pytest tests/test_driver_app*.py`
   style tests for the driver app if present. Never run `tests/test_one_command.py`.
2. Screenshots with `UI_SHOTS=<dir> pytest -m browser tests/frontend/test_ui_screenshots.py`: every screen, dark and
   light, 1440×900 and 390×844 (phone). Look at them; fix overflow, clipping, contrast.
3. No CSP violations in the browser console (the harness serves the production CSP).

`TEST_DATABASE_URL=postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul_b48guard_test`
