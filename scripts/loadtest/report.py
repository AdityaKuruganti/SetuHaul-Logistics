"""Build docs/loadtest/setuhaul-load-test-report.md from every run dir under docs/loadtest/results/.

Per run dir: requests.jsonl, events.jsonl, resources.jsonl, integrity.json, ctx-<label>.json (all optional; missing
data renders as "n/a"). Regenerate with:  python -m scripts.loadtest.report [results_root]
No message text, personal data or secrets are copied: only counts, timings, status codes, ids-free summaries.
"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = ROOT / "docs" / "loadtest" / "results"
REPORT = ROOT / "docs" / "loadtest" / "setuhaul-load-test-report.md"

FUNNEL = ["delay_reported", "options_shown", "held", "requested", "confirmed", "gate_in", "gate_out"]
MAIN_KINDS = ["driver.signin", "driver.turn", "portal.signin", "portal.poll", "portal.cross_probe", "ops.list_approvals", "ops.approve"]
SAFE_TAGS = ("kind", "code", "check", "status", "where", "step", "reason_code")


# ------------------------------------------------------------------ maths
def percentile(sorted_vals: list[float], p: float) -> float | None:
    """Linear-interpolation percentile (p in 0..100) of an already sorted list; None when empty."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo))


def classify(kind: str, status) -> str:
    """ok | 4xx | expected_4xx | 5xx | timeout | error. Expected refusals: cross-customer probes and ops race losers."""
    if isinstance(status, str) and status.strip().isdigit():
        status = int(status)
    if isinstance(status, bool) or not isinstance(status, int):
        return "timeout" if "time" in str(status).lower() else "error"
    if 200 <= status < 400:
        return "ok"
    if status >= 500:
        return "5xx"
    if 400 <= status < 500:
        if kind == "portal.cross_probe" or (kind == "ops.approve" and status in (409, 410, 412, 422)):
            return "expected_4xx"
        return "4xx"
    return "error"


