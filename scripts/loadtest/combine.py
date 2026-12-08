"""Merge the driver phase (A2) and the ops phase (A3) of one order set into one funnel + ops stats.
  python -m scripts.loadtest.combine docs/loadtest/results/A2-* docs/loadtest/results/A3-*  -> results/combined-A2-A3.json"""
import json
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


def rows(p):
    return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]


def ts(s):
    return datetime.fromisoformat(s)


def pct(v, p):
    v = sorted(v)
    return round(v[min(len(v) - 1, int(p / 100 * len(v)))], 1) if v else None


def main(a2, a3):
    ev2, ev3 = rows(Path(a2) / "events.jsonl"), rows(Path(a3) / "events.jsonl")
    rq3 = rows(Path(a3) / "requests.jsonl")
    first = defaultdict(dict)
    for e in ev2 + ev3:
        if e.get("event") == "milestone" and e.get("shipment_id"):
            first[e["shipment_id"]].setdefault((e.get("step") or "").lower(), ts(e["t"]))
    steps = ["delay_reported", "options_shown", "held", "requested", "confirmed", "send_to_dock", "dock_in", "unload_start", "unload_end", "gate_in", "gate_out"]
    out = {"orders": len(first), "funnel": {}}
    ops_start = min(ts(e["t"]) for e in ev3 if e["event"] == "ops_start")
    for s in steps:
        reached = [d for d in first.values() if s in d]
        secs = [(d[s] - d["delay_reported"]).total_seconds() for d in reached if "delay_reported" in d]
        out["funnel"][s] = {"reached": len(reached), "median_s_from_delay": pct(secs, 50), "p90_s": pct(secs, 90)}
    # ops service time: ops phase start -> confirmed; and request-to-confirm excluding the gap between phases
    conf = [(d["confirmed"] - ops_start).total_seconds() for d in first.values() if "confirmed" in d]
    out["ops_phase_confirm_after_ops_start_s"] = {"n": len(conf), "p50": pct(conf, 50), "p90": pct(conf, 90), "max": pct(conf, 100)}
    st = defaultdict(list)
    for d in first.values():
        if "gate_in" in d and "gate_out" in d:
            st["gate_in_to_gate_out_s"].append((d["gate_out"] - d["gate_in"]).total_seconds())
        if "confirmed" in d and "gate_in" in d:
            st["confirmed_to_gate_in_s"].append((d["gate_in"] - d["confirmed"]).total_seconds())
    out["stage_durations"] = {k: {"n": len(v), "p50": pct(v, 50), "p90": pct(v, 90)} for k, v in st.items()}
    kinds = defaultdict(list)
    codes = Counter()
    for r in rq3:
        if r["kind"].startswith("ops."):
            kinds[r["kind"]].append(r["ms"])
            codes[(r["kind"], str(r["status"]), r.get("code") or "")] += 1
    out["ops_requests"] = {k: {"n": len(v), "p50": pct(v, 50), "p90": pct(v, 90), "p95": pct(v, 95), "p99": pct(v, 99), "max": pct(v, 100)} for k, v in sorted(kinds.items())}
    out["ops_status_codes"] = {f"{k[0]} {k[1]} {k[2]}".strip(): v for k, v in sorted(codes.items())}
    (Path(a3).parent / "combined-A2-A3.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
