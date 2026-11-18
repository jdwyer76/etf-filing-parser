"""
ETF Filing Parser — v1 field schema
Universe: leveraged and inverse ETFs (1940 Act funds, 497K summary prospectus)

Design rules
- Every LLM-extracted value is wrapped in Extracted[T]: value + verbatim source quote
  + section + confidence. No value without provenance.
- EDGAR metadata (CIK, series/class IDs, accession, dates) comes from the filing index,
  never from the LLM.
- The model extracts what is stated. It does not compute. Derived checks run afterward
  in run_checks().
- Percentages are stored in percent units as printed in the fee table: 0.95 means 0.95%.
"""

from __future__ import annotations

import json
from datetime import date
from enum import Enum
from typing import Generic, Optional, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")

SCHEMA_VERSION = "0.5.0"


# ---------------------------------------------------------------------------
# Provenance wrapper
# ---------------------------------------------------------------------------

class Confidence(str, Enum):
    high = "high"      # stated explicitly, unambiguous
    medium = "medium"  # stated, but wording required interpretation
    low = "low"        # ambiguous, conflicting, or partially stated


class NotFoundReason(str, Enum):
    not_disclosed = "not_disclosed"            # searched the text; not there
    not_applicable = "not_applicable"          # field doesn't apply to this fund
    referenced_elsewhere = "referenced_elsewhere"  # text points to SAI / other doc


class Extracted(BaseModel, Generic[T]):
    value: Optional[T] = Field(None, description="Extracted value, or null if not found.")
    source_quote: Optional[str] = Field(
        None, description="Verbatim span from the filing supporting the value (max ~40 words)."
    )
    section: Optional[str] = Field(
        None, description="Prospectus section, e.g. 'Investment Objective', 'Fees and Expenses'."
    )
    confidence: Optional[Confidence] = None
    not_found_reason: Optional[NotFoundReason] = Field(
        None, description="Required when value is null."
    )


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class UnderlyingType(str, Enum):
    equity_index = "equity_index"
    single_stock = "single_stock"
    etf = "etf"                    # tracks a single ETF, e.g. 2x an affiliated fund
    fixed_income = "fixed_income"
    commodity = "commodity"
    currency = "currency"
    volatility = "volatility"
    crypto = "crypto"
    other = "other"


class ObjectiveType(str, Enum):
    daily_return_multiple = "daily_return_multiple"  # 2x / -1x / 3x the daily return of X
    income_strategy = "income_strategy"              # e.g. a multiple of option-selling income
    other = "other"                                  # anything else (volatility premium, etc.)


class Direction(str, Enum):
    long = "long"
    inverse = "inverse"


class ResetFrequency(str, Enum):
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"
    quarterly = "quarterly"
    other = "other"


class Instrument(str, Enum):
    swaps = "swaps"
    futures = "futures"
    options = "options"
    forwards = "forwards"
    direct_holdings = "direct_holdings"
    other_etfs = "other_etfs"
    other = "other"


class WaiverType(str, Enum):
    contractual = "contractual"
    voluntary = "voluntary"


class IndirectCostBasis(str, Enum):
    actual = "actual"        # "was 6.96% for the most recent fiscal year"
    estimated = "estimated"  # "is estimated to be 1.45% for the fiscal year ending ..."


class CapExclusion(str, Enum):
    acquired_fund_fees = "acquired_fund_fees"
    interest = "interest"
    brokerage = "brokerage"
    taxes = "taxes"
    derivative_costs = "derivative_costs"        # swap/option fees, derivative instrument costs
    short_sale_expenses = "short_sale_expenses"
    distribution_12b1 = "distribution_12b1"
    reorganization = "reorganization"
    extraordinary = "extraordinary"
    capitalized_expenses = "capitalized_expenses"
    other = "other"


class FeeLine(BaseModel):
    label: str = Field(description="Row label as printed, e.g. 'Recoupment of previously waived expenses'.")
    pct: float


# ---------------------------------------------------------------------------
# Field groups (LLM-extracted)
# ---------------------------------------------------------------------------

