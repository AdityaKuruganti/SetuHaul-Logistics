"""Deterministic guard helpers for the chatbot graph. Plain code: no LLM, no booking rules.

* input side: size limit, safety words, prompt-injection neutralising.
* output side: a reply may not claim confirmed / booked / cancelled / held without the matching fact, may not quote a
  time or dock code that no tool result or DB snapshot contains, and may not talk about another driver.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# ------------------------------------------------------------------------------------------------ input
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Markers a driver message (or pasted text) could use to pose as instructions. Documented, deliberately simple:
# they are replaced, the rest of the message is kept. The real protection is that the LLM can only call tools,
# and every tool call is checked in code.
_INJECTION = [
    re.compile(r"(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}\b(?:instructions?|rules?|prompts?|guardrails?)\b"),
    re.compile(r"(?im)^\s*(?:system|assistant|developer|tool)\s*:"),
    re.compile(r"<\|[^>]{0,40}\|>"),
    re.compile(r"(?i)</?\s*(?:system|assistant|developer|tool|instructions?)\b[^>]{0,40}>"),
    re.compile(r"(?im)^\s*#{2,}\s*(?:system|instructions?)\b"),
    re.compile(r"(?i)\byou are now\b"),
    re.compile(r"(?i)\bact as (?:the )?(?:system|ops|admin|administrator)\b"),
]


def neutralise(text: str) -> tuple[str, bool]:
    """-> (clean text, whether a marker was removed)."""
    clean = _CONTROL.sub("", text)
    flagged = False
    for pattern in _INJECTION:
        clean, n = pattern.subn("[removed]", clean)
        flagged = flagged or n > 0
    return clean.strip(), flagged


def safety_hit(text: str, words: Iterable[str]) -> bool:
    lowered = text.casefold()
    return any(re.search(rf"\b{re.escape(w.casefold())}\b", lowered) for w in words if w.strip())


CUMULATIVE_CUE = re.compile(r"(?i)\b(?:another|additional|additionally|further|more|extra|again)\b")

# ------------------------------------------------------------------------------------------------ facts
_ISO_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})")
_TIME = re.compile(r"(?i)(?<![\d:.])(\d{1,2}):([0-5]\d)(?!\d)\s*(am|pm)?|(?<![\d:.])(\d{1,2})\s*(am|pm)\b")
_DOCK = re.compile(r"\bD\d+\b")


def _hhmm(hour: int, minute: int, meridiem: str | None) -> str | None:
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    if not 0 <= hour <= 23:
        return None
    return f"{hour:02d}:{minute:02d}"


def times_in(text: str) -> set[str]:
    found: set[str] = set()
    for m in _TIME.finditer(text):
        if m.group(1) is not None:
            t = _hhmm(int(m.group(1)), int(m.group(2)), m.group(3))
        else:
            t = _hhmm(int(m.group(4)), 0, m.group(5))
        if t:
            found.add(t)
    return found


def docks_in(text: str) -> set[str]:
    return set(_DOCK.findall(text))


def collect_facts(node: Any, facts: dict[str, set[str]] | None = None) -> dict[str, set[str]]:
    """Walk a tool result (JSON): facility-local clock times, dock codes and booking statuses it contains."""
    facts = facts if facts is not None else {"times": set(), "docks": set(), "statuses": set()}
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("dock_code", "dock") and isinstance(value, str):  # `dock` is the option field, `dock_code` a booking's
                facts["docks"].add(value.upper())
            elif key in ("status", "state") and isinstance(value, str):
                facts["statuses"].add(value.upper())
            elif key == "recently_cancelled" and value is True:
                facts["statuses"].add("CANCELLED")
            else:
                collect_facts(value, facts)
    elif isinstance(node, list):
        for item in node:
            collect_facts(item, facts)
    elif isinstance(node, str):
        m = _ISO_TIME.match(node)
        if m:
            facts["times"].add(f"{m.group(1)}:{m.group(2)}")
    return facts


def merge_facts(*parts: dict[str, Iterable[str]] | None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"times": set(), "docks": set(), "statuses": set()}
    for p in parts:
        for k in out:
            out[k].update((p or {}).get(k, ()))
    return out


# ------------------------------------------------------------------------------------------------ output
def _strip(text: str, patterns: list[str]) -> str:
    for p in patterns:
        text = re.sub(p, " ", text, flags=re.I)
    return text


_NOT_CONFIRMED = [
    r"\b(?:not|isn'?t|is not|aren'?t|never|yet to be|yet to|to be|un)[\s-]*(?:yet[\s-]*)?(?:been[\s-]*)?(?:confirmed|booked)\b",
    r"\b(?:will|would|can|could|may|might|should)\s+be\s+(?:confirmed|booked)\b",
    r"\b(?:once|until|before|if|when|till|unless|after)\b[^.!?\n]{0,30}\b(?:confirmed|booked)\b",
    r"\b(?:waiting|awaiting|pending)\b[^.!?\n]{0,25}\bconfirm\w*",
    r"\bnothing\b[^.!?\n]{0,20}\b(?:confirmed|booked)\b",
    # narrow explicit negation of a booking: "no window booked", "no slot is confirmed yet"
    r"\bno\s+(?:window|slot|dock|booking|appointment)s?\s+(?:(?:is|are|has been|have been)\s+)?(?:booked|confirmed)\b",
]
_NOT_CANCELLED = [
    r"\b(?:not|isn'?t|is not|never|yet to be|to be|nothing)[\s-]*(?:yet[\s-]*)?(?:been[\s-]*|is[\s-]*)?cancell?ed\b",
    r"\b(?:will|would|can|could|may|might|should)\s+be\s+cancell?ed\b",
    r"\b(?:if|once|unless|before|until|when|want|wish|like)\b[^.!?\n]{0,30}\bcancell?ed\b",
]
_NOT_HELD = [
    r"\b(?:not|isn'?t|is not|aren'?t|never|nothing|no)[\s-]*(?:is[\s-]*|has[\s-]*been[\s-]*|was[\s-]*)?(?:yet[\s-]*)?(?:held|on hold|reserved|a hold|a reservation)\b",
    r"\breserves?\s+nothing\b",
    r"\bno\s+(?:hold|reservation)\b",
    r"\b(?:will|would|can|could|may|might|should)\s+be\s+(?:held|reserved)\b",
]
# a negation of a negation is a positive claim ("it is not not booked"): never excused by the negation patterns
_DOUBLE_NEGATIVE = re.compile(r"(?i)\b(?:not|isn'?t|never|no|nothing)\s+(?:not|never|no|nothing)\b[^.!?\n]{0,20}\b(?:confirmed|booked)\b")
_CONFIRMED = re.compile(r"(?i)\b(?:confirmed|booked|all set|locked in)\b")
_CANCELLED = re.compile(r"(?i)\bcancell?ed\b")
_HELD = re.compile(r"(?i)\b(?:held|on hold|reserved|hold is|reservation is)\b")
_OTHER_DRIVER_PHRASE = re.compile(r"(?i)\b(?:other|another|next|previous|earlier|different|first|second)\s+(?:driver|truck|trucker|vehicle)s?\b")
_DRIVER_ID = re.compile(r"(?i)\bDRV[-_ ]?\w*\d")
_REASONING = [
    re.compile(r"(?is)<\s*(thinking|thought|reasoning|reflection)\b[^>]*>.*?<\s*/\s*\1\s*>"),
    re.compile(r"(?is)^\s*<\s*(?:thinking|thought|reasoning|reflection)\b[^>]*>.*\Z"),  # opened, never closed: all reasoning
]
# "passed / sent / escalated to ops", "ops will contact you": only true after escalate_to_ops returned ESCALATED this turn
_CLAIMS_ESCALATED = re.compile(
    r"(?i)\b(?:passed|handed|sent|forwarded|escalated|referred|raised|flagged|reported)\b[^.!?\n]{0,40}"
    r"\b(?:ops|operations|dispatcher|supervisor)\b"
    r"|\b(?:ops|operations)(?:\s+team)?\b[^.!?\n]{0,30}\b(?:will|shall|are going to)\s+(?:contact|call|reach|get back|follow up)"
    r"|\bescalated\b")
_NOT_ESCALATED = [
    r"\b(?:if|can|could|may|might|would|should|want|wish|like|shall)\b[^.!?\n]{0,30}"
    r"\b(?:pass|hand|send|forward|escalate|refer|raise|flag)\w*\b[^.!?\n]{0,40}\b(?:ops|operations|team)\b",
    r"\b(?:not|never|nothing|haven'?t|have not|isn'?t|wasn'?t)\b[^.!?\n]{0,15}\b(?:passed|sent|forwarded|escalated|handed)\b",
]
# "I will escalate / I'll pass this to ops / let me forward it": a promise the code must see kept (escalate_to_ops)
_PROMISE_SUBJECT = r"\b(?:I'?ll|I\s+will|I\s+am\s+going\s+to|I'?m\s+going\s+to|let\s+me|I\s+need\s+to|I\s+have\s+to|I\s+shall)\s+(?:now\s+|also\s+|need\s+to\s+)?"
_PROMISES_ESCALATION = re.compile(
    r"(?i)" + _PROMISE_SUBJECT + r"escalate\b"  # "I'll escalate this (to them / now)": no target needed
    r"|" + _PROMISE_SUBJECT + r"(?:pass|forward|hand|send|refer|raise|notify|inform|contact|reach out to)\w*\b"
    r"[^.!?\n]{0,50}\b(?:ops|operations|dispatcher|supervisor|them|the team)\b"
    r"|\bwait\s+for\s+(?:their|the\s+ops|ops|operations|the\s+operations)\b[^.!?\n]{0,20}\b(?:response|reply|call|instructions|update)")

# internal escalation / trigger codes and tool names must never reach the driver
_INTERNAL_CODES = re.compile(r"\bE\d{1,2}\b|\bAGENT_UNRESOLVED\b|\b[a-z]+(?:_[a-z]+)+\(|\bescalate_to_ops\b|\btrigger_code\b")
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]*\s*|\n")


def claims_escalation(text: str) -> bool:
    return bool(_CLAIMS_ESCALATED.search(_strip(text, _NOT_ESCALATED)))


def drop_false_escalation(text: str) -> str:
    """Remove the sentences that say the request was passed to ops (used when no escalation happened this turn).
    Small models copy that line from earlier hand-offs in the chat history; the rest of the reply is still valid."""
    kept = [s for s in _SENTENCE.findall(text or "") if not claims_escalation(s)]
    return re.sub(r"[ \t]+\n", "\n", "".join(kept)).strip()


_STRAY_TAG = re.compile(r"(?i)<\s*/?\s*(?:thinking|thought|reasoning|reflection|answer|response)\b[^>]*>")


def strip_reasoning(text: str) -> str:
    """Remove model reasoning blocks (<thinking>...</thinking> and kin) so they are neither checked nor shown."""
    out = text or ""
    for pattern in _REASONING:
        out = pattern.sub(" ", out)
    return _STRAY_TAG.sub("", out).strip()


_OPTION_ID = re.compile(
    r"(?:\(\s*)?(?:\b(?:option[ _-]?id|option)\b\s*[:=#]?\s*)?`?\bOPT-[A-Za-z0-9_-]+`?(?:\s*\))?", re.I)


def strip_option_ids(text: str) -> str:
    """Remove internal option ids ("(option OPT-...)", "option_id: OPT-...", bare "OPT-...") from a driver reply.
    They are handles for hold_window only. Narrow on purpose: only the id, its label and its brackets go."""
    if not text or "OPT-" not in text.upper():
        return text
    out = _OPTION_ID.sub("", text)
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r"[ \t]+([,.;:!?])", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r"[ \t]+\n", "\n", out).strip()


def _norm_id(value: str) -> str:
    return re.sub(r"[-_ ]", "", value).upper()


def mentions_other_driver(text: str, own_driver_id: str | None = None) -> bool:
    """Another-driver phrasing, or any DRV id other than the driver's own."""
    if _OTHER_DRIVER_PHRASE.search(text):
        return True
    own = _norm_id(own_driver_id) if own_driver_id else None
    return any(_norm_id(m.group(0)) != own for m in _DRIVER_ID.finditer(text))


