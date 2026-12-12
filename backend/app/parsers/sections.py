# ───── Statement Parser Adapter (Phase 2 of the Universal Audit Engine spec) ─────
#
# Rule 11: every statement format gets its own "adapter" that turns raw text
# into ONE standard structure: Earnings / Deductions / Other Pay / Balances.
# The Audit Engine (Phase 3) will only ever read this structure, never raw text.
#
# Rule 4: Balances vs Deductions must never be cross-searched — a charge
# "already applied" (Deductions) and the "still owed" balance for the same
# charge (Balances) must come from two different buckets, never from a free
# substring search across the whole document.
#
# This version is tuned against 4 REAL DataTruck.io settlement PDFs (K&F
# Express LLC and Uni Trans LLC, Nov 2026), not synthetic data. Three things
# those real statements revealed and that this version fixes:
#
# 1. A statement row can wrap across several physical text lines when its
#    description is long (e.g. a Maintenance line citing a work-order note).
#    The dollar amount ends up on its own line, detached from the
#    description that explains it. Naively treating every physical line as
#    its own row shreds a single $2,772.10 Maintenance charge into five
#    meaningless fragments and makes the charge invisible to name-based
#    matching (e.g. the duplicate-charge rule). This version buffers
#    description-only lines and only emits a row once a trailing amount is
#    found, merging the buffered text into that row's description.
#
# 2. Each section ends with its own "Total:" line. That line is a sum, not a
#    data row — counting it as one would double-count that section's total
#    and corrupt any rule that sums a section's rows. It's now captured
#    separately as the section's stated total, not appended to its rows.
#
# 3. The statement's top block (Settlement ID, Driver, Unit Number, Period,
#    Pay To, and the Earnings/Advances/Deductions/Net Pay summary figures)
#    is real, useful metadata — not noise to dump in "unmatched". It's
#    extracted into its own `header` dict.
import re
from dataclasses import dataclass, field

SECTION_TYPES = ("earnings", "deductions", "other_pay", "balances")
# Recognized but not part of the standard 4 — their own stated Total is
# captured (for cross-checking against the Deductions line it backs, e.g.
# "Fuel $581.16" should equal the Fuel Transactions sub-ledger's own total),
# but their individual rows aren't needed at engine level, so they're not
# buffered/merged like the 4 main sections.
_ANCILLARY_SECTION_TYPES = ("fuel_log", "toll_log")

_HEADER_KEYWORDS = {
    "earnings": [
        "gross earnings", "load earnings", "trip earnings", "earnings summary",
        "earnings", "settlement earnings",
    ],
    "deductions": [
        "deductions summary", "deductions", "charges", "fees", "escrow deduction",
    ],
    "other_pay": [
        "other pay", "advances", "advance", "reimbursement", "reimbursements",
        "additional pay", "bonus", "salary adjustment",
    ],
    "balances": [
        "balances", "balance summary", "remaining balance", "escrow balance", "balance",
    ],
    "fuel_log": ["fuel transactions"],
    "toll_log": ["toll transactions"],
}

_AMOUNT_RE = re.compile(r"\(?-?\$?\s?([\d,]+\.\d{2})\)?\s*$")
_NET_PAY_RE = re.compile(r"^\s*net\s*pay\b", re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"^\s*total\s*:?\s*", re.IGNORECASE)

# The table's own column-header row, immediately under a section header (e.g.
# "Deduction type  Date  Description  Quantity  Rate  Total amount"). It has
# no trailing amount, so without this it gets treated as a stray description
# fragment and silently glued onto the FIRST real row of the section — which
# then breaks that row's charge-name matching. Recognized by substring, since
# wording varies slightly by section/driver-pay-type (e.g. "Loaded rate" vs
# "Rate") but these phrases are stable across every real statement seen.
_COLUMN_HEADER_MARKERS = (
    "trip id", "deduction type", "other pay date description",
    "description total amount note", "loaded rate", "load gross", "pu del",
)


def _is_column_header_row(line: str) -> bool:
    norm = re.sub(r"\s+", " ", line.strip()).lower()
    return any(marker in norm for marker in _COLUMN_HEADER_MARKERS)


@dataclass
class ParsedLine:
    raw: str
    amount: float | None


@dataclass
class ParsedSections:
    earnings: list[ParsedLine] = field(default_factory=list)
    deductions: list[ParsedLine] = field(default_factory=list)
    other_pay: list[ParsedLine] = field(default_factory=list)
    balances: list[ParsedLine] = field(default_factory=list)
    net_pay: float | None = None
    unmatched: list[str] = field(default_factory=list)
    section_totals: dict = field(default_factory=dict)   # section_type -> the section's own stated "Total:" amount
    header: dict = field(default_factory=dict)            # statement-level metadata (see parse_statement_header)

    def as_dict(self) -> dict:
        def sec(lines: list[ParsedLine]) -> list[dict]:
            return [{"text": l.raw, "amount": l.amount} for l in lines]
        return {
            "earnings": sec(self.earnings),
            "deductions": sec(self.deductions),
            "other_pay": sec(self.other_pay),
            "balances": sec(self.balances),
            "net_pay": self.net_pay,
            "unmatched": self.unmatched,
            "section_totals": self.section_totals,
            "header": self.header,
        }


