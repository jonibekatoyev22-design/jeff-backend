"""
AI file reader for the Upload Center — Claude reads an uploaded file the way
an accountant would and returns its rows in the exact field names the
frontend's existing import logic (commit*Rows in app.html) already
understands.

Why this exists: the deterministic parsers in routers/files.py only work when
a file is a clean grid with a header row. Real carrier/vendor files often are
not — a weekly settlement PDF has the driver's name and week printed once at
the top, then a loads table, then a deductions section; Excel reports have
title rows, merged cells, subtotal rows, two tables on one sheet. For those
the grid parser returns rows with no driver name on them, and every row fails
to import. Claude can read the whole document, carry the header facts down
onto every row, and separate loads from deductions.

Ground rules (same "zero fabrication" rule as the AI chat):
  * Claude only transcribes what is printed in the file. Missing values come
    back as "" — never guessed.
  * Nothing is saved here. The rows go back to the browser, which runs the
    same matching/validation/approval flow as for any other import (pending
    driver approval, statement-correction review, duplicate checks).
  * Called directly over HTTP (no extra SDK dependency); the API key is read
    from the ANTHROPIC_API_KEY environment variable only.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import logging
import os
import time
from datetime import date, datetime

import httpx

from app.config import settings

logger = logging.getLogger("jeff.ai_extract")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

MAX_TEXT_CHARS = 300_000      # spreadsheet/CSV text sent to the model
MAX_PDF_PAGES = 100           # API limit for a single PDF document block
PDF_CHUNK_PAGES = 80          # page size used when a PDF has to be split and read in parts
MAX_PDF_PAGES_HARD = 400      # even split reading stops here — ask the user to split the file themselves
MAX_OUTPUT_TOKENS = 24_000
REQUEST_TIMEOUT_S = 420.0


class AIExtractError(Exception):
    """Raised with a message that is safe to show to the user."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


# ───────────────────────── per-resource field specs ─────────────────────────
# Keys MUST stay aligned with the alias lists used by the frontend committers
# (commitStatementRows, commitDriverRows, commitTxnRows, commitFleetRows,
# commitLeaseMileRows in app.html) — these are the canonical spellings each
# of them already accepts.

_TXN_FIELDS = {
    "date": "Transaction date, YYYY-MM-DD.",
    "driver_name": "Driver / cardholder name exactly as printed.",
    "unit": "Truck unit number exactly as printed (digits/letters only, no 'Unit' prefix).",
    "amount": "Transaction amount as a plain number, e.g. 412.37 (no $ or commas).",
    "type": "One of FUEL, TOLL, CASH_ADVANCE, SCALE based on what the line is; \"\" if it cannot be told.",
    "location": "Merchant / city / location text if printed.",
}

