"""Direct coverage for app/audit_engine.py's rules R5, R7, R11 — the three
implemented rules that had zero test coverage before this file (R6 is
covered in test_policy_sync_and_r5_r6.py, R10 in test_driver_balances.py).
Everything goes through the real POST /api/files/parse-sections endpoint
(run_audit=True), exactly as the frontend calls it, rather than importing
audit_engine functions directly — so these also exercise the header/
deductions parsing (sections.py) the rules depend on, end to end."""
from tests.conftest import register_and_login


def _auth(client):
    token, _ = register_and_login(client, as_owner=True)
    return {"Authorization": f"Bearer {token}"}


def _parse(client, h, stmt_id, raw_text, driver_id="drv-1", gross=4730.00):
    r = client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": stmt_id, "raw_text": raw_text, "driver_id": driver_id, "gross": gross, "run_audit": True,
    })
    assert r.status_code == 200, r.text
    return r.json()


def _codes(result):
    return [a["ruleCode"] for a in result["alerts"]]


# ───────────────────────── R5 — debt recovery ─────────────────────────

def _statement_with_recovery(stmt_id: str, net_pay: str, recovery_amount: str | None = None) -> str:
    recovery_line = f"Salary Adjustment           (${recovery_amount})\n" if recovery_amount else ""
    deductions_total = recovery_amount or "0.00"
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt_id}   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $2,000.00   Pay to: K&F EXPRESS LLC
  Advances:   $0.00
  Reimbursements:   $0.00
  Deductions:   (${deductions_total})
  Other pay:   $0.00
  Net Pay:   ${net_pay}
Deductions
{recovery_line}Powered by datatruck.io
"""


def test_r5_fires_when_lump_sum_recovery_exceeds_cap_vs_avg_net_pay(client):
    h = _auth(client)
    client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 50.0, "min_net_pay_floor": 0.0, "installment_required_above": None,
    })
    # Two prior weeks, no recovery line, net pay 1000 each -> avg = 1000.
    _parse(client, h, "ST-P1", _statement_with_recovery("ST-P1", "1000.00"))
    _parse(client, h, "ST-P2", _statement_with_recovery("ST-P2", "1000.00"))
    # This week: a 600 lump-sum recovery, cap is 50% of 1000 = 500 -> over cap.
    result = _parse(client, h, "ST-CUR", _statement_with_recovery("ST-CUR", "1400.00", "600.00"))
    r5 = [a for a in result["alerts"] if a["ruleCode"] == "R5_DEBT_RECOVERY_CAP"]
    assert len(r5) == 1, result["alerts"]
    assert r5[0]["expectedValue"] == 500.0
    assert r5[0]["actualValue"] == 600.0


def test_r5_silent_when_recovery_within_cap(client):
    h = _auth(client)
    client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 50.0, "min_net_pay_floor": 0.0, "installment_required_above": None,
    })
    _parse(client, h, "ST-P1", _statement_with_recovery("ST-P1", "1000.00"))
    _parse(client, h, "ST-P2", _statement_with_recovery("ST-P2", "1000.00"))
    result = _parse(client, h, "ST-CUR", _statement_with_recovery("ST-CUR", "1600.00", "400.00"))
    assert "R5_DEBT_RECOVERY_CAP" not in _codes(result)


def test_r5_installment_required_above_threshold(client):
    h = _auth(client)
    client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 100.0, "min_net_pay_floor": 0.0, "installment_required_above": 300.0,
    })
    result = _parse(client, h, "ST-CUR", _statement_with_recovery("ST-CUR", "1400.00", "600.00"))
    r5 = [a for a in result["alerts"] if a["ruleCode"] == "R5_DEBT_RECOVERY_INSTALLMENT_REQUIRED"]
    assert len(r5) == 1
    assert r5[0]["expectedValue"] == 300.0
    assert r5[0]["actualValue"] == 600.0


def test_r5_net_pay_floor(client):
    h = _auth(client)
    client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 100.0, "min_net_pay_floor": 500.0, "installment_required_above": None,
    })
    result = _parse(client, h, "ST-CUR", _statement_with_recovery("ST-CUR", "300.00", "600.00"))
    r5 = [a for a in result["alerts"] if a["ruleCode"] == "R5_NET_PAY_FLOOR"]
    assert len(r5) == 1
    assert r5[0]["severity"] == "CRITICAL"
    assert r5[0]["expectedValue"] == 500.0
    assert r5[0]["actualValue"] == 300.0


def test_r5_silent_when_no_recovery_line_at_all(client):
    h = _auth(client)
    client.put("/api/policy/debt-recovery", headers=h, json={
        "max_single_week_recovery_pct": 1.0, "min_net_pay_floor": 5000.0, "installment_required_above": 1.0,
    })
    # Policy is maximally strict, but there's no salary-adjustment/debt-recovery
    # deduction line at all -> none of R5's three checks should ever run.
    result = _parse(client, h, "ST-CUR", _statement_with_recovery("ST-CUR", "2000.00"))
    assert not any(c.startswith("R5_") for c in _codes(result))


# ───────────────────────── R7 — arithmetic reconciliation ─────────────────────────

def test_r7a_net_pay_identity_mismatch(client):
    h = _auth(client)
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-R7A   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Advances:   $0.00
  Reimbursements:   $0.00
  Deductions:   ($200.00)
  Other pay:   $0.00
  Net Pay:   $750.00
Powered by datatruck.io
"""
    result = _parse(client, h, "ST-R7A", raw)
    r7 = [a for a in result["alerts"] if a["ruleCode"] == "R7_NET_PAY_IDENTITY"]
    assert len(r7) == 1
    assert r7[0]["expectedValue"] == 800.0   # 1000 - 200 + 0 + 0 + 0
    assert r7[0]["actualValue"] == 750.0
    assert r7[0]["severity"] == "CRITICAL"


