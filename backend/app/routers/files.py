"""
File conversion endpoints — the 'heavy lifting' side of universal export/import.

Design principle: the frontend owns presentation (which columns, labels, what a
row means); this router owns binary-format generation and parsing, because that
needs real libraries (openpyxl / reportlab / pdfplumber), not browser JS hacks.

Export: frontend posts {title, columns, rows} (plain JSON it already has in
memory) → backend returns a real .xlsx or .pdf file as a stream.

Import: frontend posts a .xlsx or .pdf file → backend extracts tabular rows and
returns them as JSON so the frontend can show a review/mapping step before
saving anything into tenant data (nothing is written to the database here).
"""
import io
from datetime import datetime, date
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, field_validator, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, models_policy as mp, auth
from app.parsers.sections import parse_statement_text, split_statements_with_ids, SECTION_TYPES
from app import ai_extract
from app.rate_limit import check_rate_limit, record_attempt

router = APIRouter(prefix="/api/files", tags=["files"])

ColType = Literal["text", "number", "money", "percent", "date"]


class ExportColumn(BaseModel):
    key: str
    label: str
    type: ColType = "text"


_MAX_EXPORT_ROWS = 50_000


class ExportRequest(BaseModel):
    title: str = "Export"
    columns: list[ExportColumn]
    rows: list[dict[str, Any]]

    @field_validator("rows")
    @classmethod
    def _cap_row_count(cls, v):
        if len(v) > _MAX_EXPORT_ROWS:
            raise ValueError(f"Too many rows to export (max {_MAX_EXPORT_ROWS:,}).")
        return v


def _safe_filename(title: str) -> str:
    keep = "".join(c if c.isalnum() or c in " _-" else "" for c in title).strip()
    keep = keep.replace(" ", "_") or "export"
    return keep[:80]


# Excel/Sheets "formula injection": a text cell whose value starts with one of
# these characters is interpreted as a formula by the spreadsheet app the
# moment the file is opened (e.g. =HYPERLINK(...), @SUM(...)). Since export
# rows can ultimately originate from values typed into an imported carrier
# PDF/Excel statement (driver name, description, etc.), a malicious or
# corrupted source file could smuggle a formula into data that later gets
# re-exported and opened by an admin. Neutralize it by prefixing a single
# quote, which every major spreadsheet app renders as a literal leading
# character instead of executing it — same fix on both the Excel and PDF
# export paths so the two formats never disagree on what's "safe" to write.
_FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r")


def _defuse_formula(value: str) -> str:
    if value and value[0] in _FORMULA_LEAD_CHARS:
        return "'" + value
    return value


def _is_summable(col_type: ColType) -> bool:
    return col_type in ("number", "money")


def _column_total(rows: list[dict], col: "ExportColumn"):
    total = 0.0
    seen = False
    for row in rows:
        v = row.get(col.key)
        if v is None or v == "":
            continue
        try:
            total += float(v)
            seen = True
        except (TypeError, ValueError):
            return None
    return total if seen else None


def _fmt_text(value: Any, col_type: ColType) -> str:
    """Single source of truth for how a cell *looks* — used by the PDF path so
    PDF and Excel exports of the same data always agree on formatting."""
    if value is None or value == "":
        return ""
    if col_type == "money":
        try:
            return f"${float(value):,.2f}"
        except (TypeError, ValueError):
            return str(value)
    if col_type == "percent":
        try:
            n = float(value)
            return f"{n:g}%"
        except (TypeError, ValueError):
            return str(value)
    if col_type == "number":
        try:
            n = float(value)
            return f"{n:,.2f}" if not n.is_integer() else f"{int(n):,}"
        except (TypeError, ValueError):
            return str(value)
    if col_type == "date":
        return _defuse_formula(str(value))
    return _defuse_formula(str(value))


# ───────────────────────── EXPORT: XLSX ─────────────────────────

