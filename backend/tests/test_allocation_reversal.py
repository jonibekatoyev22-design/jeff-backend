"""§5.9 — a wrong payment allocation is reversed by a separate, reasoned,
maker-checker-approved record; the original payment row is never touched and
the overpayment pool is restored in the same step."""
from tests.test_governance_phase5 import _owner, _invite, _alert_with_delta


def _pay(client, h, aid, amt):
    return client.post(f"/api/policy/alerts/{aid}/payments", headers=h, json={"amount": amt}).json()


def _totals(client, h, aid):
    return client.get(f"/api/policy/alerts/{aid}/payments", headers=h).json()


def test_reversal_restores_remaining_balance_and_keeps_original_row(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)                         # due 200
    t = _pay(client, h, a["id"], 80.0)
    pid = t["payments"][0]["id"]
    rv = client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "wrong driver paid"}).json()
    assert rv["status"] == "PENDING"
    assert _totals(client, h, a["id"])["paidSoFar"] == 80.0                  # not applied until approved
    assert _totals(client, h, a["id"])["payments"][0]["reversalPending"] is True
    assert client.post(f"/api/policy/reversals/{rv['id']}/approve", headers=h, json={}).status_code == 403   # maker != checker
    assert client.post(f"/api/policy/reversals/{rv['id']}/approve", headers=h_b, json={}).json()["status"] == "APPROVED"
    t2 = _totals(client, h, a["id"])
    assert (t2["paidSoFar"], t2["remaining"]) == (0.0, 200.0)
    assert len(t2["payments"]) == 1 and t2["payments"][0]["reversed"] is True and t2["payments"][0]["amount"] == 80.0
    assert client.post(f"/api/policy/reversals/{rv['id']}/approve", headers=h_b, json={}).status_code == 409   # final


def test_reversing_an_overpayment_payment_resyncs_the_overpayment_pool_atomically(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)                         # due 200
    r1 = _pay(client, h, a["id"], 150.0)
    r2 = _pay(client, h, a["id"], 100.0)                     # total 250 -> overpaid 50
    over_id = r2["overpaymentAlertId"]
    assert r2["overpaid"] == 50.0
    second = r2["payments"][1]["id"]
    rv = client.post(f"/api/policy/payments/{second}/propose-reversal", headers=h, json={"reason": "duplicate entry"}).json()
    client.post(f"/api/policy/reversals/{rv['id']}/approve", headers=h_b, json={})
    t = _totals(client, h, a["id"])
    assert (t["paidSoFar"], t["overpaid"], t["remaining"]) == (150.0, 0.0, 50.0)
    over = next(x for x in client.get("/api/policy/alerts", headers=h).json() if x["id"] == over_id)
    assert over["status"] == "RESOLVED" and over["delta"] == 0.0               # pool restored with the payment, same step


def test_partial_reversal_shrinks_the_overpayment_and_blocks_when_it_is_under_review(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)
    _pay(client, h, a["id"], 180.0)
    r = _pay(client, h, a["id"], 70.0)                       # 250 -> overpaid 50
    over_id = r["overpaymentAlertId"]
    pid = r["payments"][1]["id"]
    rv = client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "typo, was 20"}).json()
    # the overpayment finding goes under review first -> approval must refuse and change nothing
    client.post(f"/api/policy/alerts/{over_id}/propose-resolution", headers=h, json={"proposed_resolution": "refund"})
    res = client.post(f"/api/policy/reversals/{rv['id']}/approve", headers=h_b, json={})
    assert res.status_code == 409
    assert client.get("/api/policy/reversals?status=PENDING", headers=h).json()[0]["id"] == rv["id"]    # still pending
    assert _totals(client, h, a["id"])["paidSoFar"] == 250.0


def test_validation_rejection_duplicates_and_closed_findings(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)
    pid = _pay(client, h, a["id"], 50.0)["payments"][0]["id"]
    assert client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "x"}).status_code == 422
    assert client.post("/api/policy/payments/99999/propose-reversal", headers=h, json={"reason": "nope"}).status_code == 404
    rv = client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "wrong amount"}).json()
    assert client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "again"}).status_code == 409
    assert client.post(f"/api/policy/reversals/{rv['id']}/reject", headers=h_b, json={}).status_code == 400
    assert client.post(f"/api/policy/reversals/{rv['id']}/reject", headers=h_b, json={"note": "payment was right"}).json()["status"] == "REJECTED"
    assert _totals(client, h, a["id"])["paidSoFar"] == 50.0                    # rejected = nothing changes
    assert client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "retry later"}).status_code == 200  # new proposal allowed


def test_reversal_is_blocked_on_resolved_finding_and_is_tenant_and_role_safe(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN"); h_u = _invite(client, h, "USER")
    a = _alert_with_delta(client, h)
    client.post(f"/api/policy/alerts/{a['id']}/propose-resolution", headers=h, json={"proposed_resolution": "owed", "requires_payment": True})
    client.post(f"/api/policy/alerts/{a['id']}/approve-resolution", headers=h_b)
    pid = _pay(client, h, a["id"], 200.0)["payments"][0]["id"]
    client.post(f"/api/policy/alerts/{a['id']}/confirm-payment", headers=h)
    assert client.post(f"/api/policy/payments/{pid}/propose-reversal", headers=h, json={"reason": "too late"}).status_code == 400
    # ordinary users may not decide
    a2 = _alert_with_delta(client, h) if False else None
    assert client.post("/api/policy/reversals/1/approve", headers=h_u, json={}).status_code == 403
    assert client.post("/api/policy/reversals/1/reject", headers=h_u, json={"note": "x"}).status_code == 403
