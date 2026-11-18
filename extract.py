"""
ETF Filing Parser — extraction runner (step 3)

For each fund in data/universe.json:
  1. Load the converted 497K text
  2. Send it to Claude with the FundExtraction schema as a forced tool call
  3. Validate against the Pydantic schema (one retry with the errors if it fails)
  4. Run rule checks + cross-check ticker/name against the EDGAR header
  5. Save a FundRecord to data/extracted/<id>.json and log tokens to data/runs.csv

Usage
  python extract.py --limit 5                 # first few funds
  python extract.py --ticker DDTX             # one fund
  python extract.py --model claude-haiku-5-5  # cheaper model for comparison
  python extract.py --force                   # re-extract even if a record exists
  python extract.py --has-ticker --sample 25  # random 25 funds that are trading
  python extract.py --sample 25 --seed 7      # different random draw
  python extract.py --recheck                 # re-run checks on saved records, no API calls

Needs ANTHROPIC_API_KEY in a .env file in this folder (gitignored).
"""

from __future__ import annotations

import argparse
import copy
import csv
import html
import json
import random
from datetime import date
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from schema import Confidence, Extracted, FilingMetadata, FundExtraction, FundRecord, run_checks

DATA_DIR = Path("data")
OUT_DIR = DATA_DIR / "extracted"
RUN_LOG = DATA_DIR / "runs.csv"
PROMPT_FILE = Path("extraction_prompt.md")
TOOL_NAME = "record_fund_extraction"
DEFAULT_MODEL = "claude-sonnet-5-5"


# ---------------------------------------------------------------------------
# Prompt + tool setup
# ---------------------------------------------------------------------------

def load_prompt() -> tuple[str, str, str]:
    """Return (prompt_version, system_prompt, user_template) from extraction_prompt.md."""
    md = PROMPT_FILE.read_text(encoding="utf-8")
    version = re.search(r"Extraction Prompt\s+.\s+v([\d.]+)", md)
    system = re.search(r"## System prompt\s*\n(.*?)\n---", md, re.S)
    user = re.search(r"## User message template.*?```\n(.*?)```", md, re.S)
    if not (version and system and user):
        sys.exit("Couldn't parse extraction_prompt.md. Check the section headings.")
    return version.group(1), system.group(1).strip(), user.group(1).strip()


def inline_refs(schema: dict) -> dict:
    """Resolve Pydantic's $defs/$ref into one flat schema for the tool definition."""
    defs = schema.get("$defs", {})

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return resolve(copy.deepcopy(defs[name]))
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(x) for x in node]
        return node

    return resolve(schema)


def build_tool() -> dict:
    return {
        "name": TOOL_NAME,
        "description": "Record the structured fields extracted from one fund's summary prospectus.",
        "input_schema": inline_refs(FundExtraction.model_json_schema()),
    }


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def call_model(client, model: str, system: str, tool: dict, messages: list):
    """Let the model pick the tool (some models reject forced tool_choice).
    If it answers in text instead, nudge it once."""
    def create(msgs):
        return client.messages.create(
            model=model,
            max_tokens=8192,
            system=system,
            tools=[tool],
            tool_choice={"type": "auto"},
            messages=msgs,
        )

    resp = create(messages)
    responses, nudged = [resp], False
    block = next((b for b in resp.content if b.type == "tool_use"), None)
    if block is None:
        nudged = True
        messages = messages + [
            {"role": "assistant", "content": resp.content},
            {"role": "user", "content": f"Call {TOOL_NAME} now with your extraction. No other text."},
        ]
        resp = create(messages)
        responses.append(resp)
        block = next((b for b in resp.content if b.type == "tool_use"), None)
    if block is None:
        raise ExtractionFailed(["no_tool_call"], responses)
    return block, responses, nudged


class ExtractionFailed(Exception):
    def __init__(self, reasons: list[str], responses: list):
        super().__init__("; ".join(reasons))
        self.reasons, self.responses = reasons, responses


def summarize_validation_error(e: ValidationError) -> str:
    """Compact, loggable list of the fields that failed, e.g.
    'schema:costs.waiver_expiry_date.value(date_from_datetime_parsing)'."""
    parts = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"])
        parts.append(f"{loc}({err['type']})")
    unique = sorted(set(parts))
    more = f"+{len(unique) - 4} more" if len(unique) > 4 else ""
    return "schema:" + "|".join(unique[:4]) + more


