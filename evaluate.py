"""
ETF Filing Parser — evaluator (step 4b)

Scores the CURRENT extractions against your hand labels in data/eval/labels.csv.
Because truth lives in the labels, you can change the prompt, re-extract, and
re-score against the same answers: that's how you prove a prompt change helped.

Reports
  - overall field-level accuracy
  - accuracy by field (worst first), by issuer, and by model confidence
  - every miss, with the truth and the model's value
  - labels where the model's answer changed since you labeled it

Files
  data/eval/results.csv  - one row per scored (fund, field)
  data/eval/history.csv  - one line per run, for an accuracy-over-versions chart

Usage
  python evaluate.py
"""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from make_labels import EXTRACTED, EVAL_DIR, LABELS, get_field, to_cell

RESULTS = EVAL_DIR / "results.csv"
HISTORY = EVAL_DIR / "history.csv"

NUMERIC_TOLERANCE = 0.005
NUMERIC_FIELDS = {"exposure.leverage_multiple"}  # plus every costs.*_pct
TEXT_FIELDS = {"fund_name", "exposure.underlying_reference"}  # compared loosely
LIST_FIELDS = {"implementation.instruments", "implementation.primary_instruments"}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y")


def _as_date(s: str):
    """Spreadsheets love to reformat dates on save; accept the common forms."""
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def same(field: str, truth: str, model: str) -> bool:
    t, m = truth.strip(), model.strip()
    if field.endswith("_date"):
        dt, dm = _as_date(t), _as_date(m)
        if dt and dm:
            return dt == dm
    if t.upper() == "NULL" or m.upper() == "NULL":
        return t.upper() == m.upper()
    if field in NUMERIC_FIELDS or field.endswith("_pct"):
        try:
            return abs(float(t.rstrip("%")) - float(m.rstrip("%"))) <= NUMERIC_TOLERANCE
        except ValueError:
            return False
    if field in LIST_FIELDS:
        return ({x.strip().lower() for x in t.split(";") if x.strip()}
                == {x.strip().lower() for x in m.split(";") if x.strip()})
    if field in TEXT_FIELDS:
        return _squash(t) == _squash(m)
    return t.lower() == m.lower()


def pct(hit: int, n: int) -> str:
    return f"{100 * hit / n:5.1f}%" if n else "   n/a"


def main() -> None:
    if not LABELS.exists():
        raise SystemExit("No labels yet. Run make_labels.py first.")

    with open(LABELS, newline="", encoding="utf-8") as f:
        labels = list(csv.DictReader(f))

    records: dict[str, dict] = {}
    scored, skipped_unlabeled, skipped_missing = [], 0, 0
    bad_rows = []

    for lab in labels:
        verdict = (lab["verdict"] or "").strip().lower()
        if verdict not in ("ok", "wrong"):
            skipped_unlabeled += 1
            continue
        if verdict == "wrong" and not lab["correct_value"].strip():
            bad_rows.append(f"{lab['ticker']} {lab['field']}: marked wrong but correct_value is empty")
            continue
        truth = lab["model_value"] if verdict == "ok" else lab["correct_value"]

        rid = lab["id"]
        if rid not in records:
            path = EXTRACTED / f"{rid}.json"
            records[rid] = json.loads(path.read_text()) if path.exists() else None
        rec = records[rid]
        if rec is None:
            skipped_missing += 1
            continue

        node = get_field(rec["extraction"], lab["field"])
        current = to_cell(node.get("value"))
        scored.append({
            "id": rid,
            "ticker": lab["ticker"],
            "trust": lab["trust"],
            "field": lab["field"],
            "truth": truth,
            "model": current,
            "correct": same(lab["field"], truth, current),
            "confidence": node.get("confidence") or "none",
            "changed_since_label": not same(lab["field"], lab["model_value"], current),
            "prompt_version": rec.get("prompt_version"),
            "model_name": rec.get("model"),
        })

    for msg in bad_rows:
        print("! " + msg)
    if not scored:
        raise SystemExit(f"Nothing to score yet ({skipped_unlabeled} rows unlabeled). "
                         f"Fill in the verdict column in {LABELS}.")

    # Aggregate
    def tally(key):
        agg = defaultdict(lambda: [0, 0])
        for s in scored:
            agg[s[key]][0] += s["correct"]
            agg[s[key]][1] += 1
        return agg

    hit = sum(s["correct"] for s in scored)
    funds = len({s["id"] for s in scored})
    versions = sorted({s["prompt_version"] for s in scored if s["prompt_version"]})
    models = sorted({s["model_name"] for s in scored if s["model_name"]})

    print(f"\nScored {len(scored)} fields across {funds} funds "
          f"(prompt {', '.join(versions)}; model {', '.join(models)})")
    print(f"Unlabeled rows skipped: {skipped_unlabeled}"
          + (f" | missing records: {skipped_missing}" if skipped_missing else ""))
    print(f"\nOVERALL ACCURACY: {pct(hit, len(scored))}  ({hit}/{len(scored)})")

    print("\nBy field (worst first):")
    for field, (h, n) in sorted(tally("field").items(), key=lambda kv: kv[1][0] / kv[1][1]):
        print(f"  {pct(h, n)}  {h:3}/{n:<3}  {field}")

    print("\nBy issuer:")
    for trust, (h, n) in sorted(tally("trust").items(), key=lambda kv: kv[1][0] / kv[1][1]):
        print(f"  {pct(h, n)}  {h:3}/{n:<3}  {trust}")

    print("\nBy model confidence (does 'high' really mean high?):")
    for conf in ("high", "medium", "low", "none"):
        h, n = tally("confidence").get(conf, [0, 0])
        if n:
            print(f"  {pct(h, n)}  {h:3}/{n:<3}  {conf}")

    misses = [s for s in scored if not s["correct"]]
    if misses:
        print(f"\nMisses ({len(misses)}):")
        for s in sorted(misses, key=lambda s: (s["field"], s["ticker"] or "")):
            print(f"  {s['ticker']:6} {s['field']:32} truth={s['truth']!r:28} model={s['model']!r}")

    changed = [s for s in scored if s["changed_since_label"]]
    if changed:
        print(f"\n{len(changed)} answers changed since labeling (re-extracted on a newer prompt).")

    # Write outputs
    with open(RESULTS, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(scored[0].keys()))
        w.writeheader()
        w.writerows(scored)

    new = not HISTORY.exists()
    with open(HISTORY, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp", "prompt_versions", "models", "funds", "fields_scored",
                        "correct", "accuracy"])
        w.writerow([datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    " ".join(versions), " ".join(models), funds, len(scored), hit,
                    round(hit / len(scored), 4)])

    print(f"\nDetail -> {RESULTS}\nHistory -> {HISTORY}")


if __name__ == "__main__":
    main()
