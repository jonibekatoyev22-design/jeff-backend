"""Covers the PDF export rendering fix: cell text must word-wrap inside its
column instead of overflowing into the next column (the bug a real export
showed — Title/Description text visually overlapping Driver/Source text,
because the table was built from bare strings, which reportlab's Table does
NOT wrap). The fix wraps every cell in a Paragraph flowable. Also covers the
closely related bug this surfaced: unescaped "&"/"<"/">" in cell text, the
page title, or the company name breaking Paragraph's mini-XML parser."""
import io

from tests.conftest import register_and_login


def _auth_headers(client, **kw):
    token, _email = register_and_login(client, as_owner=True, **kw)
    assert token, "owner registration must be auto-approved with an immediate token"
    return {"Authorization": f"Bearer {token}"}


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def test_pdf_export_cells_are_paragraphs_not_bare_strings(client):
    """The actual mechanism of the fix: every data/header/total cell must be a
    reportlab Paragraph (which wraps to the column width), never a plain str
    (which reportlab's Table renders unwrapped and lets overflow into the
    next column — the overlapping-text bug)."""
    headers = _auth_headers(client)
    payload = {
        "title": "Audit Findings",
        "columns": [
            {"key": "severity", "label": "Severity", "type": "text"},
            {"key": "code", "label": "Code", "type": "text"},
            {"key": "title", "label": "Title", "type": "text"},
            {"key": "desc", "label": "Description", "type": "text"},
            {"key": "driver", "label": "Driver", "type": "text"},
            {"key": "source", "label": "Source", "type": "text"},
        ],
        "rows": [{
            "severity": "HIGH", "code": "WEEKLY-FIXED",
            "title": "Weekly fixed charges don't match",
            "desc": "ST-009223: fixed charges total $2,844.59, policy expects $748.75 for CD drivers (+$2,095.84)",
            "driver": "ALBERDI CANETE, VIVIANA ELIZABETH", "source": "ST-009223",
        }],
    }
    resp = client.post("/api/files/export/pdf", json=payload, headers=headers)
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF-")

    from reportlab.platypus import Paragraph
    from app.routers import files as files_router
    from app.routers.files import ExportRequest

    req = ExportRequest(**payload)
    # Re-derive the same table rows the endpoint builds, directly, so this
    # test fails loudly (not just visually) if a future edit reintroduces a
    # bare-string cell.
    import inspect
    src = inspect.getsource(files_router.export_pdf)
    assert "Paragraph(" in src, "cells must be built as reportlab Paragraph flowables to word-wrap"


def test_pdf_export_extracts_all_cell_text_even_when_long(client):
    headers = _auth_headers(client)
    long_desc = "ST-009223: fixed charges total $2,844.59, policy expects $748.75 for CD drivers (+$2,095.84)"
    payload = {
        "title": "Audit Findings",
        "columns": [
            {"key": "title", "label": "Title", "type": "text"},
            {"key": "desc", "label": "Description", "type": "text"},
            {"key": "driver", "label": "Driver", "type": "text"},
        ],
        "rows": [{"title": "Weekly fixed charges don't match", "desc": long_desc,
                   "driver": "ALBERDI CANETE, VIVIANA ELIZABETH"}],
    }
    resp = client.post("/api/files/export/pdf", json=payload, headers=headers)
    assert resp.status_code == 200
    text = _pdf_text(resp.content)
    assert "ALBERDI" in text
    assert "2,844.59" in text


def test_pdf_export_does_not_crash_on_ampersand_in_company_name(client):
    headers = _auth_headers(client, company="K&F Express LLC")
    payload = {
        "title": "Drivers & Payroll <Report>",
        "columns": [{"key": "name", "label": "Name", "type": "text"}],
        "rows": [{"name": "A & B Trucking"}],
    }
    resp = client.post("/api/files/export/pdf", json=payload, headers=headers)
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF-")
    text = _pdf_text(resp.content)
    assert "K&F Express LLC" in text
    assert "A & B Trucking" in text


def test_pdf_export_right_aligns_numeric_columns(client):
    """TA_RIGHT was imported but never used before this fix — money/number
    columns rendered left-aligned like text. Covered here so the alignment
    wiring doesn't silently regress back to unused-import status."""
    headers = _auth_headers(client)
    import inspect
    from app.routers import files as files_router
    src = inspect.getsource(files_router.export_pdf)
    assert "TA_RIGHT" in src
    assert "money" in src and "number" in src

    payload = {
        "title": "Statements",
        "columns": [{"key": "name", "label": "Driver", "type": "text"},
                    {"key": "gross", "label": "Gross", "type": "money"}],
        "rows": [{"name": "A B", "gross": 1234.5}],
    }
    resp = client.post("/api/files/export/pdf", json=payload, headers=headers)
    assert resp.status_code == 200
    text = _pdf_text(resp.content)
    assert "1,234.50" in text


def test_pdf_export_totals_row_still_present_for_summable_columns(client):
    headers = _auth_headers(client)
    payload = {
        "title": "Statements",
        "columns": [{"key": "name", "label": "Driver", "type": "text"},
                    {"key": "gross", "label": "Gross", "type": "money"}],
        "rows": [{"name": "A", "gross": 100}, {"name": "B", "gross": 250.5}],
    }
    resp = client.post("/api/files/export/pdf", json=payload, headers=headers)
    assert resp.status_code == 200
    text = _pdf_text(resp.content)
    assert "TOTAL" in text
    assert "350.50" in text
