"""AI file reader (/api/files/import/ai). The real Anthropic API is never
called here — ai_extract._post is replaced with a fake that returns canned
replies, so these tests check our side: request shape, schema, row cleanup,
retry-on-400, error mapping, auth, limits."""
import io
import json

import httpx
import pytest

from app import ai_extract
from tests.conftest import register_and_login


def _auth(client):
    token, _ = register_and_login(client, as_owner=True)
    return {"Authorization": f"Bearer {token}"}


def _reply(obj, status=200, stop_reason="end_turn"):
    body = {"model": "claude-test", "stop_reason": stop_reason,
            "content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": json.dumps(obj)}],
            "usage": {"input_tokens": 10, "output_tokens": 20}}
    return httpx.Response(status, json=body, request=httpx.Request("POST", ai_extract.ANTHROPIC_URL))


def _xlsx_bytes(rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(ai_extract.settings, "ANTHROPIC_API_KEY", "test-key")
    calls = []

    def install(replies):
        it = iter(replies)

        def fake_post(payload):
            calls.append(payload)
            return next(it)
        monkeypatch.setattr(ai_extract, "_post", fake_post)
        return calls
    return install


def test_requires_login(client):
    r = client.post("/api/files/import/ai", data={"resource": "fuel"},
                    files={"file": ("a.csv", b"x,y\n1,2\n", "text/csv")})
    assert r.status_code == 401


def test_not_configured_returns_503(client, monkeypatch):
    monkeypatch.setattr(ai_extract.settings, "ANTHROPIC_API_KEY", "")
    h = _auth(client)
    assert client.get("/api/files/import/ai/status", headers=h).json()["configured"] is False
    r = client.post("/api/files/import/ai", headers=h, data={"resource": "fuel"},
                    files={"file": ("a.csv", b"x,y\n1,2\n", "text/csv")})
    assert r.status_code == 503


def test_unknown_resource_and_bad_extension(client, configured):
    configured([])
    h = _auth(client)
    r = client.post("/api/files/import/ai", headers=h, data={"resource": "nope"},
                    files={"file": ("a.csv", b"x\n", "text/csv")})
    assert r.status_code == 400
    r = client.post("/api/files/import/ai", headers=h, data={"resource": "fuel"},
                    files={"file": ("a.docx", b"x", "application/octet-stream")})
    assert r.status_code == 400


def test_statement_pdf_rows_are_returned_in_frontend_field_names(client, configured):
    calls = configured([_reply({
        "rows": [
            {"row_kind": "load", "driver_name": "SMITH JOHN", "period_start": "2026-12-07", "stmt_id": "",
             "load_id": "L-1", "miles": "1000", "gross": "2500.00", "rate": "86", "pay": "2150.00", "label": "", "amount": ""},
            {"row_kind": "deduction", "driver_name": "SMITH JOHN", "period_start": "2026-12-07", "stmt_id": "",
             "load_id": "", "miles": "", "gross": "", "rate": "", "pay": "", "label": "Insurance", "amount": "150.00"},
            {"row_kind": "load", "driver_name": "", "period_start": "", "stmt_id": "", "load_id": "",
             "miles": "", "gross": "", "rate": "", "pay": "", "label": "", "amount": ""},  # empty → dropped
        ],
        "warnings": ["Page 2 had a smudged load number"],
    })])
    pdf = _minimal_pdf()
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "statements"},
                    files={"file": ("week.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["rows"]) == 2
    assert body["rows"][0]["driver_name"] == "SMITH JOHN"
    assert body["rows"][1]["row_kind"] == "deduction"
    assert body["ai"]["warnings"] == ["Page 2 had a smudged load number"]
    assert "driver_name" in body["headers"]

    payload = calls[0]
    blocks = payload["messages"][0]["content"]
    assert blocks[0]["type"] == "document" and blocks[0]["source"]["media_type"] == "application/pdf"
    assert "temperature" not in payload
    schema = payload["output_config"]["format"]["schema"]
    item = schema["properties"]["rows"]["items"]
    assert item["additionalProperties"] is False
    assert item["properties"]["row_kind"]["enum"] == ["load", "deduction", "other_pay"]


def test_statement_pdf_import_also_returns_raw_text_by_statement(client, configured):
    # The AI reply is irrelevant to this test — rawTextByStatement comes from
    # a separate, local (non-AI) pdfplumber pass, run regardless of what
    # Claude returns, so the Universal Audit Engine's Balances section is
    # available even though the AI reader's own row schema has no concept of
    # "balance" rows at all.
    configured([_reply({"rows": [], "warnings": []})])
    pdf = _statement_pdf_with_balances("ST-009170", "TADEE BAHATI")
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "statements"},
                    files={"file": ("week.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "rawTextByStatement" in body
    assert "ST-009170" in body["rawTextByStatement"]
    chunk = body["rawTextByStatement"]["ST-009170"]
    assert "TADEE BAHATI" in chunk
    assert "Escrow" in chunk


def test_non_statement_resource_has_no_raw_text_by_statement(client, configured):
    # rawTextByStatement is a statements-only concept (it feeds the Balances/
    # Deductions/Other Pay parser) — a fuel report shouldn't carry a
    # meaningless empty copy of it by accident.
    calls = configured([_reply({"rows": [], "warnings": []})])
    pdf = _minimal_pdf()
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "fuel"},
                    files={"file": ("week.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    assert r.json()["rawTextByStatement"] == {}
    assert len(calls) == 1


def test_xlsx_is_sent_as_text_with_every_sheet(client, configured):
    calls = configured([_reply({"rows": [{"date": "2026-12-08", "driver_name": "A", "unit": "101", "amount": "50",
                                          "type": "FUEL", "location": "TX"}], "warnings": []})])
    xb = _xlsx_bytes([["FUEL REPORT week of 12/07"], [], ["Date", "Unit", "Amount"], ["2026-12-08", "101", 50]])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "fuel"},
                    files={"file": ("fuel.xlsx", xb, "application/octet-stream")})
    assert r.status_code == 200, r.text
    text = calls[0]["messages"][0]["content"][0]["text"]
    assert "### Sheet:" in text and "FUEL REPORT week of 12/07" in text and "101" in text


def test_retries_with_simpler_request_after_400(client, configured):
    bad = httpx.Response(400, json={"error": {"message": "output_config.effort not supported"}},
                         request=httpx.Request("POST", ai_extract.ANTHROPIC_URL))
    calls = configured([bad, _reply({"rows": [{"name": "DOE JANE", "status": "Company Driver", "mc_code": "",
                                               "unit": "7", "pcode": "", "pay_rate": "$0.65", "pay_to": ""}],
                                     "warnings": []})])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "company_drivers"},
                    files={"file": ("d.csv", b"Name,Status\nDOE JANE,Company Driver\n", "text/csv")})
    assert r.status_code == 200, r.text
    assert len(calls) == 2
    assert "effort" in calls[0]["output_config"] and "effort" not in calls[1]["output_config"]
    assert r.json()["rows"][0]["status"] == "Company Driver"


