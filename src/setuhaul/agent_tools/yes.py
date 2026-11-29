"""Explicit-YES check for the cancel flow. Strict on purpose: code decides, never the LLM.

The whole driver message, after trimming whitespace and trailing punctuation (. ! , ; : and the ellipsis), must equal
one of `settings.explicit_yes_tokens` (case-insensitive, inner whitespace collapsed). "ok", "sure", "y", "yes but wait",
"okay yes?" are all False. A question mark is NOT stripped: "yes?" is not an answer.
"""
from __future__ import annotations

import re

from setuhaul.config import Settings, get_settings

_TRAILING = " \t\r\n.!,;:…"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().rstrip(_TRAILING).strip()).casefold()


def is_explicit_yes(text: str | None, settings: Settings | None = None) -> bool:
    if not isinstance(text, str):
        return False
    tokens = {_norm(t) for t in (settings or get_settings()).explicit_yes_tokens}
    tokens.discard("")
    candidate = _norm(text)
    return bool(candidate) and candidate in tokens