class Exposure(BaseModel):
    objective_statement: Extracted[str] = Field(
        description="The fund's investment objective, verbatim."
    )
    objective_type: Extracted[ObjectiveType] = Field(
        description="Whether the objective is a multiple of an asset's daily return, "
                    "an income strategy, or something else."
    )
    underlying_reference: Extracted[str] = Field(
        description="Name of the index, stock, or asset the fund tracks."
    )
    underlying_type: Extracted[UnderlyingType]
    leverage_multiple: Extracted[float] = Field(
        description="Magnitude only, always positive. '-200%' and 'two times the inverse' are both 2.0."
    )
    direction: Extracted[Direction]
    reset_frequency: Extracted[ResetFrequency]


class Costs(BaseModel):
    management_fee_pct: Extracted[float]
    distribution_12b1_pct: Extracted[float]
    other_expenses_pct: Extracted[float]
    acquired_fund_fees_pct: Extracted[float]
    total_gross_expense_pct: Extracted[float]
    other_fee_lines: Extracted[list[FeeLine]] = Field(
        description="Fee table rows that don't fit the standard fields above (e.g. recoupment). "
                    "These count toward the gross total."
    )
    expense_cap_pct: Extracted[float] = Field(
        description="The level net expenses are capped at in the waiver footnote, e.g. 0.95. "
                    "Caps usually exclude items like acquired fund fees, so net can sit above it."
    )
    cap_exclusions: Extracted[list[CapExclusion]] = Field(
        description="Cost categories the expense cap excludes, from the waiver footnote."
    )
    indirect_swap_cost_pct: Extracted[float] = Field(
        description="Indirect cost of swaps or referenced assets disclosed in a footnote but NOT "
                    "included in the fee table, e.g. 'was 6.96% for the most recent fiscal year'."
    )
    indirect_cost_basis: Extracted[IndirectCostBasis]
    indirect_cost_period_end: Extracted[date] = Field(
        description="End of the fiscal year the indirect cost refers to, if a date is given."
    )
    fee_waiver_pct: Extracted[float] = Field(
        description="Waiver/reimbursement as a positive number. Table shows (0.10)% -> 0.10."
    )
    net_expense_pct: Extracted[float]
    waiver_type: Extracted[WaiverType]
    waiver_expiry_date: Extracted[date]


class Implementation(BaseModel):
    primary_instruments: Extracted[list[Instrument]] = Field(
        description="How the fund obtains its leveraged/inverse exposure, per the principal "
                    "strategy. Excludes 'may' alternatives and cash management."
    )
    permitted_instruments: Extracted[list[Instrument]] = Field(
        description="Instruments the fund says it 'may' also use. Informational only."
    )
    swap_counterparties: Extracted[list[str]] = Field(
        description="Only counterparties named in the text. Do not infer."
    )


class FundExtraction(BaseModel):
    """What the LLM returns for one fund."""
    fund_name: Extracted[str]
    ticker: Extracted[str]
    adviser: Extracted[str]
    inception_date: Extracted[date]
    prospectus_date: Extracted[date] = Field(
        description="Date of the summary prospectus, from the cover."
    )
    exposure: Exposure
    costs: Costs
    implementation: Implementation


# ---------------------------------------------------------------------------
# Stored record (metadata + extraction + checks)
# ---------------------------------------------------------------------------

class FilingMetadata(BaseModel):
    """Populated from EDGAR, not the LLM."""
    cik: str
    series_id: Optional[str] = None
    class_id: Optional[str] = None
    trust_name: Optional[str] = None
    accession_number: str
    form_type: str  # 497K, 485BPOS
    filing_date: date
    source_url: str


class FundRecord(BaseModel):
    schema_version: str = SCHEMA_VERSION
    prompt_version: str
    model: str
    extracted_at: str
    metadata: FilingMetadata
    extraction: FundExtraction
    check_flags: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Post-extraction checks (rule layer; cross-source checks vs XBRL / N-PORT come later)
# Severity prefixes: "review:" = a human should look; "info:" = expected or explained.
# ---------------------------------------------------------------------------

STANDARD_LEVERAGE = {1.0, 1.25, 1.5, 2.0, 3.0}

# Reference fields that don't drive any finding. Low confidence here is info, not review.
# Grounding failures (value not in quote, quote not in filing) stay review on every field.
SECONDARY_FIELDS = {
    "inception_date",
    "adviser",
    "exposure.objective_statement",
    "implementation.permitted_instruments",
}
TOLERANCE = 0.011  # fee tables round to 2 decimals