RESOURCES: dict[str, dict] = {
    "statements": {
        "title": "weekly driver settlement statement(s)",
        "fields": {
            "row_kind": "\"load\" for a load/trip line, \"deduction\" for a charge taken out of the driver's pay (insurance, admin fee, IFTA, pre-pass, trailer/truck lease, escrow, fuel advance, etc.), \"other_pay\" for money added to pay that is not a load (reimbursement, bonus, detention, refund).",
            "driver_name": "The driver this line belongs to, exactly as printed — usually in the statement header; repeat it on EVERY row of that statement.",
            "period_start": "First day of the settlement week this statement covers, YYYY-MM-DD — repeat it on every row of that statement.",
            "stmt_id": "Statement / settlement number if printed, otherwise \"\".",
            "load_id": "Load / trip / order number (load rows only).",
            "miles": "Miles for this load as a whole number (load rows only).",
            "gross": "Gross revenue of this load as a plain number (load rows only).",
            "rate": "The driver's percentage of gross for this load ONLY if it is printed as a percent (e.g. 86); otherwise \"\".",
            "pay": "Driver pay for this load as a plain number (load rows only).",
            "label": "Description text of the deduction / other-pay line (deduction and other_pay rows only).",
            "amount": "Amount of the deduction / other-pay line as a positive plain number (deduction and other_pay rows only).",
        },
        "enums": {"row_kind": ["load", "deduction", "other_pay"]},
        "guidance": (
            "A file may hold one statement or many (one per driver). Output one row per load line, "
            "plus one row per deduction line and one row per other-pay line. Do NOT output subtotal, "
            "total, net pay, balance-forward or YTD lines as rows. Put deduction amounts as positive numbers "
            "even if the file prints them negative or in parentheses."
        ),
    },
    "lease_miles": {
        "title": "weekly lease-mile report",
        "fields": {
            "driver_name": "Driver name exactly as printed.",
            "unit": "Truck unit number exactly as printed.",
            "miles": "Reported miles as a whole number.",
            "period_start": "First day of the reported week, YYYY-MM-DD, if printed anywhere in the file; otherwise \"\".",
        },
        "guidance": "One row per driver/truck line. Skip total lines.",
    },
    "fuel": {"title": "fuel card transaction report", "fields": _TXN_FIELDS, "guidance": "One row per transaction. Skip subtotal/total lines."},
    "toll": {"title": "toll transaction report", "fields": _TXN_FIELDS, "guidance": "One row per toll transaction. Skip subtotal/total lines."},
    "comcheck": {"title": "Comcheck / fleet card transaction report (mixed fuel, toll, cash advance, scale)", "fields": _TXN_FIELDS,
                 "guidance": "One row per transaction. Classify each with the type field. Skip subtotal/total lines."},
    "fleet": {
        "title": "leasing company's fleet charges / refunds report (work orders)",
        "fields": {
            "date": "Charge / post / service date, YYYY-MM-DD.",
            "driver_name": "Driver or responsible party exactly as printed.",
            "unit": "Truck unit number exactly as printed.",
            "wo": "Work order number exactly as printed, \"\" if none.",
            "description": "What the charge or refund is for.",
            "charge": "Amount charged to the driver as a positive plain number, \"\" if this line is a refund.",
            "refund": "Amount refunded / credited to the driver as a positive plain number, \"\" if this line is a charge.",
            "payment": "Payment method if printed.",
            "applied_dt": "The leasing company's own accounting/batch code for which statement week this charge or refund was actually applied to, exactly as printed (e.g. \"DT # 57\", \"next batch\") — often in a column literally named something like \"Applied DT #\". \"\" if not printed.",
        },
        "guidance": "One row per charge or refund line. Skip subtotal/total lines.",
    },
    "company_drivers": {
        "title": "company driver roster",
        "fields": {
            "name": "Driver full name exactly as printed.",
            "status": "Driver status / type text EXACTLY as printed (e.g. \"Company Driver\", \"Lease Driver\", \"Owner Operator\", \"LTO Driver\", \"CD for Truck Owner\", \"Truck Owner\"). Do not normalize it.",
            "mc_code": "Carrier / MC short code if printed.",
            "unit": "Truck unit number exactly as printed.",
            "pcode": "P-code if printed.",
            "pay_rate": "Pay or charge rate text exactly as printed (e.g. \"$0.65\", \"86%\").",
            "pay_to": "Pay-to party if printed.",
        },
        "guidance": "One row per person. Skip header, blank and total lines.",
    },
}


def is_configured() -> bool:
    return bool(_api_key())


def _api_key() -> str:
    return settings.ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")


def _model() -> str:
    return os.environ.get("ANTHROPIC_EXTRACT_MODEL") or settings.ANTHROPIC_MODEL or "claude-sonnet-5"


def build_schema(resource: str) -> dict:
    spec = RESOURCES[resource]
    enums = spec.get("enums", {})
    row_props = {}
    for key in spec["fields"]:
        prop: dict = {"type": "string"}
        if key in enums:
            prop["enum"] = enums[key]
        row_props[key] = prop
    return {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": row_props,
                    "required": list(row_props.keys()),
                    "additionalProperties": False,
                },
            },
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["rows", "warnings"],
        "additionalProperties": False,
    }