def test_truncated_reply_asks_user_to_split(client, configured):
    configured([_reply({"rows": []}, stop_reason="max_tokens")])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "fuel"},
                    files={"file": ("f.csv", b"a,b\n1,2\n", "text/csv")})
    assert r.status_code == 413
    assert "Split" in r.json()["detail"]


def test_bad_key_is_reported_without_leaking_details(client, configured):
    configured([httpx.Response(401, json={"error": {"message": "invalid x-api-key sk-secret"}},
                               request=httpx.Request("POST", ai_extract.ANTHROPIC_URL))])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "fuel"},
                    files={"file": ("f.csv", b"a,b\n1,2\n", "text/csv")})
    assert r.status_code == 502
    assert "sk-secret" not in r.text and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_csv_with_quoted_commas_keeps_columns(client, configured):
    calls = configured([_reply({"rows": [], "warnings": ["no data"]})])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "fleet"},
                    files={"file": ("f.csv", b'Driver,Desc\n"Smith, John","Tire, front"\n', "text/csv")})
    assert r.status_code == 200
    text = calls[0]["messages"][0]["content"][0]["text"]
    assert "Smith, John\tTire, front" in text


def test_hourly_cap_per_company(client, configured, monkeypatch):
    monkeypatch.setattr("app.routers.files._AI_IMPORT_PER_HOUR", 2)
    configured([_reply({"rows": [], "warnings": []}) for _ in range(5)])
    h = _auth(client)
    codes = [client.post("/api/files/import/ai", headers=h, data={"resource": "fuel"},
                         files={"file": ("f.csv", b"a,b\n1,2\n", "text/csv")}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def _minimal_pdf() -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, "SETTLEMENT - SMITH JOHN - week 12/07/2026")
    c.showPage()
    c.save()
    return buf.getvalue()


def _statement_pdf_with_balances(stmt_id: str, driver: str) -> bytes:
    """A PDF whose extracted text looks enough like a real DataTruck.io
    statement for the local (non-AI) raw-text pipeline — Statement Date: /
    Settlement: / a Balances section — to make rawTextByStatement work,
    independent of whatever the (mocked) AI call itself returns."""
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    lines = [
        f"K&F Express LLC                 Statement Date: 12/4/2026",
        f"Settlement: {stmt_id}   Driver: {driver}   Unit Number: 271300F",
        "Balances",
        "Description                 Total amount                Note",
        "(L) Escrow                  ($1,000.00)                 Escrow",
        "Powered by datatruck.io",
    ]
    y = 740
    for line in lines:
        c.drawString(40, y, line)
        y -= 16
    c.showPage()
    c.save()
    return buf.getvalue()


def _multi_page_pdf(n_pages: int) -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(n_pages):
        c.drawString(72, 720, f"SETTLEMENT page {i+1}")
        c.showPage()
    c.save()
    return buf.getvalue()


def test_pdf_over_page_limit_is_split_into_chunks_and_merged(client, configured):
    # 150 pages -> split into 2 parts (80 + 70) at PDF_CHUNK_PAGES=80, one
    # Anthropic call per part, rows from both parts merged into one result.
    calls = configured([
        _reply({"rows": [{"row_kind": "load", "driver_name": "SMITH JOHN", "period_start": "2026-12-07",
                           "stmt_id": "", "load_id": "L-1", "miles": "500", "gross": "1000.00", "rate": "86",
                           "pay": "860.00", "label": "", "amount": ""}], "warnings": ["part 1 note"]}),
        _reply({"rows": [{"row_kind": "deduction", "driver_name": "DOE JANE", "period_start": "2026-12-07",
                           "stmt_id": "", "load_id": "", "miles": "", "gross": "", "rate": "", "pay": "",
                           "label": "Insurance", "amount": "450.00"}], "warnings": []}),
    ])
    pdf = _multi_page_pdf(150)
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "statements"},
                    files={"file": ("big.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(calls) == 2, "expected exactly 2 Anthropic calls for a 150-page file at 80-page chunks"
    assert len(body["rows"]) == 2
    names = {row["driver_name"] for row in body["rows"]}
    assert names == {"SMITH JOHN", "DOE JANE"}
    assert body["ai"]["chunked"] == 2
    assert any("part 1 note" in w for w in body["ai"]["warnings"])
    assert any("150-page PDF" in w and "2 parts" in w for w in body["ai"]["warnings"])
    # each chunked call must itself be well under the single-call page cap
    for payload in calls:
        b64 = payload["messages"][0]["content"][0]["source"]["data"]
        import base64 as b64mod
        from pypdf import PdfReader
        n = len(PdfReader(io.BytesIO(b64mod.standard_b64decode(b64))).pages)
        assert n <= ai_extract.PDF_CHUNK_PAGES


def test_pdf_over_hard_cap_is_rejected_without_calling_the_api(client, configured):
    calls = configured([])
    pdf = _multi_page_pdf(ai_extract.MAX_PDF_PAGES_HARD + 1)
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "statements"},
                    files={"file": ("huge.pdf", pdf, "application/pdf")})
    assert r.status_code == 400
    assert "split it into smaller files" in r.json()["detail"].lower()
    assert len(calls) == 0


