"""
ETF Filing Parser — universe classifier (step 2b)

Tags every row in the universe by vehicle type using the filing text already
downloaded by fetch.py (no EDGAR calls), then filters universe.json to ETFs.

  vehicle
    etf            - text describes Creation Units / Authorized Participants
    insurance_fund - sold through variable annuity / variable life contracts
    mutual_fund    - everything else (e.g. ProFunds, Rydex)
    unknown        - text file missing
  has_header_ticker - False when EDGAR's header lists no ticker (often not yet trading)

Files
  data/universe_all.json  - every row, with the new tags (kept as the master list)
  data/universe.json      - ETFs only (what extract.py reads)
  data/universe.csv       - same as universe.json

Safe to re-run: it always starts from universe_all.json once that exists.
Re-running fetch.py rewrites universe.json, so run this again afterward.

Usage
  python classify_universe.py
"""

from __future__ import annotations

import csv
import json
import re
import shutil
from collections import Counter
from pathlib import Path

DATA_DIR = Path("data")
UNIVERSE = DATA_DIR / "universe.json"
UNIVERSE_ALL = DATA_DIR / "universe_all.json"
UNIVERSE_CSV = DATA_DIR / "universe.csv"

ETF_PATTERN = re.compile(r"creation units?|authorized participants?", re.I)
INSURANCE_PATTERN = re.compile(
    r"variable annuit|variable (?:life|insurance)|insurance compan(?:y|ies)|separate accounts?", re.I
)


def classify(text: str) -> str:
    if ETF_PATTERN.search(text):
        return "etf"
    if INSURANCE_PATTERN.search(text):
        return "insurance_fund"
    return "mutual_fund"


def main() -> None:
    # First run: the current universe.json becomes the master list
    if not UNIVERSE_ALL.exists():
        shutil.copy(UNIVERSE, UNIVERSE_ALL)
    rows = json.loads(UNIVERSE_ALL.read_text())

    text_cache: dict[str, str] = {}
    for r in rows:
        path = Path(r["text_path"])
        if not path.exists():
            r["vehicle"] = "unknown"
        else:
            if r["text_path"] not in text_cache:
                text_cache[r["text_path"]] = path.read_text(encoding="utf-8")
            r["vehicle"] = classify(text_cache[r["text_path"]])
        r["has_header_ticker"] = bool(r.get("ticker"))

    UNIVERSE_ALL.write_text(json.dumps(rows, indent=2))

    etfs = [r for r in rows if r["vehicle"] == "etf"]
    UNIVERSE.write_text(json.dumps(etfs, indent=2))
    if etfs:
        with open(UNIVERSE_CSV, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(etfs[0].keys()))
            w.writeheader()
            w.writerows(etfs)

    # Report
    print(f"{len(rows)} rows classified")
    for vehicle, n in Counter(r["vehicle"] for r in rows).most_common():
        print(f"  {vehicle:15} {n}")

    print(f"\nETF universe: {len(etfs)} rows, {len({r['series_id'] for r in etfs})} funds, "
          f"{sum(not r['has_header_ticker'] for r in etfs)} with no header ticker")

    print("\nNon-ETF rows by trust (sanity check):")
    for trust, n in Counter(r["trust_name"] for r in rows if r["vehicle"] != "etf").most_common(10):
        print(f"  {n:4}  {trust}")


if __name__ == "__main__":
    main()