def test_r7a_silent_when_identity_holds(client):
    h = _auth(client)
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-R7A-OK   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Advances:   $0.00
  Reimbursements:   $0.00
  Deductions:   ($200.00)
  Other pay:   $0.00
  Net Pay:   $800.00
Powered by datatruck.io
"""
    result = _parse(client, h, "ST-R7A-OK", raw)
    assert "R7_NET_PAY_IDENTITY" not in _codes(result)


def test_r7b_deductions_sum_mismatch(client):
    h = _auth(client)
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-R7B   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Deductions:   ($200.00)
  Net Pay:   $800.00
Deductions
Truck Lease                 ($150.00)
Powered by datatruck.io
"""
    result = _parse(client, h, "ST-R7B", raw)
    r7 = [a for a in result["alerts"] if a["ruleCode"] == "R7_DEDUCTIONS_HEADER_MISMATCH"]
    assert len(r7) == 1
    assert r7[0]["expectedValue"] == 200.0
    assert r7[0]["actualValue"] == 150.0


def test_r7b_cash_advance_rows_excluded_from_the_sum(client):
    h = _auth(client)
    # Header Deductions is 150 (matches the Truck Lease line only); a Cash
    # Advance row is also itemized under Deductions but must NOT count toward
    # the sum compared against the header (see the rule's own comment on why
    # DataTruck.io reclassifies Cash Advance into the Advances header bucket).
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-R7B-CA   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Deductions:   ($150.00)
  Net Pay:   $850.00
Deductions
Truck Lease                 ($150.00)
Cash Advance                 ($75.00)
Powered by datatruck.io
"""
    result = _parse(client, h, "ST-R7B-CA", raw)
    assert "R7_DEDUCTIONS_HEADER_MISMATCH" not in _codes(result)


def test_r7c_fuel_subledger_mismatch(client):
    h = _auth(client)
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-R7C   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Deductions:   ($300.00)
  Net Pay:   $700.00
Deductions
Fuel                         ($300.00)
Fuel Transactions
Date          Location           Amount
12/1/2026     Flying J            $120.00
12/3/2026     Pilot               $130.00
Total:                            $250.00
Powered by datatruck.io
"""
    result = _parse(client, h, "ST-R7C", raw)
    r7 = [a for a in result["alerts"] if a["ruleCode"] == "R7_FUEL_SUBLEDGER_MISMATCH"]
    assert len(r7) == 1, result["alerts"]
    assert r7[0]["expectedValue"] == 250.0
    assert r7[0]["actualValue"] == 300.0


# ───────────────────────── R11 — unrecognized charge type ─────────────────────────

def _simple_statement_with_deduction(stmt_id: str, label: str, amount: str) -> str:
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt_id}   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $1,000.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $900.00
Deductions
{label}                 (${amount})
Powered by datatruck.io
"""


def test_r11_silent_when_tenant_has_no_whitelist_yet(client):
    h = _auth(client)
    # No POST /api/policy/charge-whitelist call at all for this tenant.
    result = _parse(client, h, "ST-R11-NONE", _simple_statement_with_deduction("ST-R11-NONE", "Mystery Fee", "50.00"))
    assert "R11_UNRECOGNIZED_CHARGE_TYPE" not in _codes(result)


def test_r11_fires_for_a_charge_type_not_on_the_whitelist(client):
    h = _auth(client)
    client.post("/api/policy/charge-whitelist", headers=h, json={"section_type": "deductions", "charge_label": "truck lease"})
    result = _parse(client, h, "ST-R11-NEW", _simple_statement_with_deduction("ST-R11-NEW", "Mystery Fee", "50.00"))
    r11 = [a for a in result["alerts"] if a["ruleCode"] == "R11_UNRECOGNIZED_CHARGE_TYPE"]
    assert len(r11) == 1
    assert "Mystery Fee" in r11[0]["description"]


def test_r11_silent_for_a_whitelisted_charge_type(client):
    h = _auth(client)
    client.post("/api/policy/charge-whitelist", headers=h, json={"section_type": "deductions", "charge_label": "mystery fee"})
    result = _parse(client, h, "ST-R11-OK", _simple_statement_with_deduction("ST-R11-OK", "Mystery Fee", "50.00"))
    assert "R11_UNRECOGNIZED_CHARGE_TYPE" not in _codes(result)