def test_one_chunk_failing_does_not_fail_the_whole_import(client, configured):
    # First chunk times out, second succeeds -> we still return the rows we
    # could get, with a warning naming the failed part instead of a hard error.
    calls = []
    def fake_post(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise httpx.TimeoutException("slow")
        return _reply({"rows": [{"row_kind": "load", "driver_name": "OK DRIVER", "period_start": "2026-12-07",
                                  "stmt_id": "", "load_id": "", "miles": "", "gross": "", "rate": "", "pay": "",
                                  "label": "", "amount": ""}], "warnings": []})
    configured([])  # sets ANTHROPIC_API_KEY
    import pytest as _pytest
    _mp = _pytest.MonkeyPatch()
    _mp.setattr(ai_extract, "_post", fake_post)
    pdf = _multi_page_pdf(150)
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "statements"},
                    files={"file": ("big2.pdf", pdf, "application/pdf")})
    _mp.undo()
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["rows"]) == 1
    assert body["rows"][0]["driver_name"] == "OK DRIVER"
    assert any("could not be read" in w for w in body["ai"]["warnings"])


def _multi_sheet_driver_workbook(sheet_names):
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for name in sheet_names:
        ws = wb.create_sheet(title=name)
        ws.append(["name", "status", "mc_code", "unit"])
        ws.append([f"DRIVER FOR {name}", "Company Driver", "MCA", "100"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_multi_sheet_company_drivers_workbook_only_reads_first_sheet(client, configured):
    calls = configured([_reply({"rows": [
        {"name": "DRIVER FOR 11.23-11.29", "status": "Company Driver", "mc_code": "MCA", "unit": "100",
         "pcode": "", "pay_rate": "", "pay_to": ""},
    ], "warnings": []})])
    wb_bytes = _multi_sheet_driver_workbook(["11.23-11.29", "11.16-11.22", "11.09-11.15"])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "company_drivers"},
                    files={"file": ("roster.xlsx", wb_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(calls) == 1, "only one Anthropic call for a multi-sheet roster workbook"
    sent_text = calls[0]["messages"][0]["content"][0]["text"]
    assert "11.23-11.29" in sent_text
    assert "11.16-11.22" not in sent_text, "older sheets must not be sent to the model at all"
    assert "11.09-11.15" not in sent_text
    assert any("3 sheets" in w and "11.23-11.29" in w for w in body["ai"]["warnings"])
    assert len(body["rows"]) == 1


def test_single_sheet_company_drivers_workbook_unaffected(client, configured):
    calls = configured([_reply({"rows": [
        {"name": "SOLO DRIVER", "status": "Company Driver", "mc_code": "MCA", "unit": "1",
         "pcode": "", "pay_rate": "", "pay_to": ""},
    ], "warnings": []})])
    wb_bytes = _multi_sheet_driver_workbook(["Sheet1"])
    r = client.post("/api/files/import/ai", headers=_auth(client), data={"resource": "company_drivers"},
                    files={"file": ("roster.xlsx", wb_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert not any("sheets (one per week)" in w for w in body["ai"]["warnings"]), "single-sheet workbook shouldn't trigger the multi-sheet note"
    assert len(body["rows"]) == 1
