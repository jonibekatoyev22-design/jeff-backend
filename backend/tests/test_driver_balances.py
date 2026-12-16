"""GET /api/audit/driver-balances — the deliverable behind the frontend's
"Driver Balances" page (app.html ROUTES.driver_balances). Builds its answer
entirely from StatementRawSection rows (written by /api/files/parse-sections)
and OPEN AuditAlert rows, so this exercises the whole pipeline: parse a
statement's raw text -> store sections -> run audit -> roll it up here."""
from tests.conftest import register_and_login


def _auth(client):
    token, _ = register_and_login(client, as_owner=True)
    return {"Authorization": f"Bearer {token}"}


def _statement_raw(stmt_id: str, escrow: str, loan: str = "0.00") -> str:
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt_id}   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $3,000.00
Balances
Description                 Total amount                Note
(L) Escrow                  (${escrow})                 Escrow
(L) Loan                    (${loan})                 Loan
Powered by datatruck.io
"""


def _parse(client, h, stmt_id, raw_text, driver_id="drv-1"):
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": stmt_id, "raw_text": raw_text, "driver_id": driver_id, "gross": 4730.00, "run_audit": True,
    })
    assert r.status_code == 200, r.text
    return r.json()


def test_no_statements_yet_returns_empty_rows(client):
    h = _auth(client)
    r = client.get("/api/audit/driver-balances", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"rows": []}


def test_single_statement_has_no_prior_or_delta(client):
    h = _auth(client)
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00", "100.00"))
    rows = client.get("/api/audit/driver-balances", headers=h).json()["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["driverId"] == "drv-1"
    assert row["latestStatementId"] == "ST-WK1"
    assert row["escrowBalance"] == 800.00
    assert row["priorEscrowBalance"] is None
    assert row["escrowDelta"] is None
    assert row["nonEscrowBalanceTotal"] == 100.00  # the Loan line


def test_two_statements_show_escrow_trend_and_running_non_escrow_total(client):
    h = _auth(client)
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00", "100.00"))
    _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "1000.00", "50.00"))
    rows = client.get("/api/audit/driver-balances", headers=h).json()["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["latestStatementId"] == "ST-WK2"
    assert row["escrowBalance"] == 1000.00
    assert row["priorEscrowBalance"] == 800.00
    assert row["escrowDelta"] == 200.00
    # Non-escrow (Loan) accumulates across both weeks: 100 + 50.
    assert row["nonEscrowBalanceTotal"] == 150.00
    # Escrow moved exactly as configured (800 -> 1000 with weeklyMax 200), so
    # R6 shouldn't have fired and openAlertCount should be 0.
    assert row["openAlertCount"] == 0


def test_unexplained_escrow_change_shows_up_as_an_open_alert(client):
    h = _auth(client)
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00"))
    _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "850.00"))  # should be 1000, short by 150
    rows = client.get("/api/audit/driver-balances", headers=h).json()["rows"]
    row = rows[0]
    assert row["escrowDelta"] == 50.00
    assert row["openAlertCount"] == 1


def test_resolving_the_alert_drops_it_from_the_open_count(client):
    # §5.6 maker-checker: resolving a finding now needs propose (one admin)
    # + approve (a DIFFERENT admin) — a single admin can no longer close it
    # alone via the old single-step PATCH.
    h = _auth(client)
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00"))
    _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "850.00"))
    alerts = client.get("/api/policy/alerts?status=OPEN", headers=h).json()
    r6 = next(a for a in alerts if a["ruleCode"] == "R6_ESCROW_TREND")

    from tests.conftest import unique_email
    email_b = unique_email("secondadmin")
    inv = client.post("/api/auth/invite", headers=h, json={
        "email": email_b, "fullName": "Second Admin", "temp_password": "StrongPass123", "role": "COMPANY_ADMIN",
    })
    assert inv.status_code == 200, inv.text
    tok_b = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"]
    h_b = {"Authorization": f"Bearer {tok_b}"}

    proposed = client.post(f"/api/policy/alerts/{r6['id']}/propose-resolution", headers=h, json={
        "proposed_resolution": "Confirmed with driver, truck swap mid-week.",
    })
    assert proposed.status_code == 200, proposed.text
    assert proposed.json()["status"] == "PENDING_RESOLUTION"

    # The proposer themselves cannot approve their own proposal.
    self_approve = client.post(f"/api/policy/alerts/{r6['id']}/approve-resolution", headers=h)
    assert self_approve.status_code == 403

    approved = client.post(f"/api/policy/alerts/{r6['id']}/approve-resolution", headers=h_b)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "RESOLVED"

    row = client.get("/api/audit/driver-balances", headers=h).json()["rows"][0]
    assert row["openAlertCount"] == 0


def test_driver_balances_isolated_per_tenant(client):
    h_a = _auth(client)
    _parse(client, h_a, "ST-WK1", _statement_raw("ST-WK1", "800.00", "100.00"))
    from tests.conftest import unique_email
    email_b = unique_email("companyb")
    r = client.post("/api/auth/register", json={
        "email": email_b, "password": "StrongPass123", "fullName": "B Admin", "companyName": "Company B",
    })
    assert r.json()["pending"] is True
    pending = client.get("/api/auth/pending", headers=h_a).json()
    user_b_id = next(u["id"] for u in pending if u["email"] == email_b)
    client.post(f"/api/auth/approve/{user_b_id}", headers=h_a)
    tok_b = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"]
    h_b = {"Authorization": f"Bearer {tok_b}"}
    assert client.get("/api/audit/driver-balances", headers=h_b).json() == {"rows": []}
