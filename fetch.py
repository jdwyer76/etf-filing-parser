"""
ETF Filing Parser — EDGAR fetcher (step 2)

Builds the leveraged/inverse ETF universe and pulls each fund's latest 497K.

Flow
  1. Full-text search (efts.sec.gov) for 497K filings using leveraged/inverse phrases
  2. Dedupe hits to one primary document per filing (accession number)
  3. Read each filing's SGML header -> series ID, class ID, ticker, fund name, trust name
  4. Keep the latest 497K per series
  5. Download the HTML, convert to extraction-ready text (fee tables kept as rows)
  6. Write data/universe.csv + data/universe.json (rows match schema.FilingMetadata)

Usage
  python fetch.py --user-agent "Jeremy Lastname you@email.com" --start 2025-05-01
  python fetch.py --user-agent "..." --start 2025-05-01 --limit 10   # quick test run

SEC rules: identify yourself in the User-Agent, stay under 10 requests/second.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterator, Optional

import requests
from bs4 import BeautifulSoup

EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
FORM = "497K"
PAGE_SIZE = 100
EFTS_MAX_RESULTS = 10_000

# Phrases that show up in leveraged/inverse summary prospectuses.
# Tuning this list IS the universe-recall problem: measure it against issuer fund lists.
QUERIES = [
    '"daily investment results"',
    '"daily leveraged investment results"',
    '"daily inverse investment results"',
    '"times the daily performance"',
    '"times the inverse of the daily performance"',
    '"of the daily percentage change"',
]

DATA_DIR = Path("data")


# ---------------------------------------------------------------------------
# HTTP: polite session with throttle + retries
# ---------------------------------------------------------------------------

class EdgarClient:
    def __init__(self, user_agent: str, max_rps: float = 8.0, retries: int = 4):
        if "@" not in user_agent:
            sys.exit("User-Agent must include a contact email (SEC requirement).")
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self.min_interval = 1.0 / max_rps
        self.retries = retries
        self._last = 0.0

    def get(self, url: str, **kw) -> requests.Response:
        for attempt in range(self.retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            r = self.s.get(url, timeout=30, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.retries:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r
        raise RuntimeError(f"unreachable: {url}")


# ---------------------------------------------------------------------------
# Step 1-2: full-text search -> one hit per filing
# ---------------------------------------------------------------------------

@dataclass
class FilingHit:
    adsh: str            # accession number, dashed
    cik: str             # zero-padded, primary filer
    filer_name: str
    file_date: str
    filename: str        # primary document file name
    matched_queries: list[str] = field(default_factory=list)

    @property
    def folder_url(self) -> str:
        return f"{ARCHIVES}/{int(self.cik)}/{self.adsh.replace('-', '')}"

    @property
    def doc_url(self) -> str:
        return f"{self.folder_url}/{self.filename}"


def search_filings(client: EdgarClient, query: str, start: str, end: str) -> Iterator[dict]:
    offset = 0
    while True:
        params = {"q": query, "forms": FORM, "dateRange": "custom",
                  "startdt": start, "enddt": end, "from": offset}
        data = client.get(EFTS_URL, params=params).json()
        hits = data.get("hits", {}).get("hits", [])
        total = data.get("hits", {}).get("total", {}).get("value", 0)
        if offset == 0 and total >= EFTS_MAX_RESULTS:
            print(f"  ! {query}: {total}+ hits, results capped. Narrow the date range.")
        yield from hits
        offset += len(hits)
        if not hits or offset >= min(total, EFTS_MAX_RESULTS):
            break


def collect_hits(client: EdgarClient, start: str, end: str) -> dict[str, FilingHit]:
    """Union of all queries, deduped to one primary document per accession number."""
    by_adsh: dict[str, FilingHit] = {}
    for q in QUERIES:
        n = 0
        for h in search_filings(client, q, start, end):
            src = h.get("_source", {})
            adsh = src.get("adsh")
            hit_id = h.get("_id", "")
            if not adsh or ":" not in hit_id:
                continue
            filename = hit_id.split(":", 1)[1]
            # Skip exhibits; keep the document typed as the form itself
            if src.get("file_type") and src["file_type"] != FORM:
                continue
            n += 1
            if adsh in by_adsh:
                if q not in by_adsh[adsh].matched_queries:
                    by_adsh[adsh].matched_queries.append(q)
                continue
            by_adsh[adsh] = FilingHit(
                adsh=adsh,
                cik=src["ciks"][0],
                filer_name=src.get("display_names", [""])[0].split("(")[0].strip(),
                file_date=src.get("file_date", ""),
                filename=filename,
                matched_queries=[q],
            )
        print(f"  {q}: {n} primary-doc hits")
    return by_adsh


# ---------------------------------------------------------------------------
# Step 3: SGML header -> series / class / ticker
# ---------------------------------------------------------------------------

@dataclass
class SeriesInfo:
    series_id: str
    series_name: Optional[str]
    class_id: Optional[str]
    class_name: Optional[str]
    ticker: Optional[str]


GENERIC_CLASS_NAME = re.compile(
    r"^(?:etf |common |class [a-z0-9]+ )?shares?$|^class [a-z0-9]+$|^(?:investor|institutional)( class)?$", re.I
)


def best_fund_name(class_name: Optional[str], series_name: Optional[str]) -> Optional[str]:
    """Class names are sometimes placeholders like 'Shares'; fall back to the series name."""
    if class_name and not GENERIC_CLASS_NAME.match(class_name.strip()):
        return class_name
    return series_name or class_name


def _tag(block: str, tag: str) -> Optional[str]:
    m = re.search(rf"<{tag}>[ \t]*([^\n<]+)", block)
    return m.group(1).strip() if m else None


def parse_header(sgml: str) -> tuple[Optional[str], list[SeriesInfo]]:
    """Return (trust_name, one SeriesInfo per series/class in the filing)."""
    trust = _tag(sgml, "COMPANY-CONFORMED-NAME")
    out: list[SeriesInfo] = []
    for sblock in re.split(r"<SERIES>", sgml)[1:]:
        sblock = sblock.split("</SERIES>")[0]
        sid = _tag(sblock, "SERIES-ID")
        if not sid:
            continue
        sname = _tag(sblock, "SERIES-NAME")
        classes = re.split(r"<CLASS-CONTRACT>", sblock)[1:]
        if not classes:
            out.append(SeriesInfo(sid, sname, None, None, None))
        for cblock in classes:
            cblock = cblock.split("</CLASS-CONTRACT>")[0]
            out.append(SeriesInfo(
                series_id=sid,
                series_name=sname,
                class_id=_tag(cblock, "CLASS-CONTRACT-ID"),
                class_name=_tag(cblock, "CLASS-CONTRACT-NAME"),
                ticker=_tag(cblock, "CLASS-CONTRACT-TICKER-SYMBOL"),
            ))
    return trust, out


def fetch_header(client: EdgarClient, hit: FilingHit) -> str:
    """Try the standalone header file; fall back to the top of the full submission."""
    try:
        return client.get(f"{hit.folder_url}/{hit.adsh}.hdr.sgml").text
    except requests.HTTPError:
        r = client.get(f"{hit.folder_url}/{hit.adsh}.txt", stream=True)
        buf = ""
        for chunk in r.iter_content(chunk_size=16_384, decode_unicode=True):
            buf += chunk if isinstance(chunk, str) else chunk.decode("utf-8", "ignore")
            if "</SEC-HEADER>" in buf or len(buf) > 500_000:
                break
        r.close()
        return buf


# ---------------------------------------------------------------------------
# Step 5: HTML -> extraction-ready text
# ---------------------------------------------------------------------------

def html_to_text(html: str) -> str:
    """Flatten a filing to text. Tables become 'cell | cell' rows so fee tables survive."""
    soup = BeautifulSoup(html, "html.parser")

    # Inline XBRL ships hidden context blocks; drop them and anything display:none
    for el in soup.find_all(["script", "style", "ix:header"]):
        el.decompose()
    for el in soup.find_all(style=re.compile(r"display\s*:\s*none", re.I)):
        el.decompose()

    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            cells = [c for c in cells if c]
            if cells:
                rows.append(" | ".join(cells))
        table.replace_with(soup.new_string("\n[TABLE]\n" + "\n".join(rows) + "\n[/TABLE]\n"))

    for br in soup.find_all("br"):
        br.replace_with("\n")
    for blk in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"]):
        blk.insert_after("\n")

    text = soup.get_text()
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Step 4 + 6: one row per fund, latest filing wins
# ---------------------------------------------------------------------------

@dataclass
class UniverseRow:
    # Matches schema.FilingMetadata
    cik: str
    series_id: str
    class_id: Optional[str]
    trust_name: Optional[str]
    accession_number: str
    form_type: str
    filing_date: str
    source_url: str
    # Header-derived fund identity (cross-checks the LLM's fund_name / ticker)
    fund_name: Optional[str]
    series_name: Optional[str]
    ticker: Optional[str]
    # Pipeline bookkeeping
    funds_in_filing: int
    matched_queries: str
    text_path: str


def build_universe(client: EdgarClient, hits: dict[str, FilingHit]) -> list[UniverseRow]:
    latest: dict[str, UniverseRow] = {}
    for i, hit in enumerate(sorted(hits.values(), key=lambda h: h.file_date), 1):
        try:
            trust, series = parse_header(fetch_header(client, hit))
        except requests.RequestException as e:
            print(f"  ! header failed {hit.adsh}: {e}")
            continue
        if not series:
            print(f"  ! no series in header {hit.adsh} ({hit.filer_name})")
            continue
        n_series = len({s.series_id for s in series})
        for s in series:
            key = s.class_id or s.series_id
            row = UniverseRow(
                cik=hit.cik,
                series_id=s.series_id,
                class_id=s.class_id,
                trust_name=trust or hit.filer_name,
                accession_number=hit.adsh,
                form_type=FORM,
                filing_date=hit.file_date,
                source_url=hit.doc_url,
                fund_name=best_fund_name(s.class_name, s.series_name),
                series_name=s.series_name,
                ticker=s.ticker,
                funds_in_filing=n_series,
                matched_queries="; ".join(hit.matched_queries),
                text_path=str(DATA_DIR / "text" / f"{hit.adsh}.txt"),
            )
            # Sorted by date ascending, so later filings overwrite earlier ones
            latest[key] = row
        if i % 25 == 0:
            print(f"  headers: {i}/{len(hits)}")
    return sorted(latest.values(), key=lambda r: (r.trust_name or "", r.ticker or ""))


def download_documents(client: EdgarClient, rows: list[UniverseRow]) -> None:
    (DATA_DIR / "raw").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "text").mkdir(parents=True, exist_ok=True)
    done: set[str] = set()
    for r in rows:
        if r.accession_number in done:
            continue
        done.add(r.accession_number)
        text_path = Path(r.text_path)
        if text_path.exists():
            continue  # cached
        try:
            html = client.get(r.source_url).text
        except requests.RequestException as e:
            print(f"  ! download failed {r.accession_number}: {e}")
            continue
        (DATA_DIR / "raw" / f"{r.accession_number}.htm").write_text(html, encoding="utf-8")
        text_path.write_text(html_to_text(html), encoding="utf-8")


def write_outputs(rows: list[UniverseRow]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    dicts = [asdict(r) for r in rows]
    (DATA_DIR / "universe.json").write_text(json.dumps(dicts, indent=2))
    if dicts:
        with open(DATA_DIR / "universe.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(dicts[0].keys()))
            w.writeheader()
            w.writerows(dicts)


# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Build the leveraged/inverse ETF universe from EDGAR 497Ks.")
    ap.add_argument("--user-agent", required=True, help='e.g. "Jeremy Lastname you@email.com"')
    ap.add_argument("--start", default=f"{date.today().year - 1}-{date.today():%m-%d}",
                    help="Search start date (default: 12 months ago)")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--limit", type=int, default=None, help="Cap filings processed (testing)")
    ap.add_argument("--no-download", action="store_true", help="Build universe only")
    args = ap.parse_args()

    client = EdgarClient(args.user_agent)

    print(f"1) Full-text search, {FORM}, {args.start} to {args.end}")
    hits = collect_hits(client, args.start, args.end)
    print(f"   {len(hits)} unique filings")
    if args.limit:
        hits = dict(sorted(hits.items(), key=lambda kv: kv[1].file_date, reverse=True)[: args.limit])

    print("2) Reading headers -> series/class/ticker")
    rows = build_universe(client, hits)
    print(f"   {len(rows)} fund share classes, "
          f"{sum(1 for r in rows if r.funds_in_filing > 1)} from multi-fund filings")

    if not args.no_download:
        print("3) Downloading + converting documents")
        download_documents(client, rows)

    write_outputs(rows)
    print(f"Done -> {DATA_DIR / 'universe.csv'}")


if __name__ == "__main__":
    main()
