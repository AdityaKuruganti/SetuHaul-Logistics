"""Markdown table: run before the fixes vs after (A vs AF, B vs BF).
  python -m scripts.loadtest.before_after  [--meter A=n/a AF=0 B=30 BF=0]   (metering failures come from the api log)"""
import glob
import sys
from pathlib import Path

from scripts.loadtest import report

R = Path(__file__).resolve().parents[2] / "docs" / "loadtest" / "results"


def run(label):
    d = sorted(glob.glob(str(R / f"{label}-*")))
    return report.analyse(Path(d[-1])) if d else None


def f(v, nd=0):
    return "n/a" if v is None else f"{v:,.{nd}f}"


def s(r, kind, key):
    st = (r["stats"] or {}).get(kind)
    return st.get(key) if st else None


def pair(st, kind):
    if not st or kind not in (st or {}):
        return "n/a"
    k = st[kind]
    return f"{f(k['p50'] / 1000, 1)} / {f(k['p95'] / 1000, 1)} s"


def main(meter):
    cols = [("A", "A (before)"), ("AF", "A-fixed"), ("B", "B (before)"), ("BF", "B-fixed")]
    runs = {l: run(l) for l, _ in cols}
    steps = ["options_shown", "held", "requested", "confirmed", "gate_in", "gate_out"]
    rows = []

    def add(name, fn):
        rows.append([name] + [fn(runs[l], l) if runs[l] else "n/a" for l, _ in cols])
    add("Driver turn p50 / p95", lambda r, l: pair(r["stats"], "driver.turn"))
    add("5xx (all requests)", lambda r, l: f(r["five_xx"]))
    add("Driver turns: timeouts / 5xx", lambda r, l: f"{f(s(r, 'driver.turn', 'timeouts'))} / {f(s(r, 'driver.turn', '5xx'))}")
    add("Approvals read p50 / p95", lambda r, l: pair(r["stats"], "ops.list_approvals"))
    add("Approvals reads timed out", lambda r, l: f"{f((s(r, 'ops.list_approvals', 'timeouts') or 0) + (s(r, 'ops.list_approvals', 'errors') or 0))} of {f(s(r, 'ops.list_approvals', 'count'))}" if s(r, 'ops.list_approvals', 'count') else "n/a")
    add("Portal poll p50 / p95", lambda r, l: pair(r["stats"], "portal.poll"))
    add("Portal polls timed out", lambda r, l: f"{f((s(r, 'portal.poll', 'timeouts') or 0) + (s(r, 'portal.poll', 'errors') or 0))} of {f(s(r, 'portal.poll', 'count'))}")
    for st in steps:
        add(f"Orders reaching `{st}`", lambda r, l, st=st: f((r["funnel"]["steps"].get(st) or {}).get("reached")) + " / 100")
    add("Holds expired unrequested", lambda r, l: f((((r["integrity"].get("checks") or {}).get("holds_resolved") or {}).get("counts") or {}).get("expired")))
    add("Usage metering failures (api log)", lambda r, l: meter.get(l, "n/a"))
    add("Peak DB connections (idle in tx)", lambda r, l: f"{(r['res'].get('pg') or {}).get('total', 'n/a')} ({(r['res'].get('pg') or {}).get('idle_in_tx', 'n/a')})")
    add("Peak api CPU", lambda r, l: f"{f((r['res'].get('cpu') or {}).get('loadstk-api-1'))}%")
    add("Integrity", lambda r, l: (r["integrity"].get("overall") or "n/a").upper())
    out = ["| | " + " | ".join(n for _, n in cols) + " |", "|---|" + "---|" * len(cols)]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


if __name__ == "__main__":
    meter = dict(a.split("=") for a in sys.argv[1:])
    print(main(meter))
