"""
ETF Filing Parser — cost report

Reads data/runs.csv and reports token usage, cost per filing, retry overhead,
and a projection for the full universe.

Prices are list prices per million tokens (Claude API, Nov 2026). Batch API
requests are 50% off. Update PRICES if they change.

Usage
  python cost_report.py
  python cost_report.py --prompt-version 0.6.0   # only runs on one prompt version
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

DATA_DIR = Path("data")
RUN_LOG = DATA_DIR / "runs.csv"

# $ per million tokens: (input, output)
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00),
}
BATCH_DISCOUNT = 0.50


def cost(model: str, inp: int, out: int) -> float | None:
    if model not in PRICES:
        return None
    pi, po = PRICES[model]
    return inp / 1e6 * pi + out / 1e6 * po


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt-version")
    args = ap.parse_args()

    with open(RUN_LOG, newline="") as f:
        runs = [r for r in csv.DictReader(f)
                if not args.prompt_version or r["prompt_version"] == args.prompt_version]
    if not runs:
        raise SystemExit("No runs to report.")

    universe = json.loads((DATA_DIR / "universe.json").read_text())
    n_trading = sum(1 for r in universe if r.get("ticker"))
    n_all = len(universe)

    by_model = defaultdict(list)
    for r in runs:
        by_model[r["model"]].append(r)

    for model, rows in by_model.items():
        ok = [r for r in rows if r["status"] == "ok"]
        tin = sum(int(r["input_tokens"] or 0) for r in rows)
        tout = sum(int(r["output_tokens"] or 0) for r in rows)
        total = cost(model, tin, tout)
        retried = [r for r in ok if r["retried"] == "True"]

        print(f"\n=== {model} ===")
        print(f"Runs: {len(rows)} ({len(ok)} ok, {len(rows) - len(ok)} failed), "
              f"{len(retried)} retried ({100 * len(retried) / max(len(ok), 1):.0f}%)")
        print(f"Tokens: {tin:,} in / {tout:,} out "
              f"(avg {tin // max(len(rows), 1):,} in / {tout // max(len(rows), 1):,} out per run)")

        if total is None:
            print(f"No price set for {model}; add it to PRICES.")
            continue

        per_filing = total / max(len(ok), 1)  # includes the cost of retries and failures
        clean = [cost(model, int(r["input_tokens"]), int(r["output_tokens"]))
                 for r in ok if r["retried"] != "True"]
        clean_avg = sum(clean) / len(clean) if clean else None

        print(f"Spent so far: ${total:.2f}")
        print(f"Cost per successful filing: ${per_filing:.3f}"
              + (f"  (${clean_avg:.3f} without retries)" if clean_avg else ""))
        if clean_avg:
            print(f"Retry overhead: {100 * (per_filing / clean_avg - 1):.0f}%")
        print("Projection (one full pass):")
        for label, n in (("trading ETFs", n_trading), ("full ETF universe", n_all)):
            full = per_filing * n
            print(f"  {label:18} {n:4} funds  ${full:7.2f}   "
                  f"(Batch API: ${full * (1 - BATCH_DISCOUNT):.2f})")

    versions = sorted({r["prompt_version"] for r in runs})
    print(f"\nPrompt versions included: {', '.join(versions)}")
    print("Note: each prompt bump re-extracts everything, so iteration cost = "
          "per-pass cost x versions.")


if __name__ == "__main__":
    main()