@router.post("/export/xlsx")
def export_xlsx(req: ExportRequest, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=501, detail="Excel export is not available on the server yet.")

    tenant = db.query(models.Tenant).filter(models.Tenant.id == user.tenant_id).first()
    company = tenant.name if tenant else ""
    n_cols = len(req.columns)

    wb = Workbook()
    ws = wb.active
    ws.title = _safe_filename(req.title)[:31] or "Sheet1"

    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    title_font = Font(bold=True, size=14)
    sub_font = Font(color="6B7280", size=9)
    total_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
    total_font = Font(bold=True)

    # Row 1: company name · Row 2: report title · Row 3: generated/row-count caption
    ws.cell(row=1, column=1, value=company or "Jeff Accountant").font = title_font
    ws.cell(row=2, column=1, value=req.title).font = Font(bold=True, size=11)
    ws.cell(row=3, column=1, value=f"Generated {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')} · {len(req.rows)} row{'s' if len(req.rows)!=1 else ''}").font = sub_font
    HEADER_ROW = 5

    for ci, col in enumerate(req.columns, start=1):
        c = ws.cell(row=HEADER_ROW, column=ci, value=col.label)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(vertical="center")

    money_fmt = '"$"#,##0.00'
    number_fmt = "#,##0.00"
    percent_fmt = '0.##"%"'
    date_fmt = "yyyy-mm-dd"

    for ri, row in enumerate(req.rows, start=HEADER_ROW + 1):
        for ci, col in enumerate(req.columns, start=1):
            val = row.get(col.key)
            cell = ws.cell(row=ri, column=ci)
            if val is None or val == "":
                cell.value = ""
                continue
            if col.type in ("number", "money", "percent"):
                try:
                    cell.value = float(val)
                    cell.number_format = {"money": money_fmt, "percent": percent_fmt}.get(col.type, number_fmt)
                except (TypeError, ValueError):
                    cell.value = str(val)
            elif col.type == "date":
                parsed = None
                if isinstance(val, str):
                    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
                        try:
                            parsed = datetime.strptime(val[: len(fmt) + 5], fmt)
                            break
                        except ValueError:
                            continue
                if parsed:
                    cell.value = parsed
                    cell.number_format = date_fmt
                else:
                    cell.value = _defuse_formula(str(val))
            else:
                cell.value = _defuse_formula(str(val))

    # Totals row — only when at least one summable (number/money) column exists,
    # so every export agrees on a bottom-line sum the same way the PDF does.
    if req.rows and any(_is_summable(c.type) for c in req.columns):
        total_row = HEADER_ROW + len(req.rows) + 1
        wrote_label = False
        for ci, col in enumerate(req.columns, start=1):
            cell = ws.cell(row=total_row, column=ci)
            cell.fill = total_fill
            cell.font = total_font
            if _is_summable(col.type):
                total = _column_total(req.rows, col)
                if total is not None:
                    cell.value = total
                    cell.number_format = money_fmt if col.type == "money" else number_fmt
            elif not wrote_label:
                cell.value = "TOTAL"
                wrote_label = True

    for ci, col in enumerate(req.columns, start=1):
        width = max(10, min(40, len(col.label) + 4))
        ws.column_dimensions[get_column_letter(ci)].width = width
    ws.freeze_panes = f"A{HEADER_ROW + 1}"
    if req.rows:
        ws.auto_filter.ref = f"A{HEADER_ROW}:{get_column_letter(n_cols)}{HEADER_ROW + len(req.rows)}"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"{_safe_filename(req.title)}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ───────────────────────── EXPORT: PDF ─────────────────────────