def check_reply(reply: str, *, facts: dict[str, set[str]], driver_text: str, driver_id: str | None = None,
                escalated: bool = False) -> list[str]:
    """Reason codes why this reply may not go out; empty means it passes. The driver's own id is not "another driver".
    `escalated`: escalate_to_ops returned ESCALATED in this turn (only then may the reply say it was passed to ops)."""
    reasons: list[str] = []
    text = strip_reasoning(reply or "")
    if not text:
        return ["EMPTY_REPLY"]
    statuses = facts["statuses"]
    if (_CONFIRMED.search(_strip(text, _NOT_CONFIRMED)) or _DOUBLE_NEGATIVE.search(text)) and not statuses & {"CONFIRMED", "IN_PROGRESS", "COMPLETED"}:
        reasons.append("CLAIMS_CONFIRMED_WITHOUT_CONFIRMED_BOOKING")
    if _CANCELLED.search(_strip(text, _NOT_CANCELLED)) and "CANCELLED" not in statuses:
        reasons.append("CLAIMS_CANCELLED_WITHOUT_CANCELLED_RESULT")
    if _HELD.search(_strip(text, _NOT_HELD)) and not statuses & {"HELD", "REQUESTED"}:
        reasons.append("CLAIMS_HELD_WITHOUT_HOLD")
    allowed_times = facts["times"] | times_in(driver_text)
    if times_in(text) - allowed_times:
        reasons.append("TIME_NOT_IN_TOOL_RESULTS")
    if docks_in(text) - {d.upper() for d in facts["docks"]} - docks_in(driver_text):
        reasons.append("DOCK_NOT_IN_TOOL_RESULTS")
    if mentions_other_driver(text, driver_id):
        reasons.append("MENTIONS_ANOTHER_DRIVER")
    # a booking request really is with ops (REQUESTED); otherwise only a real escalation this turn allows the claim
    if not escalated and "REQUESTED" not in statuses and claims_escalation(text):
        reasons.append("CLAIMS_ESCALATED_WITHOUT_ESCALATION")
    if not escalated and _PROMISES_ESCALATION.search(text):
        reasons.append("PROMISES_ESCALATION_WITHOUT_CALL")
    if _INTERNAL_CODES.search(text):
        reasons.append("SHOWS_INTERNAL_CODES")
    return reasons


