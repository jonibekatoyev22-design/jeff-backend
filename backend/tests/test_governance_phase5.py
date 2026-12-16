"""Knowledge Base §5.1-§5.3 (balance history, driver registry, aliases) and
§5.13-§5.14 (PAID immutability, APPROVED_AWAITING_PAYMENT, partial payment /
overpayment) — plus the re-audit dedupe that stops a human-handled finding
from being silently re-raised."""
from tests.conftest import unique_email, register_and_login


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _owner(client):
    t, _ = register_and_login(client, as_owner=True)
    return _auth(t)


def _invite(client, h, role):
    email = unique_email(role.lower())
    r = client.post("/api/auth/invite", headers=h, json={
        "email": email, "fullName": role, "temp_password": "StrongPass123", "role": role})
    assert r.status_code == 200, r.text
    tok = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123"}).json()["access_token"]
    return _auth(tok)


def _raw(stmt, escrow="800.00", loan="100.00", period="Period Start: 11/16/2026   Period End: 11/22/2026"):
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt}   Driver: TADEE BAHATI   Unit Number: 271300F
{period}
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $3,000.00
Balances
Description                 Total amount                Note
(L) Escrow                  (${escrow})                 Escrow
(L) Loan                    (${loan})                 Loan
Powered by datatruck.io
"""


def _parse(client, h, stmt, raw, driver="drv-1", audit=True):
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": stmt, "raw_text": raw, "driver_id": driver, "gross": 4730.0, "run_audit": audit})
    assert r.status_code == 200, r.text
    return r.json()


# ───── §5.1 balance history ─────
def test_history_appends_with_delta_and_registers_driver_pending(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00"), audit=False)
    _parse(client, h, "S2", _raw("S2", loan="250.00"), audit=False)
    rows = client.get("/api/drivers/balance-history?driver_id=drv-1&balance_type=loan", headers=h).json()
    assert [r["amount"] for r in rows] == [100.0, 250.0]
    assert rows[0]["delta"] is None and rows[1]["delta"] == 150.0 and rows[1]["previousAmount"] == 100.0
    reg = client.get("/api/drivers/registry", headers=h).json()
    assert reg[0]["driverId"] == "drv-1" and reg[0]["status"] == "PENDING"


def test_identical_reparse_adds_nothing_and_correction_adds_revision(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00"), audit=False)
    _parse(client, h, "S1", _raw("S1", loan="100.00"), audit=False)
    assert len(client.get("/api/drivers/balance-history?balance_type=loan", headers=h).json()) == 1
    _parse(client, h, "S1", _raw("S1", loan="120.00"), audit=False)
    rows = client.get("/api/drivers/balance-history?balance_type=loan", headers=h).json()
    assert [r["revision"] for r in rows] == [1, 2] and rows[1]["supersedesId"] == rows[0]["id"]
    assert rows[0]["amount"] == 100.0   # the original row is untouched


def test_gap_between_statements_is_flagged_not_estimated(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)
    _parse(client, h, "S9", _raw("S9", loan="200.00", period="Period Start: 12/21/2026   Period End: 12/27/2026"), audit=False)
    last = client.get("/api/drivers/balance-history?balance_type=loan", headers=h).json()[-1]
    assert last["spansGap"] is True


def test_r12_flags_loan_increase_high_and_never_escrow(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00", escrow="800.00"))
    out = _parse(client, h, "S2", _raw("S2", loan="250.00", escrow="900.00"))
    r12 = [a for a in out["alerts"] if a["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE"]
    assert len(r12) == 1 and r12[0]["severity"] == "HIGH" and "loan" in r12[0]["title"]


def test_r12_decrease_is_low(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00"))
    out = _parse(client, h, "S2", _raw("S2", loan="40.00"))
    r12 = [a for a in out["alerts"] if a["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE"]
    assert r12 and r12[0]["severity"] == "LOW"


# ───── §5.3 registry ─────
def test_deactivate_needs_reason_logs_and_lists_open_questions(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00"), audit=False)
    assert client.put("/api/drivers/registry/drv-1/status", headers=h, json={"status": "INACTIVE"}).status_code == 400
    r = client.put("/api/drivers/registry/drv-1/status", headers=h, json={"status": "INACTIVE", "reason": "left company"})
    assert r.status_code == 200, r.text
    kinds = {i["balanceType"] for i in r.json()["finalSettlementChecklist"] if i["kind"] == "BALANCE"}
    assert {"loan", "escrow"} <= kinds
    # history is untouched, and reactivation reuses the same id and logs it
    assert len(client.get("/api/drivers/balance-history?driver_id=drv-1", headers=h).json()) == 2
    client.put("/api/drivers/registry/drv-1/status", headers=h, json={"status": "ACTIVE"})
    log = client.get("/api/drivers/registry/drv-1/log", headers=h).json()
    assert [(l["fromStatus"], l["toStatus"]) for l in log] == [(None, "PENDING"), ("PENDING", "INACTIVE"), ("INACTIVE", "ACTIVE")]


def test_status_change_is_admin_only_and_rejects_bad_values(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)
    h_user = _invite(client, h, "USER")
    assert client.put("/api/drivers/registry/drv-1/status", headers=h_user, json={"status": "ACTIVE"}).status_code == 403
    assert client.put("/api/drivers/registry/drv-1/status", headers=h, json={"status": "DELETED"}).status_code == 400
    assert client.put("/api/drivers/registry/nope/status", headers=h, json={"status": "ACTIVE"}).status_code == 404


# ───── §5.2 aliases ─────
def test_alias_matching_across_name_formats_and_conflict(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)   # registers drv-1 as "TADEE BAHATI"
    m = client.post("/api/drivers/match", headers=h, json={"name": "BAHATI, TADEE"}).json()
    assert m["exact"] is None and m["requiresConfirmation"] is True and m["candidates"][0]["driverId"] == "drv-1"
    assert client.post("/api/drivers/aliases", headers=h, json={"alias": "BAHATI, TADEE", "driver_id": "drv-1"}).status_code == 200
    # a different spelling that normalizes to the same key is now an exact hit
    assert client.post("/api/drivers/match", headers=h, json={"name": "Tadee Bahati LLC"}).json()["exact"] == "drv-1"
    # same name can't be confirmed as someone else
    _parse(client, h, "S2", _raw("S2"), driver="drv-2", audit=False)
    r = client.post("/api/drivers/aliases", headers=h, json={"alias": "tadee bahati", "driver_id": "drv-2"})
    assert r.status_code == 409


def test_aliases_are_tenant_isolated_and_admin_only(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)
    h_user = _invite(client, h, "USER")
    assert client.post("/api/drivers/aliases", headers=h_user, json={"alias": "x y", "driver_id": "drv-1"}).status_code == 403
    client.post("/api/drivers/aliases", headers=h, json={"alias": "T Bahati", "driver_id": "drv-1"})
    email_b = unique_email("b")
    client.post("/api/auth/register", json={"email": email_b, "password": "StrongPass123", "fullName": "B", "companyName": "B Co"})
    pid = next(u["id"] for u in client.get("/api/auth/pending", headers=h).json() if u["email"] == email_b)
    client.post(f"/api/auth/approve/{pid}", headers=h)
    h_b = _auth(client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"])
    assert client.get("/api/drivers/aliases", headers=h_b).json() == []
    assert client.get("/api/drivers/registry", headers=h_b).json() == []
    assert client.get("/api/drivers/balance-history", headers=h_b).json() == []


# ───── §5.13 PAID immutability + ADJUSTMENT_REQUIRED ─────
def test_paid_is_recorded_once_and_never_reverted(client):
    h = _owner(client)
    assert client.get("/api/payments/statements/S1", headers=h).json()["status"] == "UNPAID"
    assert client.post("/api/payments/statements/S1/paid", headers=h, json={"amount": 100.0}).status_code == 200
    assert client.post("/api/payments/statements/S1/paid", headers=h, json={}).status_code == 409
    assert client.get("/api/payments/statements/S1", headers=h).json()["status"] == "PAID"
    assert client.put("/api/payments/statements/S1", headers=h, json={}).status_code == 405
    assert client.delete("/api/payments/statements/S1", headers=h).status_code == 405
    nan = client.post("/api/payments/statements/S2/paid", headers={**h, "Content-Type": "application/json"},
                      content='{"amount": NaN}')
    assert nan.status_code in (400, 422)


def test_reaudit_of_paid_statement_adds_adjustment_required_once(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1", loan="100.00"))
    client.post("/api/payments/statements/S2/paid", headers=h, json={})
    out = _parse(client, h, "S2", _raw("S2", loan="300.00"))
    codes = [a["ruleCode"] for a in out["alerts"]]
    assert "ADJUSTMENT_REQUIRED" in codes
    assert client.get("/api/payments/statements/S2", headers=h).json()["status"] == "PAID"   # untouched


# ───── dedupe on re-audit ─────
def test_reaudit_does_not_recreate_a_finding_already_resolved(client):
    h = _owner(client)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    _parse(client, h, "S1", _raw("S1", loan="100.00"))
    out = _parse(client, h, "S2", _raw("S2", loan="250.00"))
    a = next(x for x in out["alerts"] if x["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE")
    client.post(f"/api/policy/alerts/{a['id']}/propose-resolution", headers=h, json={"proposed_resolution": "new truck loan"})
    client.post(f"/api/policy/alerts/{a['id']}/approve-resolution", headers=h_b)
    again = _parse(client, h, "S2", _raw("S2", loan="250.00"))
    assert not [x for x in again["alerts"] if x["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE"]
    assert len(client.get("/api/policy/alerts", headers=h).json()) == 1


# ───── §5.13/§5.14 finding payments ─────
def _alert_with_delta(client, h):
    _parse(client, h, "S1", _raw("S1", loan="100.00"))
    out = _parse(client, h, "S2", _raw("S2", loan="300.00"))
    return next(x for x in out["alerts"] if x["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE")   # delta 200


def test_partial_then_full_payment_totals_and_awaiting_payment_flow(client):
    h = _owner(client)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)
    client.post(f"/api/policy/alerts/{a['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "driver owes", "requires_payment": True})
    ap = client.post(f"/api/policy/alerts/{a['id']}/approve-resolution", headers=h_b).json()
    assert ap["status"] == "APPROVED_AWAITING_PAYMENT" and ap["awaitingPaymentDays"] == 0 and ap["resolvedBy"] is None

    t = client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": 80.0}).json()
    assert (t["due"], t["paidSoFar"], t["remaining"], t["overpaid"]) == (200.0, 80.0, 120.0, 0.0)
    assert client.post(f"/api/policy/alerts/{a['id']}/confirm-payment", headers=h).status_code == 400   # partial only
    client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": 120.0})
    done = client.post(f"/api/policy/alerts/{a['id']}/confirm-payment", headers=h)
    assert done.status_code == 200 and done.json()["status"] == "RESOLVED"
    assert client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": 1.0}).status_code == 400


def test_overpayment_opens_its_own_finding_and_tracks_the_total(client):
    h = _owner(client)
    a = _alert_with_delta(client, h)
    r = client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": 250.0}).json()
    assert r["overpaid"] == 50.0 and r["overpaymentAlertId"]
    r2 = client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": 10.0}).json()
    assert r2["overpaid"] == 60.0 and r2["overpaymentAlertId"] == r["overpaymentAlertId"]   # one finding, kept in step
    over = next(x for x in client.get("/api/policy/alerts", headers=h).json() if x["id"] == r["overpaymentAlertId"])
    assert over["ruleCode"] == "OVERPAYMENT" and over["delta"] == 60.0 and over["status"] == "OPEN"
    assert client.post(f"/api/policy/alerts/{over['id']}/payments", headers=h, json={"amount": 5.0}).status_code == 400


def test_payment_inputs_are_validated_and_admin_only(client):
    h = _owner(client)
    a = _alert_with_delta(client, h)
    h_user = _invite(client, h, "USER")
    for bad in (0, -5, 1e12):
        assert client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h, json={"amount": bad}).status_code == 400
    assert client.post(f"/api/policy/alerts/{a['id']}/payments", headers=h_user, json={"amount": 5}).status_code == 403
    assert client.post("/api/policy/alerts/999999/payments", headers=h, json={"amount": 5}).status_code == 404
    long_text = "x" * 5000
    assert client.post(f"/api/policy/alerts/{a['id']}/propose-resolution", headers=h,
                       json={"proposed_resolution": long_text}).status_code == 422