def extract_one(client, model: str, system: str, user_msg: str, tool: dict):
    """Returns (FundExtraction, responses, retry reasons). One retry on schema errors.
    Reasons are logged so retry patterns can be diagnosed later."""
    messages = [{"role": "user", "content": user_msg}]
    reasons: list[str] = []
    block, responses, nudged = call_model(client, model, system, tool, messages)
    if nudged:
        reasons.append("no_tool_call")
    resp = responses[-1]
    try:
        return FundExtraction.model_validate(block.input), responses, reasons
    except ValidationError as e:
        reasons.append(summarize_validation_error(e))
        messages += [
            {"role": "assistant", "content": resp.content},
            {"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": block.id,
                "is_error": True,
                "content": f"Schema validation failed. Fix these and call the tool again:\n{e}",
            }]},
        ]
        block, more, nudged = call_model(client, model, system, tool, messages)
        responses += more
        if nudged:
            reasons.append("no_tool_call")
        try:
            return FundExtraction.model_validate(block.input), responses, reasons
        except ValidationError as e2:
            reasons.append("final_" + summarize_validation_error(e2))
            raise ExtractionFailed(reasons, responses)


GENERIC_NAME = re.compile(
    r"^(?:etf |common |class [a-z0-9]+ )?shares?$|^class [a-z0-9]+$|^(?:investor|institutional)( class)?$", re.I
)


def header_checks(x: FundExtraction, row: dict) -> list[str]:
    """Compare LLM output to EDGAR header identity. Free ground truth."""
    flags = []
    t_llm, t_hdr = (x.ticker.value or "").upper(), (row.get("ticker") or "").upper()
    if t_hdr and t_llm and t_llm != t_hdr:
        flags.append(f"review:ticker_mismatch:llm={t_llm},header={t_hdr}")

    def norm(s):
        # Decode HTML entities (&amp; &nbsp;), drop trademark marks, lowercase, drop
        # punctuation, and ignore trailing "Shares"/"ETF"/"Fund" suffixes
        s = html.unescape(s or "").replace("\xa0", " ")
        s = re.sub(r"\(\s*(?:r|tm)\s*\)|[®™]", "", s, flags=re.I)
        s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
        s = re.sub(r"\s+", " ", s).strip()
        s = re.sub(r"(?:\s+(?:shares|etf|fund))+$", "", s)
        return s.replace(" ", "")

    header_names = [n for n in (row.get("fund_name"), row.get("series_name"))
                    if n and not GENERIC_NAME.match(n.strip())]
    n_llm = norm(x.fund_name.value)
    if not header_names:
        if n_llm:
            flags.append("info:header_name_generic_model_filled")
    elif n_llm and not any(norm(h) in n_llm or n_llm in norm(h) for h in header_names):
        flags.append("review:fund_name_mismatch_vs_header")
    return flags


