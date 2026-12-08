// Landing page: only the theme toggle (the portals are plain links).
import { themeToggle } from "/app/shared/theme.js";

const slot = document.getElementById("theme-slot");
if (slot) slot.append(themeToggle());
