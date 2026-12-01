# ETF Filing Parser
**[Live site →](https://jdwyer76.github.io/etf-filing-parser/)**
**Every leveraged and inverse ETF in the US, read from its SEC prospectus by an LLM, with a receipt for every number.**

Fee tables tell you what a leveraged ETF charges. The footnotes sometimes tell you what it actually costs. This project reads both, for all 518 trading leveraged and inverse ETFs, and turns them into a dataset you can audit field by field.

| | |
|---|---|
| Funds extracted | **518** trading ETFs (from 944 filings) |
| Cost | **$49** for the full universe, **9.5¢** per filing |
| Automated checks passed | **98%** of funds (the other 2% sit in a review queue, each with a known cause) |
| Hand-labeled accuracy | **XX%** field-level, 40 funds, 20 fields <!-- TODO: from data/eval/history.csv --> |
| Build cost | **~$70** across 6 prompt versions |

---

## What the data shows

**The cost the fee table doesn't show.** 66 funds (14%) disclose an indirect cost of their swaps in a footnote, outside the fee table and the expense example. The largest:

| Fund | Indirect swap cost | Headline expense ratio | Basis |
|---|---|---|---|
| MSOX | 6.96% | 0.97% | actual |
| NVDX | 7.47% | 1.05% | estimated |
| TSLT | 6.64% | 1.05% | estimated |

Only 6 of those 66 are actual costs. The other 60 are issuer estimates, often one boilerplate figure reused across a fund family. Comparing the two as if they meant the same thing would mislead anyone using the data, so the dataset tags every figure with its basis.

**Single stocks took over.** 283 of 475 daily leveraged and inverse funds (60%) track a single company. Swaps are nearly universal (467 funds). Futures cluster at index-based issuers.

**More than half the fee tables have no "net" line.** 254 funds end at total operating expenses, with no waiver row. The headline ratio is derived: net where it exists, gross where it doesn't. Median: **1.01%**.

**30% of the registered universe isn't trading yet.** 222 of 740 ETF filings have no ticker on EDGAR.

**Not everything that sounds leveraged is.** 43 of 518 funds matched leveraged-fund language but target something else, like "2x the income from selling options." The model tagged them out of the universe on its own.

---

## How it works

```
EDGAR full-text search ─► SGML headers ─► classify ─► LLM extraction ─► checks ─► eval
   (497K filings)        (series, ticker)  (ETF vs     (schema-forced   (rules,    (hand
                                           mutual fund)  tool call)      grounding)  labels)
```

1. **`fetch.py`** finds 497K summary prospectuses with leveraged/inverse phrasing, reads each filing's SEC header for series ID, class ID, and ticker, and converts the HTML to text with fee tables kept as rows.
2. **`classify_universe.py`** drops mutual funds and insurance funds by looking for Creation Unit language. 944 rows become 740 ETFs.
3. **`extract.py`** sends each prospectus to Claude with the schema as a tool the model must fill in, validates the result, and retries once on schema errors.
4. **Checks** run on every record. Every flag is `review` (a human should look) or `info` (expected or explained).
5. **`evaluate.py`** scores the current extractions against hand labels, by field, issuer, and model confidence.

### No value without a receipt

Every extracted field carries the value, a **verbatim quote** from the filing, the section it came from, and a confidence level. Every empty field carries a reason: not disclosed, not applicable, or referenced elsewhere.

Then the pipeline checks the receipts:

- **Grounding.** Every quote must exist in the filing. Every fee must appear in its quote. Every date must be supported by its quote. This caught the model supplying fund inception dates from its own background knowledge when the filing didn't state them. The dates may even have been right. They were still rejected.
- **Arithmetic.** Fee lines must sum to gross. Gross minus waiver must equal net. Net can only exceed the cap when the cap's own exclusions explain the gap.
- **Identity.** Ticker and fund name are compared against EDGAR's header, which the model never sees.
- **Universe.** Anything that isn't a multiple of a daily return is tagged out of universe.

The model extracts. Code does the math. EDGAR supplies identity. Keeping those jobs separate is what makes each one checkable.

---

## Six versions, each one earned

Every record is stamped with the prompt and schema version that produced it. Each version came from a specific filing that broke an assumption.

| Version | What broke | Fix |
|---|---|---|
| 0.1 | Baseline: identity, exposure, fee table | — |
| 0.2 | MSOX's waiver ran "one year from the date of this prospectus," and a 6.96% swap cost sat in a footnote | Relative dates, expense cap, indirect swap cost, ETF as an underlying |
| 0.3 | GraniteShares caps exclude interest and swap costs, and their indirect costs are estimates | Cap exclusions, actual vs. estimated basis, nonstandard fee rows, flag severity |
| 0.4 | YieldBOOST funds target "3x the income from selling options" | Objective type, so non-leveraged funds tag themselves out |
| 0.5 | The model added a day to "July 2009" and spliced two passages into one quote | Grounding checks, never add precision, quotes must be contiguous |
| 0.6 | Hand labeling: the model listed every instrument a fund *may* use, and returned a former fund name | Primary vs. permitted instruments, current-name rule |

Just as many fixes were to the **checks**, not the model: generic EDGAR class names ("Shares"), "ETF" vs. "Shares" suffixes, `&amp;` and `(R)` in headers, fee tables that print "None" for zero, and quotes split by a page footer. Telling a model error apart from a check error is what keeps the review queue worth reading.

---

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
echo "ANTHROPIC_API_KEY=your-key" > .env

python fetch.py --user-agent "Your Name you@email.com"   # build the universe from EDGAR
python classify_universe.py                               # keep ETFs only
python extract.py --has-ticker                            # extract trading funds
python findings.py                                        # market-level summary
python cost_report.py                                     # tokens and cost per filing
```

Useful flags on `extract.py`:

| Flag | Does |
|---|---|
| `--sample 25 --seed 7` | Repeatable random sample |
| `--ticker MSOX` | One fund |
| `--recheck` | Re-run checks on saved records, no API calls |
| `--model claude-haiku-5-5` | Compare a cheaper model |

Records from an older prompt version are re-extracted automatically.

### Evaluation

```bash
python make_labels.py   # stratified sample, pre-filled with the model's answers
# label data/eval/labels.csv: verdict = ok / wrong, correct_value if wrong
python evaluate.py      # accuracy by field, issuer, and confidence; appends to history.csv
```

---

## Repo layout

```
schema.py               Field schema, provenance wrapper, rule checks
extraction_prompt.md    Versioned system prompt with changelog
fetch.py                EDGAR search, headers, HTML-to-text
classify_universe.py    ETF / mutual fund / insurance fund filter
extract.py              LLM extraction, retries, header and grounding checks
findings.py             Dataset summary -> data/findings.json
make_labels.py          Labeling sheet builder
evaluate.py             Scores extractions against labels
cost_report.py          Token and cost reporting
data/
  universe.json         ETF universe (trading and pre-launch)
  extracted/            One JSON record per fund
  eval/                 Labels, results, accuracy history
  runs.csv              Every extraction run: tokens, retries, reasons
```

---

## Limits

- **497K summary prospectuses only.** Multi-fund 485BPOS filings and '33 Act commodity and crypto pools (S-1 / 424B) need their own parsers.
- **Counterparties are mostly missing.** Summary prospectuses rarely name them. N-PORT holdings will fill this in.
- **"Expiring" waivers usually renew.** 185 waivers end within 12 months, but most are one-year agreements that issuers roll forward each year.
- **Indirect costs aren't comparable across issuers.** Most are estimates, and many issuers don't disclose one at all.

## Next

- **Change detection:** diff each fund's filings over time and flag fee changes, waiver renewals, renames, and instrument shifts.
- **Cross-source validation:** XBRL fee tables and N-PORT holdings as ground truth at full scale.
- **Batch API:** halves the cost of a full refresh, from ~$49 to ~$25.

---

Built by Jeremy Dwyer. Companion to the leveraged ETF simulator https://jdwyer76.github.io/leveraged-etf-simulator/, which models what these costs do to returns over time.