def _squash(s: str) -> str:
    """Lowercase, letters and digits only. Makes quote matching immune to spacing,
    smart quotes, symbols, and line breaks inside words."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


MAX_GAP_TOTAL = 200   # squashed chars of interruption allowed inside one quote
MAX_GAP_COUNT = 2     # e.g. a page footer landing mid-sentence


def _found_with_gaps(piece: str, text: str) -> bool:
    """Match a quote word by word, allowing a couple of short interruptions
    (page headers/footers that land mid-sentence in converted text)."""
    words = [w for w in re.findall(r"[a-z0-9]+", piece.lower())]
    if not words:
        return True
    start = text.find(words[0])
    while start != -1:
        pos, total, count, ok = start + len(words[0]), 0, 0, True
        for w in words[1:]:
            idx = text.find(w, pos)
            if idx < 0:
                ok = False
                break
            gap = idx - pos
            if gap:
                total, count = total + gap, count + 1
                if total > MAX_GAP_TOTAL or count > MAX_GAP_COUNT:
                    ok = False
                    break
            pos = idx + len(w)
        if ok:
            return True
        start = text.find(words[0], start + 1)
    return False


def grounding_checks(x: FundExtraction, filing_text: str) -> list[str]:
    """Every quote must exist in the filing; numbers and dates must appear in their quote."""
    flags = []
    text = _squash(filing_text)

    def walk(model, path=""):
        for name, f in model:
            p = f"{path}.{name}" if path else name
            if isinstance(f, Extracted):
                check(f, p)
            elif isinstance(f, BaseModel):
                walk(f, p)

    def check(f: Extracted, path: str):
        if f.value is None or not f.source_quote:
            return
        # 1. Quote exists in the filing (ellipses allowed between pieces)
        raw_pieces = [p for p in re.split(r"\.\.\.|…", f.source_quote) if len(_squash(p)) >= 8]
        exact = all(_squash(p) in text for p in raw_pieces)
        if not exact:
            if all(_squash(p) in text or _found_with_gaps(p, text) for p in raw_pieces):
                flags.append(f"info:quote_matched_across_break:{path}")
            else:
                flags.append(f"review:quote_not_in_filing:{path}")
                return
        q = f.source_quote
        # 2. Fee percentages appear in their quote
        if path.startswith("costs.") and isinstance(f.value, float):
            forms = {f"{f.value:.2f}", f"{f.value:g}", f"{f.value:.2f}".lstrip("0")}
            zero_ok = f.value == 0 and re.search(r"\bnone\b|—|–|(?<![\d.])-(?![\d.])|\bn/?a\b", q, re.I)
            if not zero_ok and not any(s in q for s in forms):
                flags.append(f"review:value_not_in_quote:{path}")
        # 3. Dates: year must appear; a specific day must appear unless the prompt's
        #    partial/relative-date rules applied (those are marked medium confidence)
        if isinstance(f.value, date) and f.confidence != Confidence.medium:
            d = f.value
            if str(d.year) not in q and f"/{d.year % 100:02d}" not in q:
                flags.append(f"review:value_not_in_quote:{path}")
            elif d.day != 1 and not re.search(rf"(?<!\d)0?{d.day}(?!\d)", q):
                flags.append(f"review:value_not_in_quote:{path}")

    walk(x)
    return flags


def recheck(rows: list[dict]) -> None:
    """Recompute flags on saved records. Checks evolve faster than extractions,
    and this costs nothing: no API calls."""
    changed = stale = 0
    for row in rows:
        path = OUT_DIR / f"{record_id(row)}.json"
        if not path.exists():
            continue
        rec = json.loads(path.read_text())
        try:
            x = FundExtraction.model_validate(rec["extraction"])
        except ValidationError:
            stale += 1  # older schema version; needs re-extraction
            continue
        new_flags = run_checks(x) + header_checks(x, row)
        text_path = Path(row["text_path"])
        if text_path.exists():
            new_flags += grounding_checks(x, text_path.read_text(encoding="utf-8"))
        if new_flags != rec.get("check_flags"):
            print(f"{row.get('ticker') or record_id(row)}: {rec.get('check_flags')} -> {new_flags}")
            rec["check_flags"] = new_flags
            path.write_text(json.dumps(rec, indent=2))
            changed += 1
    print(f"\nRechecked. {changed} records changed, {stale} on an old schema (re-extract those).")


def record_id(row: dict) -> str:
    return row.get("class_id") or row["series_id"]


RUN_LOG_HEADER = ["timestamp", "id", "ticker", "model", "prompt_version", "status",
                  "retried", "input_tokens", "output_tokens", "n_flags", "retry_reason"]


def _migrate_run_log() -> None:
    """Older runs.csv files lack retry_reason; add the column without losing history."""
    if not RUN_LOG.exists():
        return
    with open(RUN_LOG, newline="") as f:
        rows = list(csv.reader(f))
    if not rows or rows[0] == RUN_LOG_HEADER:
        return
    with open(RUN_LOG, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(RUN_LOG_HEADER)
        for r in rows[1:]:
            w.writerow(r + [""] * (len(RUN_LOG_HEADER) - len(r)))


def log_run(row: dict, model: str, prompt_version: str, responses, status: str,
            reasons: list[str], n_flags: int) -> None:
    _migrate_run_log()
    new = not RUN_LOG.exists()
    usages = [r.usage for r in responses]
    with open(RUN_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(RUN_LOG_HEADER)
        w.writerow([
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            record_id(row), row.get("ticker"), model, prompt_version, status, bool(reasons),
            sum(u.input_tokens for u in usages), sum(u.output_tokens for u in usages), n_flags,
            " ; ".join(reasons),
        ])


# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Extract fields from 497K text with Claude.")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ticker", help="Run a single fund by ticker")
    ap.add_argument("--force", action="store_true", help="Overwrite existing records")
    ap.add_argument("--has-ticker", action="store_true",
                    help="Only funds with a ticker in the EDGAR header (usually trading)")
    ap.add_argument("--sample", type=int, help="Random sample of N funds (after filters)")
    ap.add_argument("--seed", type=int, default=42, help="Random seed, so samples are repeatable")
    ap.add_argument("--recheck", action="store_true",
                    help="Re-run checks on existing records only (no API calls)")
    args = ap.parse_args()

    rows = json.loads((DATA_DIR / "universe.json").read_text())
    if args.recheck:
        recheck(rows)
        return

    load_dotenv()
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
    prompt_version, system, user_tmpl = load_prompt()
    tool = build_tool()
    if args.ticker:
        rows = [r for r in rows if (r.get("ticker") or "").upper() == args.ticker.upper()]
        if not rows:
            sys.exit(f"No fund with ticker {args.ticker} in universe.json")
    if args.has_ticker:
        rows = [r for r in rows if r.get("ticker")]
    if args.sample:
        rows = random.Random(args.seed).sample(rows, min(args.sample, len(rows)))
    if args.limit:
        rows = rows[: args.limit]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    status_count, flag_count, retry_count = Counter(), Counter(), Counter()

    for i, row in enumerate(rows, 1):
        rid = record_id(row)
        out_path = OUT_DIR / f"{rid}.json"
        label = f"[{i}/{len(rows)}] {row.get('ticker') or rid}"

        if out_path.exists() and not args.force:
            old_version = json.loads(out_path.read_text()).get("prompt_version")
            if old_version == prompt_version:
                print(f"{label} skip (current, v{prompt_version})")
                status_count["skipped"] += 1
                continue
            print(f"{label} re-extracting (v{old_version} -> v{prompt_version})")

        text_path = Path(row["text_path"])
        if not text_path.exists():
            print(f"{label} ! no text file, run fetch.py first")
            status_count["no_text"] += 1
            continue

        filing_text = text_path.read_text(encoding="utf-8")
        user_msg = user_tmpl.format(
            fund_name=row.get("fund_name") or "",
            ticker=row.get("ticker") or "",
            form_type=row["form_type"],
            accession_number=row["accession_number"],
            text=filing_text,
        )

        try:
            extraction, responses, reasons = extract_one(client, args.model, system, user_msg, tool)
        except ExtractionFailed as e:
            print(f"{label} ! failed: {'; '.join(e.reasons)[:200]}")
            status_count["failed"] += 1
            log_run(row, args.model, prompt_version, e.responses, "failed", e.reasons, 0)
            continue
        except anthropic.APIError as e:
            print(f"{label} ! API error: {str(e)[:200]}")
            status_count["failed"] += 1
            log_run(row, args.model, prompt_version, [], "failed", [f"api:{type(e).__name__}"], 0)
            continue

        flags = (run_checks(extraction) + header_checks(extraction, row)
                 + grounding_checks(extraction, filing_text))
        record = FundRecord(
            prompt_version=prompt_version,
            model=args.model,
            extracted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            metadata=FilingMetadata(**{k: row[k] for k in FilingMetadata.model_fields}),
            extraction=extraction,
            check_flags=flags,
        )
        out_path.write_text(record.model_dump_json(indent=2))
        log_run(row, args.model, prompt_version, responses, "ok", reasons, len(flags))
        for r in reasons:
            kind, _, fields = r.partition(":")
            for fld in (fields.split("|") if fields else [""]):
                retry_count[f"{kind}:{fld.split('(')[0]}" if fld else kind] += 1

        status_count["ok"] += 1
        for f in flags:
            flag_count[":".join(f.split(":")[:2])] += 1
        n_review = sum(f.startswith("review:") for f in flags)
        retry_note = f" (retried: {'; '.join(reasons)[:120]})" if reasons else ""
        print(f"{label} ok{retry_note}, {n_review} to review, {len(flags) - n_review} info")

    print("\nSummary:", dict(status_count))
    if retry_count:
        print("Retry reasons:")
        for name, n in retry_count.most_common():
            print(f"  {name}: {n}")
    if flag_count:
        print("Flags:")
        for name, n in flag_count.most_common():
            print(f"  {name}: {n}")


if __name__ == "__main__":
    main()
