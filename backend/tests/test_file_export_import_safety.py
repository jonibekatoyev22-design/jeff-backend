"""Covers the file-export/import hardening: formula-injection defusing on
export, and size/row/page caps on export and import to prevent memory- or
CPU-exhaustion DoS from an oversized or maliciously-shaped file."""
import io

from tests.conftest import register_and_login


def _auth_headers(client):
    token, _email = register_and_login(client, as_owner=True)
    assert token, "owner registration must be auto-approved with an immediate token"
    return {"Authorization": f"Bearer {token}"}


def test_xlsx_export_defuses_leading_formula_characters(client):
    headers = _auth_headers(client)
    payload = {
        "title": "Drivers",
        "columns": [{"key": "name", "label": "Name", "type": "text"}],
        "rows": [
            {"name": "=HYPERLINK(\"http://evil\",\"click\")"},
            {"name": "+SUM(1,1)"},
            {"name": "@SUM(1,1)"},
            {"name": "-2+3"},
            {"name": "Normal Driver"},
        ],
    }
    resp = client.post("/api/files/export/xlsx", json=payload, headers=headers)
    assert resp.status_code == 200

    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(resp.content))
    ws = wb.active
    values = [ws.cell(row=r, column=1).value for r in range(6, 11)]
    assert values[0].startswith("'="), "a leading '=' must be defused with a quote prefix"
    assert values[1].startswith("'+")
    assert values[2].startswith("'@")
    assert values[3].startswith("'-")
    assert values[4] == "Normal Driver", "an ordinary value must pass through unchanged"


def test_xlsx_export_rejects_too_many_rows():
    from app.routers.files import ExportRequest, ExportColumn
    import pytest
    with pytest.raises(Exception):
        ExportRequest(
            title="Huge",
            columns=[ExportColumn(key="a", label="A")],
            rows=[{"a": i} for i in range(50_001)],
        )


def test_xlsx_export_accepts_row_count_at_the_cap():
    from app.routers.files import ExportRequest, ExportColumn
    req = ExportRequest(
        title="AtCap",
        columns=[ExportColumn(key="a", label="A")],
        rows=[{"a": i} for i in range(50_000)],
    )
    assert len(req.rows) == 50_000


def test_import_xlsx_rejects_oversized_file(client):
    headers = _auth_headers(client)
    big = io.BytesIO(b"0" * (16 * 1024 * 1024))
    resp = client.post(
        "/api/files/import/xlsx",
        files={"file": ("big.xlsx", big, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=headers,
    )
    assert resp.status_code == 413


def test_import_pdf_rejects_oversized_file(client):
    headers = _auth_headers(client)
    big = io.BytesIO(b"0" * (16 * 1024 * 1024))
    resp = client.post(
        "/api/files/import/pdf",
        files={"file": ("big.pdf", big, "application/pdf")},
        headers=headers,
    )
    assert resp.status_code == 413


def test_import_xlsx_rejects_garbage_content(client):
    headers = _auth_headers(client)
    bad = io.BytesIO(b"this is not a real xlsx file")
    resp = client.post(
        "/api/files/import/xlsx",
        files={"file": ("notreal.xlsx", bad, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=headers,
    )
    assert resp.status_code == 400


def test_import_pdf_rejects_garbage_content(client):
    headers = _auth_headers(client)
    bad = io.BytesIO(b"this is not a real pdf file")
    resp = client.post(
        "/api/files/import/pdf",
        files={"file": ("notreal.pdf", bad, "application/pdf")},
        headers=headers,
    )
    assert resp.status_code == 400


def test_import_xlsx_requires_auth(client):
    small = io.BytesIO(b"irrelevant")
    resp = client.post(
        "/api/files/import/xlsx",
        files={"file": ("f.xlsx", small, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp.status_code == 401
