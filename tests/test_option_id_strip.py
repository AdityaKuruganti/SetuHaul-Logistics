"""strip_option_ids: internal option ids never reach a driver; other text is untouched."""
import pytest

from setuhaul.agent.guards import strip_option_ids

ID = "OPT-WyJGQUMtSkFJLTAxIiwiX0-_9"


@pytest.mark.parametrize("raw,want", [
    (f"16:00 - 17:45 today (option {ID}) then more", "16:00 - 17:45 today then more"),
    (f"Dock D1 ({ID}).", "Dock D1."),
    (f"Dock D1 option_id: {ID} today", "Dock D1 today"),
    (f"Dock D1 (option_id: {ID}) today", "Dock D1 today"),
    (f"Dock D1 option {ID}, today", "Dock D1, today"),
    (f"Dock D1 {ID} today", "Dock D1 today"),
    (f"1. D1 (option {ID})\n2. D2 (option OPT-abc_DEF-1)\n3. D3 OPT-zz9", "1. D1\n2. D2\n3. D3"),
])
def test_ids_and_wrappers_are_removed(raw, want):
    assert strip_option_ids(raw) == want


@pytest.mark.parametrize("raw", [
    "Your window is held, not confirmed (dock D1, 16:00 - 17:45).",
    "You have an option to wait. Which option do you prefer?",
    "",
])
def test_text_without_ids_is_unchanged(raw):
    assert strip_option_ids(raw) == raw
