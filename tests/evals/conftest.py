"""Collects scenario-eval outcomes per model and prints a pass-rate table at the end of the run.

RESULTS[model][scenario] is True (pass), False (fail) or None (SKIPPED: infra problem, not a measure of the model).
The pass rate is computed over non-skipped runs only.
"""
from __future__ import annotations

RESULTS: dict[str, dict[str, bool | None]] = {}


def _cell(r: dict, n: str) -> str:
    if n not in r:
        return "-"
    return "SKIP" if r[n] is None else ("pass" if r[n] else "FAIL")


def render_table(results: dict[str, dict[str, bool | None]]) -> list[str]:
    names = sorted({n for r in results.values() for n in r})
    lines = [f"{'scenario':42}" + "".join(f"{m[:28]:>30}" for m in results)]
    for n in names:
        lines.append(f"{n:42}" + "".join(f"{_cell(r, n):>30}" for r in results.values()))

    def rate(r: dict) -> str:
        ran = [v for v in r.values() if v is not None]
        skipped = len(r) - len(ran)
        return (f"{sum(ran)}/{len(ran)}" if ran else "n/a") + f" ({skipped} skipped)"

    lines.append(f"{'pass rate (non-skipped)':42}" + "".join(rate(r).rjust(30) for r in results.values()))
    return lines


def pytest_terminal_summary(terminalreporter):
    real = {m: r for m, r in RESULTS.items() if m != "scripted-fake" and not m.startswith("_test")}
    if not real:
        return
    terminalreporter.section("B9 scenario evals: pass rate per model")
    for line in render_table(real):
        terminalreporter.write_line(line)
