"""~60 s sub-test with the DEFAULT portal lookup limit (10/min per IP): the limiter must answer 429, never 5xx.
Run against a stack started with TRACKING_LOOKUP_RATE_PER_MIN=10 (see README). Writes docs/loadtest/results/ratelimit.json.
  python -m scripts.loadtest.ratelimit_probe --ctx docs/loadtest/results/ctx-A.json"""
import argparse
import collections
import json
import time

import httpx

from scripts.loadtest.common import RESULTS, Ctx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ctx", default=str(RESULTS / "ctx-A.json"))
    ap.add_argument("--seconds", type=int, default=60)
    a = ap.parse_args()
    ctx = Ctx.load(a.ctx)
    tid = ctx.orders[0].tracking_id
    c = httpx.Client(base_url=ctx.api_url + "/api/v1", timeout=15)
    codes, lat, t0 = collections.Counter(), [], time.time()
    first429 = None
    n = 0
    while time.time() - t0 < a.seconds:
        t = time.perf_counter()
        r = c.post("/portal/track", json={"tracking_id": tid})
        lat.append((time.perf_counter() - t) * 1000)
        codes[r.status_code] += 1
        n += 1
        if r.status_code == 429 and first429 is None:
            first429 = n
        time.sleep(1.5)  # 40 lookups in 60 s from one IP against a limit of 10/min
    lat.sort()
    out = {"seconds": a.seconds, "requests": n, "status_counts": dict(codes), "first_429_at_request": first429,
           "p50_ms": round(lat[len(lat) // 2], 1), "max_ms": round(lat[-1], 1),
           "five_xx": sum(v for k, v in codes.items() if k >= 500),
           "last_429_body_ok": r.status_code == 429 and "TOO_MANY" in r.text}
    (RESULTS / "ratelimit.json").write_text(json.dumps(out, indent=1))
    print(out)


if __name__ == "__main__":
    main()