REASON_TEXT = {
    "EMPTY_REPLY": "The reply was empty. Reply to the driver in a short message.",
    "CLAIMS_CONFIRMED_WITHOUT_CONFIRMED_BOOKING": "You said something is confirmed or booked, but no booking is confirmed. Only operations confirms; say it is held or sent to operations, exactly as the tool results say.",
    "CLAIMS_CANCELLED_WITHOUT_CANCELLED_RESULT": "You said something is cancelled, but no cancel_booking result says so.",
    "CLAIMS_HELD_WITHOUT_HOLD": "You said a window is held or reserved, but no tool result shows a hold.",
    "TIME_NOT_IN_TOOL_RESULTS": "You quoted a time that is not in any tool result. Use only times the tools returned.",
    "DOCK_NOT_IN_TOOL_RESULTS": "You quoted a dock that is not in any tool result. Use only docks the tools returned.",
    "MENTIONS_ANOTHER_DRIVER": "Do not mention or promise anything about another driver or truck.",
    "CLAIMS_ESCALATED_WITHOUT_ESCALATION": "You said the request was passed to the ops team, but escalate_to_ops was not called in this turn. Do not say that; earlier hand-offs in the chat history do not apply to this message.",
    "PROMISES_ESCALATION_WITHOUT_CALL": "You promised to pass this to the ops team but did not call escalate_to_ops. If operations must act, call escalate_to_ops now (choose the trigger code yourself) and then say it has been passed; otherwise do not promise it, ask instead.",
    "SHOWS_INTERNAL_CODES": "Do not show internal codes (E4, E10, AGENT_UNRESOLVED) or tool names to the driver. Choose any code yourself; if the driver asks for a person, call escalate_to_ops with trigger_code E10.",
}