def build_prompt(resource: str, filename: str) -> str:
    spec = RESOURCES[resource]
    field_lines = "\n".join(f"- {k}: {v}" for k, v in spec["fields"].items())
    return (
        f"You are reading a {spec['title']} for a US trucking company's accounting team. "
        f"File name: {filename!r}.\n\n"
        "Extract EVERY data line from the whole document (all pages / all sheets) into the `rows` array, "
        "using exactly these fields:\n"
        f"{field_lines}\n\n"
        f"{spec.get('guidance', '')}\n\n"
        "Strict rules:\n"
        "1. Transcribe only what is printed in the file. Never guess, estimate, calculate or invent a value. "
        "If a field is not in the file, use \"\".\n"
        "2. Names, unit numbers, IDs and codes exactly as printed (keep spelling; trim extra spaces).\n"
        "3. Money as a plain number with a dot for cents (1234.5 not $1,234.50). Dates as YYYY-MM-DD.\n"
        "4. If something is ambiguous, unreadable, or a section could not be mapped, add a short plain-English "
        "note to `warnings` instead of guessing. If the file does not look like this kind of report at all, "
        "return no rows and explain why in `warnings`.\n"
        "5. Return only the JSON object."
    )


# ───────────────────────── file → model input ─────────────────────────

def _cell_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (datetime, date)):
        return v.isoformat()[:10] if isinstance(v, datetime) and v.time() == datetime.min.time() else v.isoformat()
    s = str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()
    return s


def xlsx_to_text(content: bytes) -> tuple[str, bool]:
    """Every sheet as tab-separated text. Returns (text, truncated)."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise AIExtractError("Could not read this file — is it a valid .xlsx workbook?", 400)
    parts: list[str] = []
    total = 0
    truncated = False
    for ws in wb.worksheets:
        if (ws.max_row or 0) > 200_000 or (ws.max_column or 0) > 2_000:
            raise AIExtractError("This workbook's sheet is too large to import (row/column limits exceeded).", 400)
        header = f"### Sheet: {ws.title}\n"
        parts.append(header)
        total += len(header)
        for row in ws.iter_rows(values_only=True):
            cells = [_cell_text(v) for v in (row or [])]
            while cells and cells[-1] == "":
                cells.pop()
            if not any(cells):
                continue
            line = "\t".join(cells) + "\n"
            if total + len(line) > MAX_TEXT_CHARS:
                truncated = True
                break
            parts.append(line)
            total += len(line)
        if truncated:
            break
    wb.close()
    return "".join(parts), truncated


def xlsx_sheet_names(content: bytes) -> list[str]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise AIExtractError("Could not read this file — is it a valid .xlsx workbook?", 400)
    names = list(wb.sheetnames)
    wb.close()
    return names


def xlsx_single_sheet_to_text(content: bytes, sheet_name: str) -> tuple[str, bool]:
    """Same row-to-TSV logic as xlsx_to_text, but for exactly one named sheet —
    used for a multi-week roster workbook where only the current week matters."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise AIExtractError("Could not read this file — is it a valid .xlsx workbook?", 400)
    if sheet_name not in wb.sheetnames:
        wb.close()
        raise AIExtractError(f"Sheet '{sheet_name}' not found in this workbook.", 400)
    ws = wb[sheet_name]
    if (ws.max_row or 0) > 200_000 or (ws.max_column or 0) > 2_000:
        wb.close()
        raise AIExtractError("This workbook's sheet is too large to import (row/column limits exceeded).", 400)
    parts: list[str] = [f"### Sheet: {ws.title}\n"]
    total = len(parts[0])
    truncated = False
    for row in ws.iter_rows(values_only=True):
        cells = [_cell_text(v) for v in (row or [])]
        while cells and cells[-1] == "":
            cells.pop()
        if not any(cells):
            continue
        line = "\t".join(cells) + "\n"
        if total + len(line) > MAX_TEXT_CHARS:
            truncated = True
            break
        parts.append(line)
        total += len(line)
    wb.close()
    return "".join(parts), truncated


def csv_to_text(content: bytes) -> tuple[str, bool]:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    # Re-emit as TSV so quoted commas inside cells can't be confused with column breaks.
    out = io.StringIO()
    for row in csv.reader(io.StringIO(text)):
        if any(c.strip() for c in row):
            out.write("\t".join(_cell_text(c) for c in row) + "\n")
    s = out.getvalue()
    if len(s) > MAX_TEXT_CHARS:
        return s[:MAX_TEXT_CHARS], True
    return s, False