def _match_header(line: str) -> str | None:
    """Return the section a line's header phrasing matches, or None. Headerish
    = short, no trailing dollar amount (a data row carrying the same words as
    a header, e.g. "Escrow balance   $900.00", must never be swallowed as a
    repeated header)."""
    if _extract_amount(line) is not None:
        return None
    stripped = line.strip().strip(":").strip()
    if not stripped or len(stripped) > 40:
        return None
    norm = re.sub(r"\s+", " ", stripped).lower()
    for section, keywords in _HEADER_KEYWORDS.items():
        for kw in keywords:
            if norm == kw or norm.startswith(kw + " ") or norm == kw + ":":
                return section
    return None


def _extract_amount(line: str) -> float | None:
    m = _AMOUNT_RE.search(line)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


_HEADER_FIELD_PATTERNS = {
    "statement_id": r"Settlement:\s*(\S+)",
    "batch_id": r"Batch ID:\s*(\S+)",
    "driver_name": r"Driver:\s*(.+?)\s+Unit Number:",
    "unit_number": r"Unit Number:\s*(\S+)",
    "statement_date": r"Statement Date:\s*(\S+)",
    "period_start": r"Period Start:\s*(\S+)",
    "period_end": r"Period End:\s*(\S+)",
    "check_date": r"Check Date:\s*(\S+)",
    "pay_to": r"Pay to:\s*([^\n]+)",
}
_HEADER_AMOUNT_PATTERNS = {
    "earnings": r"^Earnings:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
    "advances": r"^Advances:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
    "reimbursements": r"^Reimbursements:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
    "deductions": r"^Deductions:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
    "other_pay": r"^Other pay:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
    "net_pay": r"^Net Pay:\s*\$?\(?-?([\d,]+\.\d{2})\)?\s*$",
}


def parse_statement_header(raw_text: str) -> dict:
    """Pulls the statement's own identifying metadata and its stated summary
    figures straight out of the raw text — these are the carrier system's own
    numbers (not re-derived from the line-item sections), useful both as
    record-linking metadata (which driver/week/MC this is) and as a
    cross-check target for sums computed from the parsed sections."""
    text = raw_text or ""
    out: dict = {}
    for key, pat in _HEADER_FIELD_PATTERNS.items():
        m = re.search(pat, text)
        if m:
            out[key] = m.group(1).strip()
    for key, pat in _HEADER_AMOUNT_PATTERNS.items():
        m = re.search(pat, text, re.MULTILINE | re.IGNORECASE)
        if m:
            try:
                out[key] = float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    # Company name: the first non-empty line, as long as it isn't itself one
    # of the header fields above (keeps this robust if a format ever starts
    # with something else).
    for line in text.splitlines():
        s = line.strip()
        if s and "Statement Date" not in s and not re.match(r"^\d", s):
            out["company_name"] = s
            break
    return out


def parse_statement_text(raw_text: str) -> ParsedSections:
    """Split a statement's raw extracted text into the standard
    Earnings / Deductions / Other Pay / Balances structure, plus section
    totals and statement-level header metadata. Never reads across section
    boundaries (Rule 4) — a line is only ever filed under whichever header
    most recently appeared above it."""
    result = ParsedSections()
    result.header = parse_statement_header(raw_text)
    current: str | None = None
    pending: list[str] = []   # description lines buffered while waiting for the amount that completes this row

    def flush_pending(extra_line: str | None, amount: float | None):
        """Emit one row combining every buffered description line plus the
        line that finally carried the amount (if any). This is what turns a
        work-order note wrapped across 5 physical lines back into ONE row
        with its amount correctly attached to its own description."""
        nonlocal pending
        parts = pending + ([extra_line] if extra_line else [])
        pending = []
        if not parts and amount is None:
            return None
        text = " ".join(p.strip() for p in parts if p.strip())
        return ParsedLine(raw=text, amount=amount)

    def section_list(sec: str) -> list | None:
        return {"earnings": result.earnings, "deductions": result.deductions,
                "other_pay": result.other_pay, "balances": result.balances}.get(sec)

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        header = _match_header(line)
        if header:
            pending = []  # a new section starts clean — don't bleed a dangling fragment across a boundary
            current = header
            continue

        if _NET_PAY_RE.match(line):
            result.net_pay = _extract_amount(line)
            continue

        if current in _ANCILLARY_SECTION_TYPES:
            if _TOTAL_ROW_RE.match(line):
                amt = _extract_amount(line)
                if amt is not None:
                    result.section_totals[current] = amt
            continue  # individual sub-ledger rows aren't needed at engine level

        if _is_column_header_row(line):
            continue  # the table's own column-header row — never a data row, never part of one

        if _TOTAL_ROW_RE.match(line):
            amt = _extract_amount(line)
            if current and amt is not None:
                result.section_totals[current] = amt
            pending = []  # the section's own total line also closes out any dangling fragment
            continue

        amount = _extract_amount(line)
        if amount is not None:
            parsed = flush_pending(line.strip(), amount)
        elif current in SECTION_TYPES:
            # No amount on this line — could be a genuine row with no amount,
            # or (more often, per the real statements) the start/middle of a
            # wrapped multi-line row. Buffer it; it gets attached to the next
            # line that does carry an amount, or flushed amount-less if the
            # section ends without ever finding one.
            pending.append(line)
            continue
        else:
            parsed = ParsedLine(raw=line.strip(), amount=None)

        if current in SECTION_TYPES:
            section_list(current).append(parsed)
        else:
            result.unmatched.append(parsed.raw)

    if pending:
        leftover = flush_pending(None, None)
        if leftover and current in SECTION_TYPES:
            section_list(current).append(leftover)
        elif leftover:
            result.unmatched.append(leftover.raw)

    return result
