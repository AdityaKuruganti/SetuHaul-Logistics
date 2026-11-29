"""B16 R6 + R5 (static half): the front end renders only through the DOM API. No database, no browser needed.

Scans `frontend/` for banned APIs, inline script and handlers, external URLs and stray "confirmed" wording.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
JS = sorted(FRONTEND.rglob("*.js"))
HTML = sorted(FRONTEND.rglob("*.html"))
CSS = sorted(FRONTEND.rglob("*.css"))

BANNED_JS = {
    "innerHTML": r"\.innerHTML\b|\binnerHTML\s*=",
    "outerHTML": r"\bouterHTML\b",
    "insertAdjacentHTML": r"\binsertAdjacentHTML\b",
    "document.write": r"\bdocument\s*\.\s*write(ln)?\s*\(",
    "eval": r"(?<![\w.])eval\s*\(",
    "new Function": r"\bnew\s+Function\b|(?<![\w.])Function\s*\(",
    "string timer": r"\bset(Timeout|Interval)\s*\(\s*([\"'`]|[\w.]+\s*\+)",
    "srcdoc / javascript: url": r"\bsrcdoc\b|javascript\s*:",
    "DOMParser / createContextualFragment": r"\bcreateContextualFragment\b|\bDOMParser\b",
}
EXTERNAL_URL = re.compile(r"""(?:src|href|action|url\()\s*=?\s*["']?\s*(?:https?:)?//(?!www\.w3\.org/)""", re.I)
INLINE_HANDLER = re.compile(r"""<[^>]+\son[a-z]+\s*=""", re.I)
INLINE_SCRIPT = re.compile(r"<script\b(?![^>]*\bsrc=)[^>]*>\s*\S", re.I)
INLINE_STYLE = re.compile(r"""<style\b|<[^>]+\sstyle\s*=""", re.I)


def strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)(^|[^:\"'])//[^\n]*", r"\1", src)


@pytest.mark.parametrize("path", JS, ids=lambda p: str(p.relative_to(FRONTEND)))
def test_js_uses_no_banned_api(path):
    code = strip_comments(path.read_text(encoding="utf-8"))
    for name, pattern in BANNED_JS.items():
        assert not re.search(pattern, code), f"{path.relative_to(FRONTEND)} uses banned API: {name}"


@pytest.mark.parametrize("path", HTML, ids=lambda p: str(p.relative_to(FRONTEND)))
def test_html_has_no_inline_script_handler_style_or_external_url(path):
    page = path.read_text(encoding="utf-8")
    rel = path.relative_to(FRONTEND)
    assert not INLINE_SCRIPT.search(page), f"{rel}: inline <script> (CSP script-src 'self')"
    assert not INLINE_HANDLER.search(page), f"{rel}: inline event handler"
    assert not INLINE_STYLE.search(page), f"{rel}: inline <style> or style= (CSP style-src 'self')"
    assert not EXTERNAL_URL.search(page), f"{rel}: external URL"


@pytest.mark.parametrize("path", CSS + JS, ids=lambda p: str(p.relative_to(FRONTEND)))
def test_no_external_urls_in_css_or_js(path):
    code = strip_comments(path.read_text(encoding="utf-8"))
    assert not re.search(r"""(?:https?:)?//(?!www\.w3\.org/)[a-z0-9.-]+\.[a-z]{2,}""", code, re.I), \
        f"{path.relative_to(FRONTEND)} mentions an external host"


def test_confirmed_wording_only_in_status_js():
    """R5: only shared/js/status.js may produce a 'confirmed' word in the driver, customer and shared code."""
    offenders = []
    for sub in ("driver", "track", "shared"):
        for path in (FRONTEND / sub).rglob("*.js") if (FRONTEND / sub).exists() else []:
            if path.name == "status.js" and path.parent.name == "js" and path.parent.parent.name == "shared":
                continue
            for n, line in enumerate(strip_comments(path.read_text(encoding="utf-8")).splitlines(), 1):
                if re.search(r"""["'`][^"'`]*confirm(ed)?[^"'`]*["'`]""", line, re.I):
                    offenders.append(f"{path.relative_to(FRONTEND)}:{n}")
    assert not offenders, f"'confirmed' string literal outside shared/js/status.js: {offenders}"


def test_customer_tracking_id_is_never_persisted():
    """R3 (static half): the tracking id lives in a JS variable only."""
    bad = []
    for path in (FRONTEND / "track").rglob("*.js") if (FRONTEND / "track").exists() else []:
        code = strip_comments(path.read_text(encoding="utf-8"))
        if re.search(r"\b(localStorage|sessionStorage|indexedDB|history\s*\.\s*(push|replace)State|document\s*\.\s*cookie)\b", code):
            bad.append(str(path.relative_to(FRONTEND)))
    assert not bad, f"track pages use persistent storage or history: {bad}"


def test_every_html_page_loads_scripts_as_modules_from_same_origin():
    for path in HTML:
        for m in re.finditer(r"<script\b([^>]*)>", path.read_text(encoding="utf-8"), re.I):
            attrs = m.group(1)
            src = re.search(r"""src=["']([^"']+)["']""", attrs)
            assert src, f"{path.relative_to(FRONTEND)}: script without src"
            assert not re.match(r"(https?:)?//", src.group(1)), f"{path.relative_to(FRONTEND)}: external script"
            assert 'type="module"' in attrs or "type='module'" in attrs, f"{path.relative_to(FRONTEND)}: not a module"