def pdf_page_count(content: bytes) -> int:
    import pdfplumber

    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            return len(pdf.pages)
    except Exception:
        raise AIExtractError("Could not read this file — is it a valid PDF?", 400)


def _extract_raw_pdf_text(content: bytes) -> str:
    """Local, deterministic text extraction (no AI call, no extra cost) — used
    only to feed the Statement Parser Adapter (app/parsers/sections.py) with
    each statement's raw text, independent of whatever rows Claude extracts
    from the same file. Best-effort: on any failure, callers treat this as
    "no raw text available" (an empty dict from split_statements_with_ids)
    rather than failing the whole import over it."""
    return _extract_raw_pdf_text_and_pages(content)[0]


def _extract_raw_pdf_text_and_pages(content: bytes) -> tuple[str, int | None]:
    """Same extraction as _extract_raw_pdf_text, but opens the PDF only once
    and also returns the page count — callers that need both (extract(),
    below) no longer have to open the same bytes with pdfplumber a second and
    third time just to count pages. A production statement-batch import that
    did 3 separate pdfplumber opens of the same file (once here, once for
    pdf_page_count, once again inside build_content) plus a full base64 copy
    of the file for the Claude call was found to be a contributing factor in
    an Out-Of-Memory restart on Render's free tier (512MB) when several
    imports landed close together — this is the fix for that, not a
    performance nicety. Returns (text, None) on any failure, leaving the
    page count to be (re-)computed by the caller's own fallback path."""
    import pdfplumber

    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            parts = []
            for page in pdf.pages:
                parts.append(page.extract_text() or "")
                try:
                    page.flush_cache()
                except Exception:
                    pass
            return "\n".join(parts), len(pdf.pages)
    except Exception:
        return "", None


def build_content(kind: str, content: bytes, pages: int | None = None) -> tuple[list[dict], bool]:
    """Returns (content blocks for the user message, truncated?). `pages`,
    when the caller already knows it (extract() below), skips yet another
    pdfplumber open just to re-count pages."""
    if kind == "pdf":
        if pages is None:
            pages = pdf_page_count(content)
        if pages > MAX_PDF_PAGES:
            raise AIExtractError(f"This PDF has {pages} pages — the AI reader takes up to {MAX_PDF_PAGES}. Split it and upload the parts.", 400)
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.standard_b64encode(content).decode("ascii")}}
        return [block], False
    if kind == "xlsx":
        text, truncated = xlsx_to_text(content)
    elif kind == "csv":
        text, truncated = csv_to_text(content)
    else:
        raise AIExtractError("Unsupported file type — use .xlsx, .csv or .pdf.", 400)
    if not text.strip():
        raise AIExtractError("This file is empty.", 400)
    return [{"type": "text", "text": "<file_contents format=\"tab-separated\">\n" + text + "\n</file_contents>"}], truncated


# ───────────────────────── the API call ─────────────────────────