# Exclusions that can legitimately push net expenses above the cap
CAP_GAP_EXPLAINERS = {
    CapExclusion.interest, CapExclusion.brokerage, CapExclusion.taxes,
    CapExclusion.derivative_costs, CapExclusion.short_sale_expenses,
    CapExclusion.distribution_12b1, CapExclusion.extraordinary,
}


def _v(field: Extracted):
    return field.value if field is not None else None


def run_checks(x: FundExtraction) -> list[str]:
    flags: list[str] = []
    c = x.costs

    # Provenance: every non-null value needs a quote; every null needs a reason
    def walk(model: BaseModel, path: str = ""):
        for name, val in model:
            p = f"{path}.{name}" if path else name
            if isinstance(val, Extracted):
                if val.value is not None and not val.source_quote:
                    flags.append(f"review:missing_quote:{p}")
                if val.value is None and val.not_found_reason is None:
                    flags.append(f"review:missing_not_found_reason:{p}")
                if val.confidence == Confidence.low:
                    level = "info" if p in SECONDARY_FIELDS else "review"
                    flags.append(f"{level}:low_confidence:{p}")
            elif isinstance(val, BaseModel):
                walk(val, p)

    walk(x)

    # Fee arithmetic: components (incl. nonstandard rows) sum to gross
    extra = sum(line.pct for line in (c.other_fee_lines.value or []))
    parts = [_v(c.management_fee_pct), _v(c.distribution_12b1_pct),
             _v(c.other_expenses_pct), _v(c.acquired_fund_fees_pct)]
    gross = _v(c.total_gross_expense_pct)
    if gross is not None and all(p is not None for p in parts):
        total = sum(parts) + extra
        if abs(total - gross) > TOLERANCE:
            flags.append(f"review:fee_components_mismatch:sum={total:.2f},gross={gross:.2f}")

    # Fee arithmetic: gross - waiver = net
    waiver = _v(c.fee_waiver_pct) or 0.0
    net = _v(c.net_expense_pct)
    if gross is not None and net is not None:
        if abs((gross - waiver) - net) > TOLERANCE:
            flags.append(f"review:net_expense_mismatch:gross-waiver={gross - waiver:.2f},net={net:.2f}")

    # Waiver present but no expiry
    if waiver > 0 and c.waiver_expiry_date.value is None:
        flags.append("review:waiver_without_expiry")

    # Net vs. cap: only escalate when the cap's exclusions can't explain the gap
    cap = _v(c.expense_cap_pct)
    affe = _v(c.acquired_fund_fees_pct) or 0.0
    if cap is not None and net is not None and net - cap > affe + TOLERANCE:
        detail = f"net={net:.2f},cap={cap:.2f},affe={affe:.2f}"
        if set(c.cap_exclusions.value or []) & CAP_GAP_EXPLAINERS:
            flags.append(f"info:net_above_cap_explained_by_exclusions:{detail}")
        else:
            flags.append(f"review:net_above_cap:{detail}")

    # Waiver should run past the prospectus date
    p_date, w_date = x.prospectus_date.value, c.waiver_expiry_date.value
    if p_date and w_date and w_date <= p_date:
        flags.append("review:waiver_expires_before_prospectus_date")

    # Indirect cost needs its basis, so actual and estimated figures aren't mixed
    if _v(c.indirect_swap_cost_pct) is not None and c.indirect_cost_basis.value is None:
        flags.append("review:indirect_cost_missing_basis")

    # Universe precision: only daily return multiples belong in this dataset
    obj = x.exposure.objective_type.value
    if obj is not None and obj != ObjectiveType.daily_return_multiple:
        flags.append(f"info:out_of_universe:{obj.value}")

    # Leverage sanity
    lev = _v(x.exposure.leverage_multiple)
    if lev is not None and lev not in STANDARD_LEVERAGE:
        flags.append(f"review:nonstandard_leverage:{lev}")

    # Swaps used but no counterparties named (expected in 497Ks; N-PORT fills this later)
    instruments = x.implementation.primary_instruments.value or []
    if Instrument.swaps in instruments and not x.implementation.swap_counterparties.value:
        flags.append("info:swaps_without_named_counterparties")

    return flags


def extraction_json_schema() -> dict:
    """JSON schema to hand the model (e.g. as a tool's input schema)."""
    return FundExtraction.model_json_schema()


if __name__ == "__main__":
    print(json.dumps(extraction_json_schema(), indent=2))
