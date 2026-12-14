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

# Amount is normally the very last thing on a data line — EXCEPT in the
# Balances section, whose columns are Description | Total amount | Note, so a
# real row like "(L) Escrow   ($1,000.00)   Escrow" has free text (the Note)
# AFTER the amount. The optional trailing group here allows that short
# alpha-only note without breaking the "amount is the last NUMBER on the
# line" assumption the rest of the module (and the Deductions/Other Pay rows,
# which have no such trailing column) relies on — a second dollar figure
# earlier on the same line (e.g. a Rate column) still can't match here
# because it isn't immediately followed by only alpha text/whitespace to the
# end of the line.
_AMOUNT_RE = re.compile(r"\(?-?\$?\s?([\d,]+\.\d{2})\)?\s*(?:[A-Za-z][A-Za-z .]{0,40})?\s*$")
_NET_PAY_RE = re.compile(r"^\s*net\s*pay\b", re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"^\s*total\s*:?\s*", re.IGNORECASE)
# Vendor/export boilerplate that can appear between the last real content of
# one statement and the next (or at the very end of the file) — never a data
# row, never part of a wrapped description, so it's dropped outright rather
# than buffered (buffering it used to glue it onto whatever row came before,
# corrupting that row's amount — see test_sections.py).
_NOISE_LINE_RE = re.compile(r"^\s*powered\s+by\b", re.IGNORECASE)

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
    # Shorter variant of the Deductions/Other Pay column header seen without a
    # Balances-style Note column (e.g. a plain "Description   Total amount").
    # Matched as its own exact-ish marker (not merely a substring of the
    # "...note" marker above) so a real data row that happens to start with
    # the word "Description" is never mistaken for this header — real charge
    # labels don't start that way, so this is safe.
    "description total amount",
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
    # "Se.{1,2}lement" (not a literal "Settlement") because some carrier PDFs
    # embed a subsetted font where the "tt" pair is collapsed into a single
    # ligature glyph mapped to a private-use Unicode codepoint on text
    # extraction (e.g. "Selement:" instead of "Settlement:") — a real
    # export hit this (Uni Trans LLC's statements), which silently emptied
    # rawTextByStatement for every one of that carrier's statements even
    # though the PDF's text layer was otherwise perfectly readable.
    "statement_id": r"Se.{1,2}lement:\s*(\S+)",
    "batch_id": r"Batch ID:\s*(\S+)",
    "driver_name": r"Driver:\s*(.+?)\s+Unit Number:",
    "unit_number": r"Unit Number:\s*(\S+)",
    "statement_date": r"Statement Date:\s*(\S+)",
    "period_start": r"Period Start:\s*(\S+)",
    "period_end": r"Period End:\s*(\S+)",
    "check_date": r"Check Date:\s*(\S+)",
    "pay_to": r"Pay to:\s*([^\n]+)",
}
# Real statements indent this summary block ("  Earnings:   $4,730.00  Pay
# to:   BTK TRANSPORT LLC") and, because pdftotext -layout lays side-by-side
# columns out on one physical line, the Earnings/Reimbursements lines often
# carry the unrelated "Pay to: ..." text right after the amount. The old
# `^Earnings:...$` form required BOTH no leading indent AND nothing after the
# amount, so it silently matched nothing on a real statement — leading
# whitespace is now allowed and the end anchor is dropped (the number right
# after the label is taken regardless of what follows on the line).
_HEADER_AMOUNT_PATTERNS = {
    # Negative figures print as "($4,846.66)" — parenthesis BEFORE the dollar
    # sign — not "$(...)"; the pattern order has to match that.
    "earnings": r"^\s*Earnings:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
    "advances": r"^\s*Advances:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
    "reimbursements": r"^\s*Reimbursements:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
    "deductions": r"^\s*Deductions:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
    "other_pay": r"^\s*Other pay:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
    "net_pay": r"^\s*Net Pay:\s*\(?\$?-?([\d,]+\.\d{2})\)?",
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


# A real weekly upload is almost always a BATCH file — one PDF/export
# covering every driver, not one statement per file. parse_statement_text()
# above only ever reads ONE statement's worth of text at a time (it has no
# concept of "this statement ended, a new one started"), so a combined export
# has to be split into one raw-text chunk per statement BEFORE it reaches
# that function.
#
# The boundary is each statement's "Statement Date:" line, NOT its
# "Settlement:" line a few lines further down. On a real export, pdftotext
# -layout puts the company letterhead and "Statement Date:" on the very
# first physical line of each statement block (side-by-side columns
# flattened onto one line); "Settlement:" only appears several lines later,
# after the letterhead/address/title block. Splitting at "Settlement:"
# instead would leave that entire letterhead block (plus the PREVIOUS
# statement's trailing noise, e.g. "Powered by datatruck.io") stuck onto the
# tail of the wrong chunk, where it can get glued onto that chunk's last
# parsed row (see test_sections.py — this is what originally corrupted the
# last Balances row's amount). The statement_id itself is still pulled from
# "Settlement:" by parse_statement_header() once each chunk is isolated, via
# split_statements_with_ids() below.
_STATEMENT_BOUNDARY_RE = re.compile(r"^.*Statement Date:\s*\S+.*$", re.IGNORECASE | re.MULTILINE)


def split_statements_by_header(full_text: str) -> list[str]:
    """Splits a combined multi-statement export into one raw-text chunk per
    statement. If no "Statement Date:" line is found anywhere (a
    single-statement file, or a carrier format that doesn't print this
    label), the whole text is returned as one chunk — today's
    single-statement behavior, unchanged."""
    text = full_text or ""
    matches = list(_STATEMENT_BOUNDARY_RE.finditer(text))
    if not matches:
        return [text] if text.strip() else []
    chunks = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunks.append(text[start:end])
    return chunks


def split_statements_with_ids(full_text: str) -> dict[str, str]:
    """Returns {statement_id: raw_text_chunk} for every statement recognized
    in a combined export. A chunk whose "Settlement:" line couldn't be parsed
    into a statement_id is skipped — there's no reliable way to match it to a
    specific statement record, so it's left out rather than guessed."""
    out: dict[str, str] = {}
    for chunk in split_statements_by_header(full_text):
        sid = parse_statement_header(chunk).get("statement_id")
        if sid:
            out[sid] = chunk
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

        if _NOISE_LINE_RE.match(line):
            continue  # vendor boilerplate (e.g. "Powered by datatruck.io") — never buffered, never a row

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
