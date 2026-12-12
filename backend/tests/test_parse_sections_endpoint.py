"""POST /api/files/parse-sections — the bridge between a statement's raw PDF
text (now returned by /import/pdf and /import/ai, see test_ai_file_import.py
and the rawTextByStatement checks there) and the Universal Audit Engine
(app/audit_engine.py). This is the first end-to-end test of that endpoint
itself (sections.py already has unit coverage in test_sections.py)."""
from tests.conftest import register_and_login

TADEE_RAW = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-009170   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Advances:   $0.00
  Reimbursements:   $0.00
  Deductions:   ($1,763.04)
  Other pay:   $700.00
  Net Pay:   $3,666.96
Deductions
Description                 Total amount
Truck Lease                 ($549.11)
Occupational Insurance      ($65.00)
Balances
Description                 Total amount                Note
(L) Escrow                  ($1,000.00)                 Escrow
Powered by datatruck.io
"""


def _auth(client):
    token, _ = register_and_login(client, as_owner=True)
    return {"Authorization": f"Bearer {token}"}


def test_parse_sections_returns_sections_and_runs_audit(client):
    h = _auth(client)
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": "ST-009170",
        "raw_text": TADEE_RAW,
        "driver_id": "drv-1",
        "gross": 4730.00,
        "run_audit": True,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["statementId"] == "ST-009170"
    assert body["header"]["driver_name"] == "TADEE BAHATI"
    assert len(body["sections"]["deductions"]) == 2
    assert len(body["sections"]["balances"]) == 1
    assert body["netPay"] == 3666.96
    # run_audit=True means alerts is a list (possibly empty), never the
    # sentinel None the field defaults to when audit wasn't requested at all.
    assert isinstance(body["alerts"], list)


def test_parse_sections_without_run_audit_skips_alerts(client):
    h = _auth(client)
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": "ST-009170", "raw_text": TADEE_RAW, "driver_id": "drv-1", "gross": 4730.00,
    })
    assert r.status_code == 200, r.text
    assert r.json()["alerts"] is None


def test_reparsing_same_statement_replaces_not_appends(client):
    h = _auth(client)
    for _ in range(2):
        r = client.post("/api/files/parse-sections", headers=h, json={
            "statement_id": "ST-009170", "raw_text": TADEE_RAW, "driver_id": "drv-1", "gross": 4730.00,
        })
        assert r.status_code == 200, r.text
    # Re-parsing twice must not double the deduction rows stored for this
    # statement (a re-upload of a corrected PDF is a replace, not an append —
    # see the same principle already enforced for statement rows themselves
    # in commitStatementRows/approveStatementCorrection on the frontend).
    assert len(r.json()["sections"]["deductions"]) == 2


def test_parse_sections_requires_login(client):
    r = client.post("/api/files/parse-sections", json={
        "statement_id": "ST-1", "raw_text": "x", "driver_id": None, "gross": None,
    })
    assert r.status_code == 401
