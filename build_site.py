"""
ETF Filing Parser — site builder

Compiles the current extractions into static JSON for the site in docs/:

  docs/data/index.json        one compact row per fund (for the screener)
  docs/data/findings.json     market-level summary (copied from data/findings.json)
  docs/data/funds/<T>.json    full record per fund, every field with its quote

Only trading funds on the current prompt version are published. Run findings.py
first so findings.json is fresh.

GitHub Pages: Settings -> Pages -> Deploy from a branch -> main, /docs

Usage
  python build_site.py
  python -m http.server -d docs 8000     # preview at http://localhost:8000
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import date
from pathlib import Path

DATA_DIR = Path("data")
EXTRACTED = DATA_DIR / "extracted"
DOCS = Path("docs")
OUT = DOCS / "data"
PROMPT_FILE = Path("extraction_prompt.md")

# Field order and plain-English labels for the fund page
SECTIONS = [
    ("Exposure", [
        ("exposure.objective_statement", "Objective"),
        ("exposure.objective_type", "Objective type"),
        ("exposure.underlying_reference", "Tracks"),
        ("exposure.underlying_type", "Underlying type"),
        ("exposure.leverage_multiple", "Leverage"),
        ("exposure.direction", "Direction"),
        ("exposure.reset_frequency", "Resets"),
    ]),
    ("Costs", [
        ("costs.management_fee_pct", "Management fee"),
        ("costs.distribution_12b1_pct", "12b-1 fee"),
        ("costs.other_expenses_pct", "Other expenses"),
        ("costs.acquired_fund_fees_pct", "Acquired fund fees"),
        ("costs.other_fee_lines", "Other fee lines"),
        ("costs.total_gross_expense_pct", "Total gross expenses"),
        ("costs.fee_waiver_pct", "Fee waiver"),
        ("costs.net_expense_pct", "Net expenses"),
        ("costs.indirect_swap_cost_pct", "Indirect swap cost"),
        ("costs.indirect_cost_basis", "Indirect cost basis"),
        ("costs.indirect_cost_period_end", "Indirect cost period end"),
        ("costs.expense_cap_pct", "Expense cap"),
        ("costs.cap_exclusions", "Cap excludes"),
        ("costs.waiver_type", "Waiver type"),
        ("costs.waiver_expiry_date", "Waiver runs through"),
    ]),
    ("How it gets exposure", [
        ("implementation.primary_instruments", "Primary instruments"),
        ("implementation.permitted_instruments", "May also use"),
        ("implementation.swap_counterparties", "Swap counterparties"),
    ]),
    ("Fund", [
        ("fund_name", "Name"),
        ("ticker", "Ticker"),
        ("adviser", "Adviser"),
        ("inception_date", "Inception"),
        ("prospectus_date", "Prospectus date"),
    ]),
]


def node(rec: dict, path: str) -> dict:
    n = rec["extraction"]
    for k in path.split("."):
        n = n.get(k, {}) if isinstance(n, dict) else {}
    return n if isinstance(n, dict) else {}


def val(rec: dict, path: str):
    return node(rec, path).get("value")


def headline_expense(rec: dict):
    net = val(rec, "costs.net_expense_pct")
    return net if net is not None else val(rec, "costs.total_gross_expense_pct")


def flagged_fields(flags: list[str]) -> dict[str, str]:
    """Map field path -> the review flag that targets it."""
    out = {}
    for f in flags:
        if not f.startswith("review:"):
            continue
        parts = f.split(":")
        if len(parts) > 2 and "=" not in parts[2]:
            out[parts[2]] = parts[1]
        elif parts[1] == "fund_name_mismatch_vs_header":
            out["fund_name"] = parts[1]
        elif parts[1].startswith("net_"):
            out["costs.net_expense_pct"] = parts[1]
        elif parts[1].startswith("fee_components"):
            out["costs.total_gross_expense_pct"] = parts[1]
    return out


def slug(ticker: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", ticker).upper()


def main() -> None:
    version = re.search(r"Extraction Prompt\s+.\s+v([\d.]+)", PROMPT_FILE.read_text()).group(1)
    universe = {(r.get("class_id") or r["series_id"]): r
                for r in json.loads((DATA_DIR / "universe.json").read_text())}

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "funds").mkdir(parents=True)

    index = []
    for path in sorted(EXTRACTED.glob("*.json")):
        row = universe.get(path.stem)
        if not row or not row.get("ticker"):
            continue
        rec = json.loads(path.read_text())
        if rec.get("prompt_version") != version:
            continue

        ticker = slug(val(rec, "ticker") or row["ticker"])
        flags = rec.get("check_flags", [])
        review = flagged_fields(flags)
        lev = val(rec, "exposure.leverage_multiple")
        direction = val(rec, "exposure.direction")

        index.append({
            "t": ticker,
            "n": val(rec, "fund_name") or row.get("fund_name"),
            "i": row["trust_name"],
            "lev": (-lev if direction == "inverse" else lev) if lev is not None else None,
            "u": val(rec, "exposure.underlying_reference"),
            "ut": val(rec, "exposure.underlying_type"),
            "er": headline_expense(rec),
            "ic": val(rec, "costs.indirect_swap_cost_pct"),
            "icb": val(rec, "costs.indirect_cost_basis"),
            "inst": val(rec, "implementation.primary_instruments") or [],
            "obj": val(rec, "exposure.objective_type"),
            "rv": len(review),
        })

        sections = []
        for title, fields in SECTIONS:
            items = []
            for p, label in fields:
                n = node(rec, p)
                items.append({
                    "label": label,
                    "value": n.get("value"),
                    "quote": n.get("source_quote"),
                    "section": n.get("section"),
                    "confidence": n.get("confidence"),
                    "missing": n.get("not_found_reason"),
                    "review": review.get(p),
                })
            sections.append({"title": title, "fields": items})

        m = rec["metadata"]
        detail = {
            "ticker": ticker,
            "name": val(rec, "fund_name"),
            "trust": row["trust_name"],
            "headline_er": headline_expense(rec),
            "er_is_gross": val(rec, "costs.net_expense_pct") is None,
            "sections": sections,
            "flags": flags,
            "filing": {"url": m["source_url"], "form": m["form_type"],
                       "accession": m["accession_number"], "filed": m["filing_date"]},
            "extracted": {"prompt": rec.get("prompt_version"), "schema": rec.get("schema_version"),
                          "model": rec.get("model"), "at": rec.get("extracted_at")},
        }
        (OUT / "funds" / f"{ticker}.json").write_text(json.dumps(detail, separators=(",", ":")))

    index.sort(key=lambda r: r["t"])
    meta = {"built": date.today().isoformat(), "prompt_version": version, "funds": len(index)}
    (OUT / "index.json").write_text(json.dumps({"meta": meta, "funds": index}, separators=(",", ":")))

    findings = DATA_DIR / "findings.json"
    if findings.exists():
        shutil.copy(findings, OUT / "findings.json")
    else:
        print("! data/findings.json missing: run findings.py first")

    size = sum(f.stat().st_size for f in OUT.rglob("*.json"))
    print(f"Built {len(index)} fund pages, {size / 1e6:.1f} MB -> {OUT}")
    print("Preview: python -m http.server -d docs 8000  then open http://localhost:8000")


if __name__ == "__main__":
    main()
