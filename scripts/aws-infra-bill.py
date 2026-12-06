#!/usr/bin/env python3
"""Send the real AWS bill to SetuHaul as the monthly infrastructure price (INFRA_MONTH).

Runs on the operator's machine. Needs the AWS CLI (Cost Explorer: ce:GetCostAndUsage) and no other dependency.
For each month: gross AWS usage cost (UnblendedCost, USD), excluding credits, refunds, tax, Amazon Bedrock (LLM
tokens are metered separately) and services SetuHaul does not use (EXCLUDED_SERVICES). A closed month that Cost Explorer reports as final is an actual (is_estimate=false);
the open month is a run-rate (month-to-date / elapsed days x days in month) and is marked as an estimate.

  python scripts/aws-infra-bill.py --base-url https://<host> --username lead1 --password-file pw.txt [--months 2] [--dry-run]

The password comes from env SETUHAUL_PASSWORD or --password-file; it is never printed. --dry-run prints only.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from http.cookiejar import CookieJar

# Services left out of the infrastructure bill: Amazon Bedrock (LLM tokens are metered separately) and services in the
# same AWS account that SetuHaul does not use (the account is shared and cost-allocation tags are not available to it).
EXCLUDED_SERVICES = ["Amazon Bedrock", "Amazon ElastiCache", "AWS WAF", "Amazon Bedrock AgentCore"]
FILTER = {"And": [
    {"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund", "Tax"]}}},
    {"Not": {"Dimensions": {"Key": "SERVICE", "Values": EXCLUDED_SERVICES}}}]}
EXCL = "excl. credits, tax, Bedrock and non-SetuHaul services (ElastiCache, WAF, AgentCore)"
ACTUAL_NOTE = f"AWS Cost Explorer actual, {EXCL}"


def month_list(today: date, n: int) -> list[date]:
    """First days of the last `n` months, oldest first, ending with the current month."""
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(date(y, m, 1))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def cost_explorer(start: date, end: date) -> tuple[Decimal, bool]:
    """(UnblendedCost in USD, Estimated flag) for [start, end)."""
    cmd = ["aws", "ce", "get-cost-and-usage", "--region", "us-east-1",
           "--time-period", f"Start={start.isoformat()},End={end.isoformat()}", "--granularity", "MONTHLY",
           "--metrics", "UnblendedCost", "--filter", json.dumps(FILTER, separators=(",", ":")), "--output", "json"]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)  # no shell: the JSON goes as one argument
    if res.returncode != 0:
        raise SystemExit(f"aws ce failed: {res.stderr.strip()[:300]}")
    results = json.loads(res.stdout).get("ResultsByTime") or []
    amount = sum((Decimal(r["Total"]["UnblendedCost"]["Amount"]) for r in results), Decimal(0))
    return amount, any(r.get("Estimated", False) for r in results)


def build_rows(today: date, months: int) -> list[dict]:
    rows = []
    for first in month_list(today, months):
        nxt = next_month(first)
        if nxt <= today:  # closed month
            amount, estimated = cost_explorer(first, nxt)
            note = ACTUAL_NOTE if not estimated else f"AWS Cost Explorer figure not final yet, {EXCL}"
            rows.append({"month": first.strftime("%Y-%m"), "amount": amount, "is_estimate": estimated, "note": note})
        else:  # open month: run-rate from the month-to-date bill
            elapsed = (today - first).days  # whole days with complete data (Cost Explorer End is exclusive)
            if elapsed < 1:
                print(f"skip {first:%Y-%m}: no complete day yet", file=sys.stderr)
                continue
            mtd, _ = cost_explorer(first, today)
            days = calendar.monthrange(first.year, first.month)[1]
            rows.append({"month": first.strftime("%Y-%m"), "amount": mtd / elapsed * days, "is_estimate": True,
                         "note": f"run-rate from month-to-date AWS bill ({today.isoformat()}), {EXCL}"})
    for r in rows:
        r["amount"] = r["amount"].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return rows


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.csrf = ""

    def call(self, method: str, path: str, body: dict) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {exc.read().decode()[:300]}") from exc

    def login(self, username: str, password: str) -> None:
        self.csrf = self.call("POST", "/api/v1/auth/login", {"username": username, "password": password})["csrf_token"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--username", required=True)
    ap.add_argument("--password-file", help="file holding the password (else env SETUHAUL_PASSWORD)")
    ap.add_argument("--months", type=int, default=2, help="how many months, ending with the current one (default 2)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent; call no SetuHaul endpoint")
    args = ap.parse_args(argv)
    if args.months < 1:
        ap.error("--months must be >= 1")
    rows = build_rows(date.today(), args.months)
    sent = "dry-run" if args.dry_run else "sent"
    if not args.dry_run:
        if args.password_file:
            with open(args.password_file, encoding="utf-8") as fh:
                password = fh.read().strip()
        else:
            password = os.environ.get("SETUHAUL_PASSWORD", "")
        if not password:
            ap.error("no password: set SETUHAUL_PASSWORD or pass --password-file")
        client = Client(args.base_url)
        client.login(args.username, password)
        for r in rows:
            client.call("PUT", f"/api/v1/ops/costs/infra-bill/{r['month']}",
                        {"amount": str(r["amount"]), "currency": "USD", "is_estimate": r["is_estimate"], "note": r["note"]})
    print(f"{'month':8} {'USD':>12} {'type':9} {'status':8} note")
    for r in rows:
        print(f"{r['month']:8} {r['amount']:>12} {'estimate' if r['is_estimate'] else 'actual':9} {sent:8} {r['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