def _post(payload: dict) -> httpx.Response:
    headers = {
        "x-api-key": _api_key(),
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    with httpx.Client(timeout=REQUEST_TIMEOUT_S) as client:
        return client.post(ANTHROPIC_URL, headers=headers, json=payload)


def _parse_json_text(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in reply")
    return json.loads(t[start:end + 1])


def call_claude(resource: str, filename: str, blocks: list[dict]) -> dict:
    """Ask Claude for the rows. Tries structured output first; if the API
    rejects an optional parameter (400), retries once with a plain request
    and parses the JSON out of the text reply."""
    schema = build_schema(resource)
    prompt = build_prompt(resource, filename)
    messages = [{"role": "user", "content": blocks + [{"type": "text", "text": prompt}]}]
    base = {"model": _model(), "max_tokens": MAX_OUTPUT_TOKENS, "messages": messages}

    attempts = [
        {**base, "output_config": {"format": {"type": "json_schema", "schema": schema}, "effort": "medium"}},
        {**base, "output_config": {"format": {"type": "json_schema", "schema": schema}}},
        {**base, "messages": [{"role": "user", "content": blocks + [{"type": "text", "text": prompt + "\n\nReply with ONLY a JSON object of the form {\"rows\": [...], \"warnings\": [...]}."}]}]},
    ]
    last_status = None
    for payload in attempts:
        # Transient-failure retry: a large PDF is read in several sequential
        # chunk requests (extract_pdf_chunked), each a big payload — hitting
        # the account's per-minute rate limit or a momentary 5xx on ONE chunk
        # used to permanently fail that chunk with no retry at all, and if
        # several chunks land close together (the normal case for a 100+
        # page statement), the whole import could fail end to end even
        # though the very next attempt, seconds later, would have worked.
        # Retry transient statuses in place, with backoff, before falling
        # through to the existing (still user-visible) error handling below.
        resp = None
        for retry_attempt in range(3):
            try:
                resp = _post(payload)
            except httpx.TimeoutException:
                raise AIExtractError("The AI reader took too long on this file. Try a smaller file (fewer pages/rows).", 504)
            except httpx.HTTPError:
                logger.warning("Anthropic request failed", exc_info=True)
                raise AIExtractError("Could not reach the AI service. Please try again in a moment.", 502)
            if resp.status_code in (429, 500, 502, 503, 529) and retry_attempt < 2:
                wait_s = (3, 8)[retry_attempt]
                logger.warning("Anthropic %s (transient — retrying in %ss, attempt %s/3)", resp.status_code, wait_s, retry_attempt + 2)
                time.sleep(wait_s)
                continue
            break
        last_status = resp.status_code
        if resp.status_code == 400:
            logger.warning("Anthropic 400 (will retry simpler request): %s", resp.text[:500])
            continue
        if resp.status_code in (401, 403):
            logger.warning("Anthropic auth error %s: %s", resp.status_code, resp.text[:300])
            raise AIExtractError("The AI key on the server was rejected. Check ANTHROPIC_API_KEY in Render → Environment.", 502)
        if resp.status_code == 429:
            raise AIExtractError("The AI service is rate-limiting right now. Wait a minute and try again.", 429)
        if resp.status_code >= 500 or resp.status_code == 529:
            raise AIExtractError("The AI service is temporarily unavailable. Please try again in a moment.", 502)
        if resp.status_code != 200:
            logger.warning("Anthropic unexpected %s: %s", resp.status_code, resp.text[:500])
            raise AIExtractError("The AI reader could not process this file.", 502)

        body = resp.json()
        if body.get("stop_reason") == "max_tokens":
            raise AIExtractError("This file has more rows than the AI reader can return in one pass. Split it into smaller files and upload them one by one.", 413)
        if body.get("stop_reason") == "refusal":
            raise AIExtractError("The AI reader declined to process this file.", 422)
        text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
        try:
            data = _parse_json_text(text)
        except Exception:
            logger.warning("Could not parse AI JSON reply: %s", text[:500])
            raise AIExtractError("The AI reader returned an unreadable answer for this file. Please try again.", 502)
        usage = body.get("usage") or {}
        return {"data": data, "model": body.get("model") or _model(), "usage": usage}

    raise AIExtractError(f"The AI service rejected the request (HTTP {last_status}). Check ANTHROPIC_MODEL in Render → Environment.", 502)


def _openai_configured() -> bool:
    return bool(settings.OPENAI_API_KEY or os.environ.get("OPENAI_API_KEY"))


def call_openai_fallback(resource: str, filename: str, kind: str, raw_content: bytes | None, text_blocks: list[dict] | None = None) -> dict:
    """Second-opinion reader, tried only after call_claude has already failed
    (including its own transient-error retries above). Claude stays the
    primary reader for every file — it is what this whole module is built
    and tuned around — but a single-provider reader has no recourse when
    that one provider has a bad minute (rate limit, outage, or a Render
    free-tier OOM restart mid-request, all seen in production). OpenAI's
    Chat Completions endpoint genuinely supports PDF file input (unlike
    Groq or LLM.kiwi, whose chat APIs are text-only) and the same
    structured-output JSON-schema contract used for Claude, so it is a
    real fallback for this task — not just a second text-completion call
    that would have to guess at a document it can't actually see, which for
    numbers an accountant will act on would be worse than no fallback."""
    if not _openai_configured():
        raise AIExtractError("OpenAI fallback is not configured (OPENAI_API_KEY not set).", 503)
    from openai import OpenAI
    schema = build_schema(resource)
    prompt = build_prompt(resource, filename)
    if kind == "pdf" and raw_content is not None:
        content_parts = [
            {"type": "file", "file": {"filename": filename,
                                       "file_data": "data:application/pdf;base64," + base64.standard_b64encode(raw_content).decode("ascii")}},
            {"type": "text", "text": prompt},
        ]
    else:
        file_text = "\n\n".join(b.get("text", "") for b in (text_blocks or []) if b.get("type") == "text")
        content_parts = [{"type": "text", "text": (file_text + "\n\n" + prompt) if file_text else prompt}]
    client = OpenAI(api_key=settings.OPENAI_API_KEY or os.environ.get("OPENAI_API_KEY"))
    try:
        resp = client.chat.completions.create(
            model=settings.OPENAI_MODEL,
            messages=[{"role": "user", "content": content_parts}],
            max_tokens=MAX_OUTPUT_TOKENS,
            response_format={"type": "json_schema", "json_schema": {"name": "extraction", "schema": schema, "strict": True}},
        )
    except Exception:
        logger.warning("OpenAI fallback request failed", exc_info=True)
        raise AIExtractError("The OpenAI fallback could not process this file either.", 502)
    text_out = (resp.choices[0].message.content or "") if resp.choices else ""
    try:
        data = _parse_json_text(text_out)
    except Exception:
        logger.warning("Could not parse OpenAI JSON reply: %s", text_out[:500])
        raise AIExtractError("The OpenAI fallback returned an unreadable answer for this file.", 502)
    usage = {}
    if getattr(resp, "usage", None):
        usage = {"input_tokens": resp.usage.prompt_tokens, "output_tokens": resp.usage.completion_tokens}
    return {"data": data, "model": resp.model or settings.OPENAI_MODEL, "usage": usage, "provider": "openai"}


def split_pdf(content: bytes, chunk_size: int) -> list[bytes]:
    """Splits a PDF into consecutive chunks of up to `chunk_size` pages each,
    returning each chunk as its own standalone PDF's bytes."""
    from pypdf import PdfReader, PdfWriter

    try:
        reader = PdfReader(io.BytesIO(content))
        n = len(reader.pages)
    except Exception:
        raise AIExtractError("Could not read this file — is it a valid PDF?", 400)
    chunks: list[bytes] = []
    for start in range(0, n, chunk_size):
        writer = PdfWriter()
        for p in range(start, min(start + chunk_size, n)):
            writer.add_page(reader.pages[p])
        buf = io.BytesIO()
        writer.write(buf)
        chunks.append(buf.getvalue())
    return chunks


def extract_pdf_chunked(resource: str, filename: str, content: bytes, total_pages: int) -> dict:
    """For a PDF over MAX_PDF_PAGES: split it into page-range parts and read
    each with its own API call, then merge the rows. Each part is read with
    no knowledge of the others, so a driver's rows that straddle a part
    boundary could land in different parts — flagged in the merged warnings
    so the accountant knows to double-check rather than assuming it's clean."""
    chunks = split_pdf(content, PDF_CHUNK_PAGES)
    n_chunks = len(chunks)
    all_rows: list[dict] = []
    all_warnings: list[str] = []
    model_used = _model()
    any_ok = False
    for i, chunk_bytes in enumerate(chunks, start=1):
        page_from = (i - 1) * PDF_CHUNK_PAGES + 1
        page_to = min(i * PDF_CHUNK_PAGES, total_pages)
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                  "data": base64.standard_b64encode(chunk_bytes).decode("ascii")}}
        chunk_filename = f"{filename} (pages {page_from}-{page_to} of {total_pages})"
        try:
            result = call_claude(resource, chunk_filename, [block])
        except AIExtractError as e:
            if _openai_configured():
                try:
                    result = call_openai_fallback(resource, chunk_filename, "pdf", chunk_bytes)
                except AIExtractError as e2:
                    all_warnings.append(f"Pages {page_from}-{page_to}: could not be read (Claude: {e}; OpenAI fallback: {e2}).")
                    continue
            else:
                all_warnings.append(f"Pages {page_from}-{page_to}: could not be read ({e}).")
                continue
        rows, warnings = clean_rows(resource, result["data"])
        all_rows.extend(rows)
        all_warnings.extend(f"Pages {page_from}-{page_to}: {w}" for w in warnings)
        model_used = result["model"]
        any_ok = True
    if not any_ok:
        # Surface what actually went wrong on each part instead of a generic
        # message — the per-chunk reasons were already collected in
        # all_warnings above but were being discarded here, leaving the
        # person with no way to tell a transient rate-limit from a real
        # auth/config problem without server log access. Show up to 3; if
        # every chunk failed the same way (the common case — one bad key,
        # one rate limit), one reason is usually all there is anyway.
        reasons = "; ".join(all_warnings[:3]) if all_warnings else "no further detail was returned"
        raise AIExtractError(f"The AI reader could not process any part of this large PDF. {reasons}", 502)
    all_warnings.insert(0,
        f"This {total_pages}-page PDF was too large for one pass, so it was read in {n_chunks} parts of up to "
        f"{PDF_CHUNK_PAGES} pages each. If a driver's statement happens to span a part boundary, double-check "
        "that all of their rows came through.")
    headers = list(RESOURCES[resource]["fields"].keys())
    note = f"Claude read this {total_pages}-page file in {n_chunks} parts and found {len(all_rows)} row(s)."
    return {
        "headers": headers,
        "rows": all_rows,
        "note": note,
        "ai": {"used": True, "model": model_used, "warnings": all_warnings[:40], "truncated": False, "chunked": n_chunks},
    }


