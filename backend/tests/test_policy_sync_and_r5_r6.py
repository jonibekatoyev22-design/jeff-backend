"""Phase 3 of the Universal Audit Engine integration (see app.html's
syncPolicyToAuditEngine): the frontend's JSON-blob policy (ESCROW,
DEBT_RECOVERY) gets mirrored into CompanyEscrowPolicy/CompanyDebtRecoveryPolicy
via PUT /api/policy/escrow and PUT /api/policy/debt-recovery every time the
Policy page is saved, so that audit_engine.py's R5/R6 rules — otherwise dead
code against empty tables — actually fire. This exercises that exact path:
set policy through the real endpoints (not by poking the DB directly), then
feed statements through /api/files/parse-sections and confirm the rules read
it back correctly. Neither R5 nor R6 has any prior test coverage."""
from tests.conftest import register_and_login, unique_email


def _auth(client):
    token, _ = register_and_login(client, as_owner=True)
    return {"Authorization": f"Bearer {token}"}


def _second_tenant_header(client, owner_header):
    # Mirrors test_tenant_isolation.py's _two_approved_companies: a second,
    # fully separate tenant (register -> platform-owner approval -> login).
    email_b = unique_email("companyb")
    r = client.post("/api/auth/register", json={
        "email": email_b, "password": "StrongPass123", "fullName": "B Admin", "companyName": "Company B",
    })
    assert r.status_code == 200
    assert r.json()["pending"] is True
    pending = client.get("/api/auth/pending", headers=owner_header).json()
    user_b_id = next(u["id"] for u in pending if u["email"] == email_b)
    assert client.post(f"/api/auth/approve/{user_b_id}", headers=owner_header).status_code == 200
    r = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _statement_raw(stmt_id: str, escrow_amount: str, net_pay: str = "3,000.00") -> str:
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt_id}   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   ${net_pay}
Balances
Description                 Total amount                Note
(L) Escrow                  (${escrow_amount})                 Escrow
Powered by datatruck.io
"""


def _parse(client, h, stmt_id, raw_text, driver_id="drv-1", gross=4730.00):
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": stmt_id, "raw_text": raw_text, "driver_id": driver_id, "gross": gross, "run_audit": True,
    })
    assert r.status_code == 200, r.text
    return r.json()


def test_escrow_policy_set_via_endpoint_is_read_back(client):
    h = _auth(client)
    # Mirrors exactly what syncPolicyToAuditEngine sends for
    # policy.ESCROW = { target: 100000, weeklyMax: 20000 } (cents) -> dollars.
    r = client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    assert r.status_code == 200, r.text
    got = client.get("/api/policy/escrow", headers=h).json()
    assert got == {"targetAmount": 1000.0, "weeklyDeductionAmount": 200.0, "enabled": True}


def test_r6_fires_when_escrow_does_not_move_as_configured(client):
    h = _auth(client)
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    # Week 1: escrow at 800. No prior statement yet, so R6 can't compare — no alert.
    week1 = _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00"))
    assert not any(a["ruleCode"] == "R6_ESCROW_TREND" for a in week1["alerts"])
    # Week 2: escrow should be 800 + 200 = 1000 (capped at target 1000), but the
    # statement shows only 850 — a real, unexplained shortfall.
    week2 = _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "850.00"))
    r6 = [a for a in week2["alerts"] if a["ruleCode"] == "R6_ESCROW_TREND"]
    assert len(r6) == 1, week2["alerts"]
    assert r6[0]["expectedValue"] == 1000.0
    assert r6[0]["actualValue"] == 850.0


def test_r6_silent_when_escrow_moves_exactly_as_configured(client):
    h = _auth(client)
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00"))
    week2 = _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "1000.00"))
    assert not any(a["ruleCode"] == "R6_ESCROW_TREND" for a in week2["alerts"])


def test_r6_silent_when_escrow_policy_never_configured(client):
    # No PUT /api/policy/escrow call at all — mirrors a tenant who hasn't
    # saved a Policy page yet (or saved one with no ESCROW key for some
    # reason). CompanyEscrowPolicy has no enabled row, so R6 must not fire,
    # not even accidentally against stale or default values.
    h = _auth(client)
    _parse(client, h, "ST-WK1", _statement_raw("ST-WK1", "800.00"))
    week2 = _parse(client, h, "ST-WK2", _statement_raw("ST-WK2", "0.00"))
    assert not any(a["ruleCode"] == "R6_ESCROW_TREND" for a in week2["alerts"])


def test_debt_recovery_policy_set_via_endpoint_is_read_back(client):
    h = _auth(client)
    # Mirrors policy.DEBT_RECOVERY = { maxPctOfAvgNetPay: 50 } — the frontend
    # sends min_net_pay_floor: 0 / installment_required_above: null since the
    # Policy page doesn't collect those fields yet (see syncPolicyToAuditEngine).
    r = client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 50.0, "min_net_pay_floor": 0.0, "installment_required_above": None,
    })
    assert r.status_code == 200, r.text
    got = client.get("/api/policy/debt-recovery", headers=h).json()
    assert got == {"maxSingleWeekRecoveryPct": 50.0, "minNetPayFloor": 0.0, "installmentRequiredAbove": None}


def test_policy_is_isolated_per_tenant(client):
    # Tenant A sets an escrow policy; a completely separate tenant B must not
    # see it (same guarantee test_tenant_isolation.py enforces for other
    # endpoints) — otherwise R6 could fire for the wrong company's numbers.
    h_a = _auth(client)
    client.put("/api/policy/escrow", headers=h_a, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    h_b = _second_tenant_header(client, h_a)
    got_b = client.get("/api/policy/escrow", headers=h_b).json()
    assert got_b == {"targetAmount": 0, "weeklyDeductionAmount": 0, "enabled": False}
