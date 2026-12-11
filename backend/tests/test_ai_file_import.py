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