def clean_rows(resource: str, data: dict) -> tuple[list[dict], list[str]]:
    """Keep only known fields, coerce everything to trimmed strings, drop
    rows that came back completely empty."""
    keys = list(RESOURCES[resource]["fields"].keys())
    rows_in = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows_in, list):
        rows_in = []
    out = []
    for r in rows_in:
        if not isinstance(r, dict):
            continue
        row = {k: ("" if r.get(k) is None else str(r.get(k)).strip()) for k in keys}
        if any(v for k, v in row.items() if k != "row_kind"):
            out.append(row)
    warnings = data.get("warnings") if isinstance(data, dict) else None
    warnings = [str(w) for w in warnings if str(w).strip()] if isinstance(warnings, list) else []
    return out, warnings[:20]


def extract(resource: str, kind: str, filename: str, content: bytes) -> dict:
    if resource not in RESOURCES:
        raise AIExtractError("Unknown upload type.", 400)
    # Local, deterministic — runs regardless of what the AI call below does,
    # so a statement's Balances/Deductions/Other Pay sections are available to
    # the Universal Audit Engine (app/audit_engine.py) even though the AI
    # reader itself only produces load/deduction/other_pay ROWS, not a
    # Balances concept. Keyed by the statement's own printed Settlement ID —
    # a statement with no such ID printed just won't have an entry here.
    raw_text_by_stmt: dict[str, str] = {}
    pages: int | None = None
    if kind == "pdf" and resource == "statements":
        from app.parsers.sections import split_statements_with_ids, statement_text_to_rows
        raw_text, pages = _extract_raw_pdf_text_and_pages(content)
        raw_text_by_stmt = split_statements_with_ids(raw_text)
        # Recognized format (today: DataTruck.io "Driver Pay Settlement"
        # exports) — build the rows straight from the already-split raw
        # text, with no AI call at all: free, instant, no page ceiling, and
        # immune to the AI reader's rate-limit/timeout/large-PDF failure
        # modes entirely. Only a format split_statements_with_ids() can't
        # find a statement_id in falls through to the AI reader below.
        try:
            det_rows = statement_text_to_rows(raw_text) if raw_text_by_stmt else None
        except Exception:
            logger.warning("Deterministic statement parse failed; falling back to AI", exc_info=True)
            det_rows = None
        del raw_text
        if det_rows:
            rows, _warnings = clean_rows(resource, {"rows": det_rows})
            if rows:
                return {
                    "headers": list(RESOURCES[resource]["fields"].keys()),
                    "rows": rows,
                    "note": (
                        f"Read {len(raw_text_by_stmt)} statement(s) and found {len(rows)} row(s) "
                        "using the built-in statement reader — no AI needed for this format."
                    ),
                    "rawTextByStatement": raw_text_by_stmt,
                    # Same shape as the AI path's "ai" key (used=True there) so
                    # existing frontend code that reads parsed.ai.warnings never
                    # breaks on this response — used=False is how the frontend
                    # tells the two apart to show accurate copy ("built-in
                    # reader" vs "read by Claude AI").
                    "ai": {"used": False, "model": None, "warnings": [], "truncated": False},
                }
    if not is_configured():
        raise AIExtractError("The AI file reader is not configured. Set ANTHROPIC_API_KEY in Render → Environment.", 503)
    if kind == "pdf":
        if pages is None:
            pages = pdf_page_count(content)
        if pages > MAX_PDF_PAGES_HARD:
            raise AIExtractError(
                f"This PDF has {pages} pages — that's too large even for the multi-part reader "
                f"(cap {MAX_PDF_PAGES_HARD}). Please split it into smaller files and upload them separately.", 400)
        if pages > MAX_PDF_PAGES:
            result = extract_pdf_chunked(resource, filename, content, pages)
            result["rawTextByStatement"] = raw_text_by_stmt
            return result
    # A "company drivers" workbook is a CURRENT roster, not history — if the
    # file has one tab per week (common for a running weekly archive), every
    # old tab is noise that pushes the whole request past what one pass can
    # reliably transcribe (the model will quietly give up partway through and
    # call it "a representative sample" instead of erroring — worse than a
    # clean failure because nothing LOOKS wrong). Only the most recent sheet
    # (assumed to be the first tab — the common convention for these trackers)
    # is sent; the rest are intentionally skipped, not silently thinned out.
    sheet_note = None
    if kind == "xlsx" and resource == "company_drivers":
        sheets = xlsx_sheet_names(content)
        if len(sheets) > 1:
            target = sheets[0]
            text, truncated = xlsx_single_sheet_to_text(content, target)
            if not text.strip():
                raise AIExtractError("This file is empty.", 400)
            blocks = [{"type": "text", "text": "<file_contents format=\"tab-separated\">\n" + text + "\n</file_contents>"}]
            sheet_note = (
                f"This workbook has {len(sheets)} sheets (one per week) — only the most recent one, "
                f"'{target}', was read, since Company Drivers import is for the CURRENT roster, not history. "
                f"The other {len(sheets)-1} sheet(s) were not read. If '{target}' isn't actually the latest week, "
                "save just that sheet as its own file and upload it instead."
            )
        else:
            blocks, truncated = build_content(kind, content)
    else:
        blocks, truncated = build_content(kind, content, pages=pages)
    try:
        result = call_claude(resource, filename, blocks)
    except AIExtractError as e:
        if _openai_configured():
            try:
                result = call_openai_fallback(resource, filename, kind, content if kind == "pdf" else None, blocks)
            except AIExtractError:
                raise e  # surface Claude's original, more specific reason — not the fallback's generic one
        else:
            raise
    # `blocks` holds the base64 copy of the whole file (≈1.33x its size for a
    # PDF) and is the single largest buffer in this request — it's done its
    # job once Claude has replied, so drop it (and the original bytes) before
    # building the response rather than letting them sit referenced until the
    # function returns. On Render's free tier (512MB), several imports
    # landing close together is what triggered an Out-Of-Memory restart in
    # production (confirmed from Render's own logs) — this doesn't remove
    # that ceiling, but it gives the interpreter the earliest possible chance
    # to reclaim this request's memory before the next one arrives.
    del blocks, content
    import gc
    gc.collect()
    rows, warnings = clean_rows(resource, result["data"])
    if truncated:
        warnings.insert(0, "This file was very large — only the first part was read. Split it and upload the rest separately.")
    if sheet_note:
        warnings.insert(0, sheet_note)
    headers = list(RESOURCES[resource]["fields"].keys())
    note = f"Claude read this file and found {len(rows)} row(s)."
    if warnings:
        note += " " + str(len(warnings)) + " note(s) from the AI reader — see below."
    return {
        "headers": headers,
        "rows": rows,
        "note": note,
        "ai": {"used": True, "model": result["model"], "warnings": warnings, "truncated": truncated},
        "rawTextByStatement": raw_text_by_stmt,
    }