def _ts(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue  # a half-written last line
            if isinstance(d, dict):
                rows.append(d)
    return rows


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ per-run analysis
def kind_stats(reqs: list[dict]) -> dict[str, dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in reqs:
        by[str(r.get("kind", "?"))].append(r)
    out = {}
    for kind, rows in by.items():
        cls = Counter(classify(kind, r.get("status")) for r in rows)
        codes = Counter(str(r.get("status")) for r in rows if classify(kind, r.get("status")) in ("4xx", "expected_4xx"))
        ms = sorted(float(r["ms"]) for r in rows if isinstance(r.get("ms"), (int, float)))
        ts = [t for t in (_ts(r.get("t")) for r in rows) if t]
        span = (max(ts) - min(ts)).total_seconds() if len(ts) > 1 else 0.0
        out[kind] = {"count": len(rows), "ok": cls["ok"], "expected_4xx": cls["expected_4xx"], "4xx": cls["4xx"], "codes_4xx": dict(codes),
                     "5xx": cls["5xx"], "timeouts": cls["timeout"], "errors": cls["error"],
                     "p50": percentile(ms, 50), "p90": percentile(ms, 90), "p95": percentile(ms, 95), "p99": percentile(ms, 99),
                     "max": ms[-1] if ms else None, "rps": (len(rows) / span) if span > 0 else None}
    return out


def funnel(events: list[dict]) -> dict:
    """Per order: first time of each milestone step. Returns {step: {reached, median_s, p90_s}} measured from delay_reported."""
    first: dict[str, dict[str, datetime]] = defaultdict(dict)
    for e in events:
        if e.get("event") != "milestone":
            continue
        sid, step, t = e.get("shipment_id"), (e.get("step") or "").lower(), _ts(e.get("t"))
        if sid and step and t and step not in first[sid]:
            first[sid][step] = t
    orders = len(first)
    out = {"orders": orders, "steps": {}}
    for step in FUNNEL:
        secs = []
        reached = 0
        for steps in first.values():
            if step in steps:
                reached += 1
                if "delay_reported" in steps:
                    secs.append(max(0.0, (steps[step] - steps["delay_reported"]).total_seconds()))
        secs.sort()
        out["steps"][step] = {"reached": reached, "median_s": percentile(secs, 50), "p90_s": percentile(secs, 90)}
    out["_first"] = first
    return out


def portal_lag(events: list[dict], first: dict) -> list[float]:
    """Seconds from `confirmed` milestone to the portal first showing it (portal_seen events)."""
    seen: dict[str, datetime] = {}
    for e in events:
        if e.get("event") == "portal_seen":
            sid, t = e.get("shipment_id"), _ts(e.get("t"))
            if sid and t and sid not in seen:
                seen[sid] = t
    lags = []
    for sid, t in seen.items():
        c = first.get(sid, {}).get("confirmed")
        if c:
            lags.append(max(0.0, (t - c).total_seconds()))
    return sorted(lags)


def resources(rows: list[dict]) -> dict:
    cpu: dict[str, float] = {}
    mem: dict[str, float] = {}
    pg = {"total": 0, "active": 0, "idle_in_tx": 0, "waiting_lock": 0}
    waits = 0
    for s in rows:
        for c in s.get("containers") or []:
            n = str(c.get("name", "?"))
            cpu[n] = max(cpu.get(n, 0.0), float(c.get("cpu_pct") or 0))
            mem[n] = max(mem.get(n, 0.0), float(c.get("mem_mb") or 0))
        for k in pg:
            pg[k] = max(pg[k], int((s.get("pg") or {}).get(k) or 0))
        waits = max(waits, len(s.get("lock_waits") or []))
    return {"samples": len(rows), "cpu": cpu, "mem": mem, "pg": pg, "peak_lock_wait_rows": waits}


def analyse(run_dir: Path) -> dict:
    ctxf = sorted(run_dir.glob("ctx-*.json"))
    ctx = read_json(ctxf[0]) if ctxf else {}
    integ = read_json(run_dir / "integrity.json")
    reqs = read_jsonl(run_dir / "requests.jsonl")
    events = read_jsonl(run_dir / "events.jsonl")
    label = ctx.get("run_label") or integ.get("label") or (ctxf[0].stem.split("-", 1)[1] if ctxf else run_dir.name[-1:].upper())
    ts = [t for t in (_ts(r.get("t")) for r in reqs) if t]
    dur = (max(ts) - min(ts)).total_seconds() if len(ts) > 1 else 0.0
    f = funnel(events)
    stats = kind_stats(reqs)
    unexpected = sum(s["5xx"] + s["timeouts"] + s["errors"] + s["4xx"] for s in stats.values())
    return {"dir": run_dir.name, "label": str(label), "ctx": ctx, "integrity": integ, "stats": stats, "n": len(reqs), "duration_s": dur,
            "five_xx": sum(s["5xx"] for s in stats.values()), "unexpected": unexpected,
            "funnel": f, "lag": portal_lag(events, f["_first"]), "events": events, "res": resources(read_jsonl(run_dir / "resources.jsonl"))}


def load_runs(root: Path) -> list[dict]:
    runs = []
    if root.exists():
        for d in sorted(p for p in root.iterdir() if p.is_dir() and (p / "requests.jsonl").exists()):
            runs.append(analyse(d))
    # keep the newest dir per label (A, B), sorted by label
    best: dict[str, dict] = {}
    for r in runs:
        best[r["label"]] = r
    return [best[k] for k in sorted(best)]


# ------------------------------------------------------------------ rendering
def _f(v, nd=0, suffix="") -> str:
    return "n/a" if v is None else (f"{v:,.{nd}f}{suffix}")


def _dur(s) -> str:
    if s is None:
        return "n/a"
    return f"{s:,.1f}s" if s < 120 else f"{s / 60:,.1f}min"


def _table(head: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def _integ_cost(r: dict):
    c = (((r["integrity"].get("checks") or {}).get("metering_and_traces") or {}).get("cost")) or {}
    return c


def _cost_str(r: dict) -> str:
    c = _integ_cost(r)
    if not c:
        return "n/a"
    cur = c.get("currency") or ""
    est = " (est.)" if c.get("is_estimate") else ""
    return f"{c.get('total', 0):.4f} {cur}{est}".strip()


def diagram() -> str:
    return """```mermaid
flowchart LR
  D["100 drivers<br/>(chat turns)"] --> API
  C["100 customers<br/>(portal sign-in + polls)"] --> WEB
  O["2 ops users<br/>(approve, gate stages)"] --> WEB
  WEB["web :8200"] --> API["api :8201"]
  API --> CH["driver chat<br/>(LangGraph)"]
  CH --> LLM["LLM<br/>A: stand-in / B: OpenRouter"]
  API --> PG[("PostgreSQL<br/>setuhaul_load_test")]
  CH --> PG
```"""


def headline(runs: list[dict]) -> str:
    def col(fn):
        return [fn(r) for r in runs]
    rows = []

    def row(name, fn):
        rows.append([name, *col(fn)])

    row("Duration", lambda r: _dur(r["duration_s"]))
    row("Requests", lambda r: f"{r['n']:,}")
    row("Success % (no 5xx, timeout, error or unexpected 4xx)", lambda r: _f(100 * (1 - r["unexpected"] / r["n"]), 2, "%") if r["n"] else "n/a")
    row("5xx", lambda r: r["five_xx"])
    row("Requests per second", lambda r: _f(r["n"] / r["duration_s"], 1) if r["duration_s"] else "n/a")
    for k in MAIN_KINDS:
        row(f"`{k}` p50 / p95 (ms)", lambda r, k=k: (f"{_f(r['stats'][k]['p50'])} / {_f(r['stats'][k]['p95'])}" if k in r["stats"] else "n/a"))
    row("Orders reaching confirmed", lambda r: f"{r['funnel']['steps']['confirmed']['reached']} / {r['funnel']['orders']}" if r["funnel"]["orders"] else "n/a")
    row("Integrity", lambda r: (r["integrity"].get("overall") or "n/a").upper())
    row("LLM cost", _cost_str)
    return _table(["", *[f"Run {r['label']}" for r in runs]], rows)


def kind_table(r: dict) -> str:
    rows = []
    for k in sorted(r["stats"], key=lambda x: (x not in MAIN_KINDS, x)):
        s = r["stats"][k]
        codes = ", ".join(f"{c}:{n}" for c, n in sorted(s["codes_4xx"].items())) or "-"
        rows.append([f"`{k}`", s["count"], s["ok"], f"{s['4xx'] + s['expected_4xx']} ({codes})", s["5xx"], s["timeouts"] + s["errors"],
                     _f(s["p50"]), _f(s["p90"]), _f(s["p95"]), _f(s["p99"]), _f(s["max"]), _f(s["rps"], 2)])
    return _table(["kind", "count", "ok", "4xx (by code)", "5xx", "timeouts/errors", "p50 ms", "p90 ms", "p95 ms", "p99 ms", "max ms", "rps"], rows)


def funnel_table(r: dict) -> str:
    f = r["funnel"]
    if not f["orders"]:
        return "_No milestone events recorded._"
    rows = []
    for step in FUNNEL:
        s = f["steps"][step]
        pct = f"{100 * s['reached'] / f['orders']:.0f}%"
        rows.append([f"`{step}`", f"{s['reached']} / {f['orders']} ({pct})", "-" if step == "delay_reported" else _dur(s["median_s"]) if s["median_s"] is not None else "n/a",
                     "-" if step == "delay_reported" else _dur(s["p90_s"]) if s["p90_s"] is not None else "n/a"])
    return _table(["step (time since delay_reported)", "orders reached", "median", "p90"], rows)


def concurrency(r: dict) -> str:
    appr = r["stats"].get("ops.approve")
    lines = []
    if appr:
        won = appr["ok"]
        lost = appr["expected_4xx"] + appr["4xx"]
        losers = ", ".join(f"HTTP {c} x{n}" for c, n in sorted(appr["codes_4xx"].items())) or "none"
        lines.append(f"- Ops approvals: **{won} won**, **{lost} lost** the race; losers received: {losers}. 5xx: {appr['5xx']}.")
    else:
        lines.append("- Ops approvals: no `ops.approve` requests recorded.")
    races = Counter(str(e.get("outcome") or e.get("result")) for e in r["events"] if "race" in str(e.get("event", "")))
    if races:
        lines.append("- Race events: " + ", ".join(f"{k} x{v}" for k, v in sorted(races.items())))
    checks = r["integrity"].get("checks") or {}
    cont = (checks.get("double_booking") or {}).get("counts", {}).get("contested_slots")
    lines.append(f"- Contested windows (slots claimed by more than one shipment): {_f(cont)}.")
    dbl = (checks.get("double_booking") or {}).get("counts", {}).get("slots_with_multiple_active_claims")
    lines.append(f"- Slots left with more than one active claim: {_f(dbl)} (must be 0).")
    res = r["res"]
    if res["samples"]:
        pg = res["pg"]
        lines.append(f"- Database peaks: {pg['total']} connections, {pg['active']} active, {pg['idle_in_tx']} idle in transaction, "
                     f"{pg['waiting_lock']} waiting on locks (max {res['peak_lock_wait_rows']} ungranted lock rows at once); {res['samples']} samples.")
        cpu = ", ".join(f"{n} {v:.0f}%" for n, v in sorted(res["cpu"].items(), key=lambda x: -x[1])[:6]) or "n/a"
        mem = ", ".join(f"{n} {v:.0f} MB" for n, v in sorted(res["mem"].items(), key=lambda x: -x[1])[:6]) or "n/a"
        lines.append(f"- Peak CPU: {cpu}.")
        lines.append(f"- Peak memory: {mem}.")
    else:
        lines.append("- No resource samples recorded.")
    return "\n".join(lines)


def portal_section(r: dict) -> str:
    st = r["stats"]
    poll = st.get("portal.poll")
    probe = st.get("portal.cross_probe")
    lines = []
    lines.append(f"- Poll latency: p50 {_f(poll['p50'])} ms, p95 {_f(poll['p95'])} ms over {poll['count']:,} polls." if poll else "- No portal polls recorded.")
    lag = r["lag"]
    lines.append(f"- Confirmed to visible lag: median {_dur(percentile(lag, 50))}, p90 {_dur(percentile(lag, 90))} ({len(lag)} orders seen)." if lag
                 else "- Confirmed to visible lag: no `portal_seen` events.")
    if probe:
        refused = probe["expected_4xx"] + probe["4xx"]
        leaked = probe["ok"]
        lines.append(f"- Cross-customer probes refused: **{refused} / {probe['count']}**" + (f"; **{leaked} LEAKED (2xx)**" if leaked else "") + ".")
    else:
        lines.append("- No cross-customer probes recorded.")
    viol = sum(1 for e in r["events"] if e.get("event") == "violation")
    lines.append(f"- Violations recorded by the actors: **{viol}**.")
    return "\n".join(lines)


def integrity_section(r: dict) -> str:
    integ = r["integrity"]
    if not integ:
        return "_No integrity.json for this run._"
    rows = []
    for name, c in (integ.get("checks") or {}).items():
        counts = ", ".join(f"{k}={v}" for k, v in (c.get("counts") or {}).items())
        ids = sum(len(v) for v in (c.get("offenders") or {}).values())
        rows.append([f"`{name}`", c.get("status", "?").upper(), c.get("summary", ""), counts, ids or "-"])
    return _table(["check", "result", "meaning", "counts", "offender ids"], rows)


def issues(runs: list[dict]) -> str:
    lines = []
    for r in runs:
        c: Counter = Counter()
        for e in r["events"]:
            if e.get("event") in ("server_error", "violation", "monitor_error"):
                tags = ", ".join(f"{k}={str(e[k])[:40]}" for k in SAFE_TAGS if k in e)
                c[(e["event"], tags)] += 1
        for (ev, tags), n in c.most_common(12):
            lines.append(f"- Run {r['label']}: `{ev}` x{n}" + (f" ({tags})" if tags else ""))
        for name, ch in (r["integrity"].get("checks") or {}).items():
            if ch.get("status") in ("fail", "warn"):
                lines.append(f"- Run {r['label']}: integrity `{name}` {ch['status'].upper()}: {ch.get('summary')}")
        s5 = [(k, s["5xx"]) for k, s in r["stats"].items() if s["5xx"]]
        if s5:
            lines.append(f"- Run {r['label']}: 5xx by kind: " + ", ".join(f"`{k}` x{n}" for k, n in s5))
    return "\n".join(lines) if lines else "- None recorded automatically."


def render(runs: list[dict]) -> str:
    out = ["# SetuHaul load test report", "",
           f"_Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} from `docs/loadtest/results/`. "
           "Run A uses a stand-in LLM, Run B a real OpenRouter model. Counts only: no message text or personal data._", ""]
    out += ["## Who talks to what", "", diagram(), ""]
    if not runs:
        return "\n".join(out + ["_No runs found yet._", ""])
    meta = []
    for r in runs:
        c = r["ctx"]
        ll = (_integ_cost(r).get("models") or [])
        meta.append(f"- Run {r['label']}: {len(c.get('orders') or [])} orders, {len(c.get('ops_users') or [])} ops users, "
                    f"started {str(c.get('started_at', 'n/a'))[:19]}, LLM models seen in metering: {', '.join(ll) or 'n/a'}.")
    out += ["## Headline", "", headline(runs), "",
            "Success % counts a request as good unless it is a 5xx, a timeout, a transport error or an unexpected 4xx. "
            "Cross-customer probe refusals and ops race-loser replies (409/410/412/422) are expected 4xx.", "", *meta, ""]
    for r in runs:
        out += [f"## Run {r['label']}", "", "### Latency by kind", "", kind_table(r), "",
                "### Turnaround per order (funnel)", "", funnel_table(r), "",
                "### Concurrency", "", concurrency(r), "",
                "### Customer portal", "", portal_section(r), "",
                "### Integrity", "", integrity_section(r), ""]
        c = _integ_cost(r)
        if c:
            out += [f"LLM cost: {_cost_str(r)}; tokens in {_f(c.get('tokens_in'))}, out {_f(c.get('tokens_out'))}; "
                    f"unpriced usage rows {c.get('unpriced_rows', 0)}. Summed from `usage_events` x `price_book`.", ""]
        esc = ((r["integrity"].get("checks") or {}).get("escalations") or {}).get("by_trigger")
        if esc is not None:
            out += ["Escalations by trigger: " + (", ".join(f"{k} x{v}" for k, v in sorted(esc.items())) or "none") + ".", ""]
    out += ["## Issues found", "", "Auto-listed from events, 5xx counts and integrity results:", "", issues(runs), "",
            "## Lead notes and recommendations", "",
            "<!-- LEAD: fill in. Findings, root causes, fixes, what to change before real traffic. -->", "",
            "_Not yet filled in._", ""]
    return "\n".join(out)


def build(results_root: Path = DEFAULT_RESULTS, report_path: Path | None = None) -> Path:
    results_root = Path(results_root)
    path = Path(report_path) if report_path else (REPORT if results_root.resolve() == DEFAULT_RESULTS.resolve() else results_root.parent / "setuhaul-load-test-report.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = render(load_runs(results_root))
    # keep lead-written notes across regenerations
    if path.exists():
        old = path.read_text(encoding="utf-8")
        marker = "## Lead notes and recommendations"
        if marker in old and "_Not yet filled in._" not in old.split(marker, 1)[1]:
            text = text.split(marker, 1)[0] + marker + old.split(marker, 1)[1]
    path.write_text(text, encoding="utf-8")
    return path


if __name__ == "__main__":
    print(build(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_RESULTS))
