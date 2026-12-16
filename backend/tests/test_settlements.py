"""Knowledge Base §5.4 — final settlement decisions are maker-checker."""
from tests.conftest import unique_email, register_and_login
from tests.test_governance_phase5 import _auth, _invite, _parse, _raw

BODY = {"driver_id": "drv-1", "decision_type": "REFUND", "balance_type": "ESCROW", "amount": 800.0, "reason": "Driver left, escrow returned"}


def _setup(client):
    t, _ = register_and_login(client, as_owner=True)
    h = _auth(t)
    _parse(client, h, "S1", _raw("S1"), audit=False)       # registers drv-1
    return h


def test_proposer_cannot_approve_own_decision_and_other_admin_can(client):
    h = _setup(client)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    d = client.post("/api/settlements", headers=h, json=BODY).json()
    assert d["status"] == "PENDING"
    assert client.post(f"/api/settlements/{d['id']}/approve", headers=h, json={}).status_code == 403
    assert client.post(f"/api/settlements/{d['id']}/reject", headers=h, json={"note": "no"}).status_code == 403
    r = client.post(f"/api/settlements/{d['id']}/approve", headers=h_b, json={})
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    assert r.json()["decidedBy"] != r.json()["proposedBy"]


def test_ordinary_user_can_propose_but_never_decide(client):
    h = _setup(client)
    h_u = _invite(client, h, "USER")
    d = client.post("/api/settlements", headers=h_u, json=BODY)
    assert d.status_code == 200
    assert client.post(f"/api/settlements/{d.json()['id']}/approve", headers=h_u, json={}).status_code == 403
    assert client.post(f"/api/settlements/{d.json()['id']}/approve", headers=h, json={}).json()["status"] == "APPROVED"


def test_decision_is_final_and_reject_needs_reason(client):
    h = _setup(client)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    d = client.post("/api/settlements", headers=h, json=BODY).json()
    assert client.post(f"/api/settlements/{d['id']}/reject", headers=h_b, json={}).status_code == 400
    assert client.post(f"/api/settlements/{d['id']}/reject", headers=h_b, json={"note": "wrong amount"}).json()["status"] == "REJECTED"
    assert client.post(f"/api/settlements/{d['id']}/approve", headers=h_b, json={}).status_code == 409
    # a changed mind is a new proposal
    assert client.post("/api/settlements", headers=h, json=BODY).status_code == 200
    assert len(client.get("/api/settlements", headers=h).json()) == 2


def test_validation_and_duplicates(client):
    h = _setup(client)
    bad = [{**BODY, "amount": 0}, {**BODY, "amount": -5}, {**BODY, "decision_type": "GIFT"},
           {**BODY, "reason": "x"}, {**BODY, "amount": 2e12}, {**BODY, "evidence_ids": [999]}]
    for b in bad:
        assert client.post("/api/settlements", headers=h, json=b).status_code in (400, 422), b
    assert client.post("/api/settlements", headers=h, content='{"driver_id":"drv-1","decision_type":"REFUND","amount":NaN,"reason":"abc"}',
                       ).status_code in (400, 422)
    assert client.post("/api/settlements", headers=h, json={**BODY, "driver_id": "ghost"}).status_code == 404
    assert client.post("/api/settlements", headers=h, json=BODY).status_code == 200
    assert client.post("/api/settlements", headers=h, json=BODY).status_code == 409


def test_tenant_isolation(client):
    h = _setup(client)
    d = client.post("/api/settlements", headers=h, json=BODY).json()
    email_b = unique_email("companyb")
    client.post("/api/auth/register", json={"email": email_b, "password": "StrongPass123", "fullName": "B", "companyName": "Co B"})
    pid = next(u["id"] for u in client.get("/api/auth/pending", headers=h).json() if u["email"] == email_b)
    client.post(f"/api/auth/approve/{pid}", headers=h)
    h2 = _auth(client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"])
    assert client.get("/api/settlements", headers=h2).json() == []
    assert client.post(f"/api/settlements/{d['id']}/approve", headers=h2, json={}).status_code == 404
