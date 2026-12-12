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
from datetime import date, datetime

import httpx

from app.config import settings

logger = logging.getLogger("jeff.ai_extract")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

MAX_TEXT_CHARS = 300_000      # spreadsheet/CSV text sent to the model
MAX_PDF_PAGES = 100           # API limit for a PDF document block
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


def build_content(kind: str, content: bytes) -> tuple[list[dict], bool]:
    """Returns (content blocks for the user message, truncated?)."""
    if kind == "pdf":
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
        try:
            resp = _post(payload)
        except httpx.TimeoutException:
            raise AIExtractError("The AI reader took too long on this file. Try a smaller file (fewer pages/rows).", 504)
        except httpx.HTTPError:
            logger.warning("Anthropic request failed", exc_info=True)
            raise AIExtractError("Could not reach the AI service. Please try again in a moment.", 502)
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
    if not is_configured():
        raise AIExtractError("The AI file reader is not configured. Set ANTHROPIC_API_KEY in Render → Environment.", 503)
    blocks, truncated = build_content(kind, content)
    result = call_claude(resource, filename, blocks)
    rows, warnings = clean_rows(resource, result["data"])
    if truncated:
        warnings.insert(0, "This file was very large — only the first part was read. Split it and upload the rest separately.")
    headers = list(RESOURCES[resource]["fields"].keys())
    note = f"Claude read this file and found {len(rows)} row(s)."
    if warnings:
        note += " " + str(len(warnings)) + " note(s) from the AI reader — see below."
    return {
        "headers": headers,
        "rows": rows,
        "note": note,
        "ai": {"used": True, "model": result["model"], "warnings": warnings, "truncated": truncated},
    }
