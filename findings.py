"""
ETF Filing Parser — dataset findings

Summarizes every current extraction into the market-level numbers the case study
leads with: review queue size, universe precision, leverage mix, the cost the fee
table doesn't show, and waivers expiring soon.

Only trading funds (ticker in the EDGAR header) on the current prompt version are
counted. Writes data/findings.json for the front end.

Usage
  python findings.py
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import median

DATA_DIR = Path("data")
EXTRACTED = DATA_DIR / "extracted"
PROMPT_FILE = Path("extraction_prompt.md")


def v(rec: dict, path: str):
    node = rec["extraction"]
    for k in path.split("."):
        node = node.get(k, {}) if isinstance(node, dict) else {}
    return node.get("value") if isinstance(node, dict) else None


def headline_expense(rec: dict):
    """The ratio an investor sees: net if the table has a net line, otherwise gross.
    Derived here, not by the model (the prompt forbids computing)."""
    net = v(rec, "costs.net_expense_pct")
    return net if net is not None else v(rec, "costs.total_gross_expense_pct")


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.0f}%" if d else "n/a"


def main() -> None:
    version = re.search(r"Extraction Prompt\s+.\s+v([\d.]+)", PROMPT_FILE.read_text()).group(1)
    universe = {(r.get("class_id") or r["series_id"]): r
                for r in json.loads((DATA_DIR / "universe.json").read_text())}

    recs, stale = [], 0
    for path in EXTRACTED.glob("*.json"):
        row = universe.get(path.stem)
        if not row or not row.get("ticker"):
            continue
        rec = json.loads(path.read_text())
        if rec.get("prompt_version") != version:
            stale += 1
            continue
        rec["_trust"] = row["trust_name"]
        recs.append(rec)

    n = len(recs)
    if not n:
        raise SystemExit("No current records found.")
    out: dict = {"prompt_version": version, "funds": n}

    # Review queue
    review = [r for r in recs if any(f.startswith("review:") for f in r["check_flags"])]
    review_types = Counter(":".join(f.split(":")[:2]) for r in recs
                           for f in r["check_flags"] if f.startswith("review:"))
    out["review"] = {"funds": len(review), "by_flag": dict(review_types)}

    # Universe precision
    obj = Counter(v(r, "exposure.objective_type") or "none" for r in recs)
    in_uni = [r for r in recs if v(r, "exposure.objective_type") == "daily_return_multiple"]
    out["objective_types"] = dict(obj)

    # Leverage mix
    lev = Counter(f"{'-' if v(r, 'exposure.direction') == 'inverse' else ''}"
                  f"{v(r, 'exposure.leverage_multiple'):g}x"
                  for r in in_uni if v(r, "exposure.leverage_multiple") is not None)
    utype = Counter(v(r, "exposure.underlying_type") or "none" for r in in_uni)
    out["leverage"] = dict(lev)
    out["underlying_types"] = dict(utype)

    # Costs
    nets = [headline_expense(r) for r in in_uni if headline_expense(r) is not None]
    no_net_line = sum(1 for r in in_uni if v(r, "costs.net_expense_pct") is None
                      and v(r, "costs.total_gross_expense_pct") is not None)
    no_expense = sum(1 for r in in_uni if headline_expense(r) is None)
    indirect = [r for r in in_uni if v(r, "costs.indirect_swap_cost_pct") is not None]
    basis = Counter(v(r, "costs.indirect_cost_basis") or "unstated" for r in indirect)
    gaps = sorted(((v(r, "costs.indirect_swap_cost_pct"), headline_expense(r),
                    v(r, "ticker"), v(r, "costs.indirect_cost_basis")) for r in indirect),
                  key=lambda g: (g[0], g[1] if g[1] is not None else -1), reverse=True)
    out["costs"] = {
        "median_headline_expense_pct": round(median(nets), 2) if nets else None,
        "funds_without_net_line": no_net_line,
        "funds_without_any_expense": no_expense,
        "funds_disclosing_indirect_cost": len(indirect),
        "indirect_cost_basis": dict(basis),
        "median_indirect_cost_pct": round(median(g[0] for g in gaps), 2) if gaps else None,
        "top_indirect": [{"ticker": t, "indirect_pct": i, "net_expense_pct": ne, "basis": b}
                         for i, ne, t, b in gaps[:10]],
    }

    # Waivers expiring within a year
    today = date.today()
    soon = []
    for r in in_uni:
        d = v(r, "costs.waiver_expiry_date")
        if d and (w := v(r, "costs.fee_waiver_pct")):
            exp = date.fromisoformat(d)
            if today <= exp <= today + timedelta(days=365):
                soon.append((exp, v(r, "ticker"), w))
    soon.sort()
    out["waivers_expiring_12m"] = [{"ticker": t, "expiry": e.isoformat(), "waiver_pct": w}
                                   for e, t, w in soon]

    # Instruments and issuers
    instr = Counter(i for r in in_uni for i in (v(r, "implementation.primary_instruments") or []))
    out["primary_instruments"] = dict(instr)
    out["issuers"] = dict(Counter(r["_trust"] for r in recs).most_common())

    (DATA_DIR / "findings.json").write_text(json.dumps(out, indent=2, default=str))

    # Print
    print(f"FINDINGS: {n} trading funds on prompt v{version}"
          + (f" ({stale} older records skipped)" if stale else ""))
    print(f"\nReview queue: {len(review)} funds ({pct(len(review), n)})")
    for k, c in review_types.most_common():
        print(f"  {c:4}  {k}")
    print(f"\nUniverse precision: {len(in_uni)} of {n} are daily leveraged/inverse ({pct(len(in_uni), n)})")
    for k, c in obj.most_common():
        print(f"  {c:4}  {k}")
    print("\nLeverage mix:")
    for k, c in lev.most_common():
        print(f"  {c:4}  {k}")
    print("\nUnderlying type:")
    for k, c in utype.most_common():
        print(f"  {c:4}  {k}")
    print("\nPrimary instruments (funds using each):")
    for k, c in instr.most_common():
        print(f"  {c:4}  {k}")
    c = out["costs"]
    print(f"\nMedian headline expense ratio: {c['median_headline_expense_pct']}% "
          f"(net, or gross when the table has no net line: {no_net_line} funds)")
    if no_expense:
        print(f"  ! {no_expense} funds have no expense ratio at all: check these")
    print(f"Funds disclosing an indirect swap cost outside the fee table: "
          f"{len(indirect)} ({pct(len(indirect), len(in_uni))})")
    for k, cnt in basis.most_common():
        print(f"  {cnt:4}  {k}")
    if gaps:
        print(f"  median indirect cost: {c['median_indirect_cost_pct']}%")
        print("  largest (indirect vs. headline net expense):")
        for i, ne, t, b in gaps[:5]:
            shown = f"{ne:.2f}%" if ne is not None else "n/a"
            print(f"    {t:6} {i:5.2f}% indirect vs {shown} headline  ({b})")
    print(f"\nWaivers expiring in the next 12 months: {len(soon)}")
    for e, t, w in soon[:10]:
        print(f"  {e}  {t:6} waiver {w}%")
    print(f"\nTop issuers:")
    for k, cnt in list(out["issuers"].items())[:8]:
        print(f"  {cnt:4}  {k}")
    print(f"\n-> {DATA_DIR / 'findings.json'}")


if __name__ == "__main__":
    main()