@router.post("/export/pdf")
def export_pdf(req: ExportRequest, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import inch
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    except ImportError:
        raise HTTPException(status_code=501, detail="PDF export is not available on the server yet.")
    from xml.sax.saxutils import escape as _xesc

    tenant = db.query(models.Tenant).filter(models.Tenant.id == user.tenant_id).first()
    company = tenant.name if tenant else "Jeff Accountant"

    buf = io.BytesIO()
    page_size = landscape(letter) if len(req.columns) > 5 else letter
    doc = SimpleDocTemplate(
        buf, pagesize=page_size,
        leftMargin=0.4 * inch, rightMargin=0.4 * inch, topMargin=0.5 * inch, bottomMargin=0.5 * inch,
    )
    styles = getSampleStyleSheet()
    # Every data/header/total cell is rendered as a Paragraph (not a bare string).
    # reportlab's Table does NOT word-wrap plain-string cell content — a value
    # longer than its column simply overflows past the column boundary and
    # overlaps whatever is in the next column (this is exactly the garbled,
    # overlapping-text PDF a real export produced: Title/Description text
    # running into Driver/Source). Paragraph is the flowable that actually
    # wraps text to the column width, so it's the fix — not a cosmetic choice.
    # Table style commands that affect text (FONTSIZE/TEXTCOLOR/FONTNAME/ALIGN)
    # are ignored by reportlab for cells holding a Flowable like Paragraph, so
    # every visual attribute a cell needs (size, color, bold, alignment) has to
    # live on that cell's own ParagraphStyle instead of the TableStyle below.
    cell_style = ParagraphStyle("cell", parent=styles["BodyText"], fontSize=7.5, leading=9)
    cell_style_r = ParagraphStyle("cell_r", parent=cell_style, alignment=TA_RIGHT)
    header_style = ParagraphStyle("header", parent=styles["BodyText"], fontSize=8, leading=10, textColor=colors.white)
    header_style_r = ParagraphStyle("header_r", parent=header_style, alignment=TA_RIGHT)
    total_style = ParagraphStyle("total", parent=cell_style, fontName="Helvetica-Bold")
    total_style_r = ParagraphStyle("total_r", parent=total_style, alignment=TA_RIGHT)
    company_style = ParagraphStyle("company", parent=styles["Normal"], fontSize=10, textColor=colors.HexColor("#6B7280"))

    def _cell(text, right, style, right_style):
        return Paragraph(_xesc(str(text)) if text not in (None, "") else "&nbsp;", right_style if right else style)

    header = [_cell(col.label, col.type in ("money", "number", "percent"), header_style, header_style_r) for col in req.columns]
    data_rows = [header]
    for row in req.rows:
        data_rows.append([
            _cell(_fmt_text(row.get(col.key), col.type), col.type in ("money", "number", "percent"), cell_style, cell_style_r)
            for col in req.columns
        ])

    has_totals = req.rows and any(_is_summable(c.type) for c in req.columns)
    if has_totals:
        total_row_vals = []
        wrote_label = False
        for col in req.columns:
            total = _column_total(req.rows, col) if _is_summable(col.type) else None
            is_num = col.type in ("money", "number", "percent")
            if total is not None:
                total_row_vals.append(_cell(_fmt_text(total, col.type), is_num, total_style, total_style_r))
            elif not wrote_label:
                total_row_vals.append(_cell("TOTAL", False, total_style, total_style_r))
                wrote_label = True
            else:
                total_row_vals.append(_cell("", False, total_style, total_style_r))
        data_rows.append(total_row_vals)

    # Weight column widths by label length instead of splitting the page evenly,
    # so a long "Description" column isn't squeezed as tight as "Unit #".
    avail_width = page_size[0] - 0.8 * inch
    weights = [max(6, len(col.label)) for col in req.columns]
    total_weight = sum(weights)
    col_widths = [avail_width * (w / total_weight) for w in weights]

    table = Table(data_rows, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, 0), 8),
        ("FONTSIZE", (0, 1), (-1, -1), 7.5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F4F6")]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    if has_totals:
        last = len(data_rows) - 1
        style_cmds += [
            ("BACKGROUND", (0, last), (-1, last), colors.HexColor("#E5E7EB")),
            ("FONTNAME", (0, last), (-1, last), "Helvetica-Bold"),
            ("LINEABOVE", (0, last), (-1, last), 1, colors.HexColor("#1F2937")),
        ]
    table.setStyle(TableStyle(style_cmds))

    elements = [
        # company/title come from tenant data (company name, page title) and go through
        # Paragraph's own mini-XML parser — escaped for the same reason the cells are:
        # an unescaped "&" or "<" in a company name would otherwise break PDF generation.
        Paragraph(_xesc(company), company_style),
        Paragraph(f"<b>{_xesc(req.title)}</b>", styles["Title"]),
        Paragraph(f"Generated {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')} · {len(req.rows)} row{'s' if len(req.rows)!=1 else ''}", styles["Normal"]),
        Spacer(1, 12),
        table,
    ]

    def _add_page_number(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#6B7280"))
        canvas.drawRightString(page_size[0] - 0.4 * inch, 0.3 * inch, f"Page {doc_.page}")
        canvas.drawString(0.4 * inch, 0.3 * inch, company)
        canvas.restoreState()

    doc.build(elements, onFirstPage=_add_page_number, onLaterPages=_add_page_number)
    buf.seek(0)
    filename = f"{_safe_filename(req.title)}.pdf"
    return StreamingResponse(
        buf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ───────────────────────── IMPORT: XLSX ─────────────────────────

@router.post("/import/xlsx")
async def import_xlsx(file: UploadFile = File(...), user: models.User = Depends(auth.get_current_user)):
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise HTTPException(status_code=501, detail="Excel import is not available on the server yet.")

    content = await file.read()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File too large (max 15MB).")
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read this file — is it a valid .xlsx workbook?")
    finally:
        del content  # workbook is already loaded into its own read-only structures; no need to hold the raw bytes too

    ws = wb.worksheets[0]
    # .xlsx is a zip container, so a tiny upload can still unzip into a sheet
    # with millions of declared rows/cols (a "decompression bomb"), and
    # read_only iteration would otherwise walk every one of them into memory.
    # ws.dimensions comes from the sheet's own declared bounds — cheap to
    # check before we ever call iter_rows — so reject absurd sheets up front
    # rather than letting the worker OOM trying to materialize them.
    if (ws.max_row or 0) > 200_000 or (ws.max_column or 0) > 2_000:
        raise HTTPException(status_code=400, detail="This workbook's sheet is too large to import (row/column limits exceeded).")
    all_rows = list(ws.iter_rows(values_only=True))

    # Real-world exports (payroll summaries, carrier reports, etc.) almost never
    # put the header on row 1 — there's usually a title/date preamble first.
    # Scan the first few rows and treat the first "dense" row (several filled
    # cells) as the header, instead of blindly trusting row 1.
    def _nonempty(row):
        return sum(1 for v in (row or []) if v is not None and str(v).strip() != "")

    header_idx = 0
    scan_window = min(20, len(all_rows))
    for i in range(scan_window):
        if _nonempty(all_rows[i]) >= 3:
            header_idx = i
            break

    if not all_rows:
        return {"headers": [], "rows": [], "sheet": ws.title, "sheets": wb.sheetnames}

    header_row = all_rows[header_idx]
    headers = [str(h).strip() if h is not None else f"col{i+1}" for i, h in enumerate(header_row)]
    out_rows = []
    for raw in all_rows[header_idx + 1:]:
        if raw is None or all(v is None or str(v).strip() == "" for v in raw):
            continue
        row = {}
        for i, h in enumerate(headers):
            v = raw[i] if i < len(raw) else None
            if isinstance(v, (datetime, date)):
                v = v.isoformat()
            row[h] = v
        out_rows.append(row)

    return {
        "headers": headers,
        "rows": out_rows,
        "sheet": ws.title,
        "sheets": wb.sheetnames,
        "header_row_index": header_idx,
    }


# ───────────────────────── IMPORT: PDF (multi-strategy, multi-page) ─────────────────────────

def _norm_header(cells: list) -> list[str]:
    return [str(h).strip().lower() if h else "" for h in cells]


def _clean_row(raw: list, headers: list[str]) -> dict | None:
    if not raw or all(v is None or str(v).strip() == "" for v in raw):
        return None
    return {
        headers[i] if i < len(headers) else f"col{i+1}": (v.strip() if isinstance(v, str) else v)
        for i, v in enumerate(raw)
    }


def _extract_tables_for_page(page, strategies: list[dict]) -> list[list[list]]:
    """Try several pdfplumber table strategies on one page, in order, and
    return the first one that finds real tables. Carrier/broker statements
    are inconsistent: some draw ruled grid lines (the default "lines"
    strategy works), many others are plain whitespace-aligned text with no
    visible borders at all (only the "text" strategy finds rows there)."""
    for settings in strategies:
        try:
            tables = page.extract_tables(table_settings=settings) if settings else page.extract_tables()
        except Exception:
            continue
        tables = [t for t in (tables or []) if t and len(t) > 1]
        if tables:
            return tables
    return []


@router.post("/import/pdf")
async def import_pdf(file: UploadFile = File(...), user: models.User = Depends(auth.get_current_user)):
    try:
        import pdfplumber
    except ImportError:
        raise HTTPException(status_code=501, detail="PDF import is not available on the server yet.")

    content = await file.read()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File too large (max 15MB).")

    # Three fallback strategies, tried in order per page: default (ruled
    # lines), then pure text-alignment (no lines at all — the common case
    # for statements exported as plain reports), then a looser text variant
    # with smaller tolerances for tightly-spaced columns.
    strategies = [
        None,
        {"vertical_strategy": "text", "horizontal_strategy": "text"},
        {"vertical_strategy": "text", "horizontal_strategy": "text", "text_x_tolerance": 2, "text_y_tolerance": 2},
    ]

    pages_tables: list[list[list[list]]] = []  # per-page list of tables
    text_preview_parts: list[str] = []
    _MAX_PDF_PAGES = 150  # a real weekly carrier statement is a handful of pages; this just bounds a pathological upload
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if len(pdf.pages) > _MAX_PDF_PAGES:
                raise HTTPException(status_code=400, detail=f"This PDF has too many pages to import (max {_MAX_PDF_PAGES}).")
            for page in pdf.pages:
                pages_tables.append(_extract_tables_for_page(page, strategies))
                text_preview_parts.append(page.extract_text() or "")
                # pdfplumber caches every parsed char/word/rect object per page for
                # the life of the `with` block. Running 3 extraction strategies on a
                # multi-page statement without releasing that cache is what pushed
                # this service past Render's memory limit and triggered an OOM
                # restart — flush it as soon as we're done with each page so peak
                # memory stays roughly flat regardless of page count.
                try:
                    page.flush_cache()
                except Exception:
                    pass
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read this file — is it a valid PDF?")
    finally:
        del content

    # rawTextPreview is a short, truncated snippet shown to the person when no
    # table was found. rawTextByStatement is separate and untruncated — one
    # chunk per statement, keyed by its own printed Settlement ID, used to
    # feed the Statement Parser Adapter (parse_statement_text) so Balances/
    # Deductions/Other Pay sections make it into the Universal Audit Engine
    # regardless of whether the grid-table extraction below found anything.
    full_text = "\n".join(text_preview_parts)
    raw_text_by_stmt = split_statements_with_ids(full_text)

    all_tables = [t for page_tables in pages_tables for t in page_tables]
    if not all_tables:
        return {
            "headers": [], "rows": [],
            "rawTextPreview": full_text[:4000],
            "rawTextByStatement": raw_text_by_stmt,
            "note": "No structured table detected in this PDF, even after trying both ruled-line and text-alignment extraction. Review the raw text preview and enter data manually, or try a cleaner export from the carrier portal.",
        }

    # Group tables by matching header row so a statement that spans several
    # pages (the normal case for a weekly report) gets all its rows merged
    # into one table, instead of only the single biggest page winning and
    # the rest being silently dropped.
    groups: list[dict] = []  # [{headers_norm, headers, rows: [...]}]
    for tbl in all_tables:
        raw_headers = tbl[0]
        headers_norm = _norm_header(raw_headers)
        group = next((g for g in groups if g["headers_norm"] == headers_norm), None)
        if group is None:
            headers = [str(h).strip() if h else f"col{i+1}" for i, h in enumerate(raw_headers)]
            group = {"headers_norm": headers_norm, "headers": headers, "rows_raw": []}
            groups.append(group)
        for raw in tbl[1:]:
            # Skip a repeated header row (common when a table restarts on
            # each new page with the same column titles).
            if _norm_header(raw) == headers_norm:
                continue
            group["rows_raw"].append(raw)

    best_group = max(groups, key=lambda g: len(g["rows_raw"]))
    out_rows = [r for r in (_clean_row(raw, best_group["headers"]) for raw in best_group["rows_raw"]) if r]

    extra_note = ""
    if len(groups) > 1:
        extra_note = f" {len(groups)-1} other, differently-shaped table(s) on this PDF were ignored — if this looks wrong, the statement may mix formats mid-document."

    return {
        "headers": best_group["headers"], "rows": out_rows,
        "rawTextPreview": full_text[:4000],
        "rawTextByStatement": raw_text_by_stmt,
        "note": f"Extracted {len(out_rows)} row(s) across {sum(1 for pt in pages_tables if pt)} page(s) with matching columns.{extra_note} Please review before saving.",
    }


# ───── AI file reader (Claude) ─────
# For files the grid parsers above can't make sense of (settlement PDFs with
# the driver/week in a header, reports with title rows, subtotals, several
# tables per sheet). Returns rows in the same {headers, rows, note} shape as
# /import/xlsx and /import/pdf, using the field names the frontend's import
# logic already understands — so everything downstream (driver matching,
# pending-approval queue, statement-correction review) is unchanged. Nothing
# is written to the database here.

_AI_IMPORT_MAX_BYTES = 15 * 1024 * 1024
_AI_IMPORT_PER_HOUR = 40  # per company — bounds API cost if someone loops uploads


@router.get("/import/ai/status")
def import_ai_status(user: models.User = Depends(auth.get_current_user)):
    return {"configured": ai_extract.is_configured(), "resources": list(ai_extract.RESOURCES.keys())}


@router.post("/import/ai")
async def import_ai(
    request: Request,
    resource: str = Form(...),
    file: UploadFile = File(...),
    user: models.User = Depends(auth.get_current_user),
):
    if resource not in ai_extract.RESOURCES:
        raise HTTPException(status_code=400, detail="Unknown upload type.")
    if not ai_extract.is_configured():
        raise HTTPException(status_code=503, detail="The AI file reader is not configured. Set ANTHROPIC_API_KEY in Render → Environment.")
    name = (file.filename or "upload").strip()
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    kind = {"pdf": "pdf", "xlsx": "xlsx", "xlsm": "xlsx", "csv": "csv"}.get(ext)
    if not kind:
        raise HTTPException(status_code=400, detail="Unsupported file type — use .xlsx, .csv or .pdf.")

    rl_key = f"ai-import:{user.tenant_id}"
    check_rate_limit(request, extra=rl_key, max_attempts=_AI_IMPORT_PER_HOUR, window_seconds=3600)

    content = await file.read()
    if len(content) > _AI_IMPORT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 15MB).")
    if not content:
        raise HTTPException(status_code=400, detail="This file is empty.")

    record_attempt(request, extra=rl_key)
    try:
        return await run_in_threadpool(ai_extract.extract, resource, kind, name, content)
    except ai_extract.AIExtractError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    finally:
        del content


# ───── Statement Parser Adapter (Rule 11) ─────
# Takes a statement's raw extracted text (e.g. rawTextPreview from /import/pdf)
# and splits it into the standard Earnings/Deductions/Other Pay/Balances
# structure, then persists it to statement_raw_sections so the Audit Engine
# (Phase 3) never has to re-parse raw text — it only ever reads this structure.
class ParseSectionsRequest(BaseModel):
    statement_id: str = Field(max_length=100)
    raw_text: str
    driver_id: str | None = Field(default=None, max_length=100)
    gross: float | None = None
    run_audit: bool = False


@router.post("/parse-sections")
def parse_sections(
    body: ParseSectionsRequest,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    parsed = parse_statement_text(body.raw_text)
    out = parsed.as_dict()

    # Replace any previous parse of this statement (re-upload = re-parse, not append)
    db.query(mp.StatementRawSection).filter(
        mp.StatementRawSection.tenant_id == user.tenant_id,
        mp.StatementRawSection.statement_id == body.statement_id,
    ).delete()
    for section_type in SECTION_TYPES:
        rows = out[section_type]
        if not rows and not out["unmatched"]:
            continue
        db.add(mp.StatementRawSection(
            tenant_id=user.tenant_id, statement_id=body.statement_id,
            driver_id=body.driver_id,
            section_type=section_type, raw_text="\n".join(r["text"] for r in rows),
            structured_json={"rows": rows, "netPay": out["net_pay"]},
        ))
    # The statement's own header metadata (driver/period/pay-to) and each
    # section's own stated "Total:" line — stored once per statement as a
    # dedicated row (section_type="header") so the audit engine can cross-
    # check a computed sum against the carrier's own stated figures without
    # re-parsing raw text (Rule 4/11: the engine only ever reads this
    # structure).
    db.add(mp.StatementRawSection(
        tenant_id=user.tenant_id, statement_id=body.statement_id,
        driver_id=body.driver_id, section_type="header", raw_text=None,
        structured_json={"header": out["header"], "sectionTotals": out["section_totals"]},
    ))
    db.commit()

    # §5.1: append this statement's Balances to the driver's append-only
    # balance history (and register an unseen driver as PENDING, §5.3).
    if body.driver_id:
        from app.governance import record_balances
        hdr = out["header"] or {}
        ps, pe = hdr.get("period_start"), hdr.get("period_end")
        record_balances(
            db, user.tenant_id, body.driver_id, body.statement_id,
            f"{ps}..{pe}" if ps and pe else (ps or pe),
            out["balances"], hdr.get("driver_name"),
        )

    alerts_out = None
    if body.run_audit:
        from app.audit_engine import run_audit_for_statement, generate_ai_notes_for_alerts
        new_alerts = run_audit_for_statement(db, user.tenant_id, body.statement_id, body.driver_id, body.gross)
        generate_ai_notes_for_alerts(db, new_alerts)
        alerts_out = [{
            "id": a.id, "ruleCode": a.rule_code, "title": a.title, "description": a.description,
            "expectedValue": a.expected_value, "actualValue": a.actual_value,
            "severity": a.severity, "status": a.status, "aiNote": a.ai_note,
        } for a in new_alerts]

    total_found = sum(len(out[s]) for s in SECTION_TYPES)
    return {
        "statementId": body.statement_id,
        "sections": {k: out[k] for k in SECTION_TYPES},
        "netPay": out["net_pay"],
        "header": out["header"],
        "sectionTotals": out["section_totals"],
        "unmatchedLineCount": len(out["unmatched"]),
        "unmatchedPreview": out["unmatched"][:20],
        "alerts": alerts_out,
        "note": (
            f"{total_found} line(s) sorted into sections across "
            f"{sum(1 for s in SECTION_TYPES if out[s])} section(s)."
            + (f" {len(out['unmatched'])} line(s) before any recognized section header were not classified — "
               "if this is most of the statement, the section-header wording in this format doesn't match "
               "what the parser looks for yet and needs a real sample to tune against."
               if out["unmatched"] else "")
        ),
    }
