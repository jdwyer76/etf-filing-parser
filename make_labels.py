"""
ETF Filing Parser — eval set builder (step 4a)

Picks a stratified sample of funds and writes data/eval/labels.csv: one row per
(fund, field), pre-filled with the model's answer. You only mark what's wrong.

Who gets picked
  - trading funds (ticker in the EDGAR header)
  - in universe (objective_type = daily_return_multiple)
  - spread across issuers: round-robin by trust, so no single issuer dominates

How to label (open labels.csv in Excel or Numbers)
  verdict        ok     -> the model's value is right
                 wrong  -> type the right value in correct_value
                           (NULL if the field should be empty; lists as "a; b")
  leave verdict blank for rows you haven't checked yet; evaluate.py skips them.
  Tip: sort by field and label one column at a time (all net expense ratios, then
  all leverage multiples). It's much faster than going fund by fund.

Usage
  python make_labels.py            # 40 funds, seed 42
  python make_labels.py --n 50 --seed 7
  python make_labels.py --force    # overwrite an existing labels.csv (careful!)
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

DATA_DIR = Path("data")
EXTRACTED = DATA_DIR / "extracted"
EVAL_DIR = DATA_DIR / "eval"
LABELS = EVAL_DIR / "labels.csv"

# The fields worth hand-checking. Order = column order when you sort by fund.
EVAL_FIELDS = [
    "fund_name",
    "ticker",
    "prospectus_date",
    "exposure.objective_type",
    "exposure.underlying_reference",
    "exposure.underlying_type",
    "exposure.leverage_multiple",
    "exposure.direction",
    "exposure.reset_frequency",
    "costs.management_fee_pct",
    "costs.other_expenses_pct",
    "costs.acquired_fund_fees_pct",
    "costs.total_gross_expense_pct",
    "costs.fee_waiver_pct",
    "costs.net_expense_pct",
    "costs.expense_cap_pct",
    "costs.waiver_expiry_date",
    "costs.indirect_swap_cost_pct",
    "costs.indirect_cost_basis",
    "implementation.primary_instruments",
]

LABEL_COLUMNS = ["id", "ticker", "trust", "filing_url", "field", "model_value",
                 "model_confidence", "model_quote", "verdict", "correct_value", "notes"]


# Labels written before v0.6 used old field names; score them against the new field
FIELD_RENAMES = {"implementation.instruments": "implementation.primary_instruments"}


def get_field(extraction: dict, path: str) -> dict:
    path = FIELD_RENAMES.get(path, path)
    node = extraction
    for k in path.split("."):
        node = node.get(k, {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


def to_cell(value) -> str:
    """One canonical text form per value, shared by labeling and scoring."""
    if value is None:
        return "NULL"
    if isinstance(value, list):
        if not value:
            return "NULL"
        items = []
        for v in value:
            if isinstance(v, dict) and "label" in v:
                items.append(f"{v['label']}={v['pct']:g}")
            else:
                items.append(str(v))
        return "; ".join(items)
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def record_id(row: dict) -> str:
    return row.get("class_id") or row["series_id"]


def main() -> None:
    ap = argparse.ArgumentParser(description="Build a stratified, pre-filled labeling sheet.")
    ap.add_argument("--n", type=int, default=40, help="Number of funds")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--force", action="store_true", help="Overwrite an existing labels.csv")
    args = ap.parse_args()

    if LABELS.exists() and not args.force:
        sys.exit(f"{LABELS} already exists and may hold your labels. "
                 f"Use --force to overwrite (back it up first).")

    universe = {record_id(r): r for r in json.loads((DATA_DIR / "universe.json").read_text())}

    # Eligible: extracted, trading, in universe
    by_trust: dict[str, list] = defaultdict(list)
    for path in sorted(EXTRACTED.glob("*.json")):
        rec = json.loads(path.read_text())
        rid = path.stem
        row = universe.get(rid)
        if not row or not row.get("ticker"):
            continue
        obj = get_field(rec["extraction"], "exposure.objective_type").get("value")
        if obj != "daily_return_multiple":
            continue
        by_trust[row["trust_name"]].append((rid, row, rec))

    rng = random.Random(args.seed)
    for funds in by_trust.values():
        rng.shuffle(funds)

    # Round-robin across issuers so the sample isn't dominated by one trust
    picked = []
    trusts = sorted(by_trust)
    rng.shuffle(trusts)
    while len(picked) < args.n and any(by_trust[t] for t in trusts):
        for t in trusts:
            if by_trust[t] and len(picked) < args.n:
                picked.append(by_trust[t].pop())

    if len(picked) < args.n:
        print(f"Only {len(picked)} eligible funds. Extract more trading funds to reach {args.n}.")

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    with open(LABELS, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LABEL_COLUMNS)
        w.writeheader()
        for rid, row, rec in picked:
            for field in EVAL_FIELDS:
                node = get_field(rec["extraction"], field)
                w.writerow({
                    "id": rid,
                    "ticker": row.get("ticker"),
                    "trust": row["trust_name"],
                    "filing_url": row["source_url"],
                    "field": field,
                    "model_value": to_cell(node.get("value")),
                    "model_confidence": node.get("confidence") or "",
                    "model_quote": (node.get("source_quote") or "")[:300],
                    "verdict": "",
                    "correct_value": "",
                    "notes": "",
                })

    issuers = defaultdict(int)
    for _, row, _ in picked:
        issuers[row["trust_name"]] += 1
    print(f"Wrote {LABELS}: {len(picked)} funds x {len(EVAL_FIELDS)} fields "
          f"= {len(picked) * len(EVAL_FIELDS)} rows")
    for trust, n in sorted(issuers.items(), key=lambda kv: -kv[1]):
        print(f"  {n:3}  {trust}")


if __name__ == "__main__":
    main()
