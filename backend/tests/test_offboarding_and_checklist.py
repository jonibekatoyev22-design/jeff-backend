"""§5.11 offboarding (a departed maker's pending work is never auto-decided) and
§5.3/§5.4 final-settlement checklist reflecting approved decisions."""
from tests.test_governance_phase5 import _auth, _invite, _parse, _raw
from tests.test_governance_maker_checker import _make_open_alert
from tests.conftest import register_and_login, unique_email


def _team_id(client, h, email_fragment=None):
    return client.get("/api/auth/team", headers=h).json()


def _invite_with_id(client, h, role):
    email = unique_email(role.lower())
    r = client.post("/api/auth/invite", headers=h, json={"email": email, "fullName": role, "temp_password": "StrongPass123", "role": role})
    assert r.status_code == 200, r.text
    tok = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123"}).json()["access_token"]
    uid = next(u["id"] for u in client.get("/api/auth/team", headers=h).json() if u["email"] == email)
    return uid, _auth(tok)


def _owner(client):
    return _auth(register_and_login(client, as_owner=True)[0])


# ───── checklist ─────
def test_checklist_reflects_pending_and_approved_decisions_but_never_moves_money(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    cl = client.get("/api/drivers/registry/drv-1/checklist", headers=h).json()
    esc = next(i for i in cl if i["balanceType"] == "escrow")
    assert esc["state"] == "OPEN"
    d = client.post("/api/settlements", headers=h, json={"driver_id": "drv-1", "decision_type": "REFUND", "balance_type": "Escrow", "amount": 800.0, "reason": "left company"}).json()
    esc = next(i for i in client.get("/api/drivers/registry/drv-1/checklist", headers=h).json() if i["balanceType"] == "escrow")
    assert esc["state"] == "PENDING_DECISION"
    client.post(f"/api/settlements/{d['id']}/approve", headers=h_b, json={})
    esc = next(i for i in client.get("/api/drivers/registry/drv-1/checklist", headers=h).json() if i["balanceType"] == "escrow")
    assert esc["state"] == "DECIDED" and esc["decidedAmount"] == 800.0
    # the recorded balance itself is untouched
    hist = client.get("/api/drivers/balance-history?driver_id=drv-1", headers=h).json()
    assert any(r["balanceType"] == "escrow" and r["amount"] == 800.0 for r in hist)


def test_partial_decision_leaves_the_rest_open(client):
    h = _owner(client)
    _parse(client, h, "S1", _raw("S1"), audit=False)
    h_b = _invite(client, h, "COMPANY_ADMIN")
    d = client.post("/api/settlements", headers=h, json={"driver_id": "drv-1", "decision_type": "WRITE_OFF", "balance_type": "escrow", "amount": 300.0, "reason": "partial"}).json()
    client.post(f"/api/settlements/{d['id']}/approve", headers=h_b, json={})
    esc = next(i for i in client.get("/api/drivers/registry/drv-1/checklist", headers=h).json() if i["balanceType"] == "escrow")
    assert esc["state"] == "PARTIAL"


# ───── offboarding ─────
def test_suspending_a_maker_raises_an_alert_and_changes_nothing_pending(client):
    h = _owner(client)
    uid, h_maker = _invite_with_id(client, h, "COMPANY_ADMIN")
    alert = _make_open_alert(client, h)
    assert client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h_maker, json={"proposed_resolution": "paid back"}).status_code == 200
    _parse(client, h, "S1", _raw("S1"), audit=False)
    client.post("/api/settlements", headers=h_maker, json={"driver_id": "drv-1", "decision_type": "REFUND", "amount": 50.0, "reason": "refund it"})
    assert client.post(f"/api/auth/user/{uid}/suspend", headers=h).status_code == 200      # never blocked by pending work
    ov = client.get("/api/policy/offboarding", headers=h).json()
    assert len(ov["alerts"]) == 1 and ov["alerts"][0]["pendingFindings"] == 1 and ov["alerts"][0]["pendingSettlements"] == 1
    assert len(ov["orphanedFindings"]) == 1 and len(ov["orphanedSettlements"]) == 1
    # nothing was auto-approved/rejected and the maker identity is intact
    a = next(x for x in client.get("/api/policy/alerts", headers=h).json() if x["id"] == alert["id"])
    assert a["status"] == "PENDING_RESOLUTION" and a["proposedBy"] == uid
    assert client.get("/api/settlements", headers=h).json()[0]["status"] == "PENDING"


def test_orphaned_finding_can_be_returned_to_open_but_a_live_makers_cannot(client):
    h = _owner(client)
    uid, h_maker = _invite_with_id(client, h, "COMPANY_ADMIN")
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h_maker, json={"proposed_resolution": "x"})
    # maker still active -> refused
    assert client.post(f"/api/policy/alerts/{alert['id']}/return-to-open", headers=h, json={}).status_code == 409
    client.post(f"/api/auth/user/{uid}/suspend", headers=h)
    r = client.post(f"/api/policy/alerts/{alert['id']}/return-to-open", headers=h, json={"note": "evidence unclear"})
    assert r.status_code == 200 and r.json()["status"] == "OPEN"
    log = client.get(f"/api/policy/alerts/{alert['id']}/log", headers=h).json()
    assert any(l["action"] == "RETURNED_OPEN_OFFBOARDING" for l in log)
    # no longer pending -> a second call is refused
    assert client.post(f"/api/policy/alerts/{alert['id']}/return-to-open", headers=h, json={}).status_code == 400


def test_orphaned_finding_can_still_be_approved_by_another_admin(client):
    h = _owner(client)
    uid, h_maker = _invite_with_id(client, h, "COMPANY_ADMIN")
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h_maker, json={"proposed_resolution": "x"})
    client.post(f"/api/auth/user/{uid}/suspend", headers=h)
    assert client.post(f"/api/policy/alerts/{alert['id']}/approve-resolution", headers=h).json()["status"] == "RESOLVED"


def test_no_alert_when_nothing_is_pending_and_acknowledge_flow(client):
    h = _owner(client)
    uid, h_u = _invite_with_id(client, h, "USER")
    client.post(f"/api/auth/user/{uid}/suspend", headers=h)
    assert client.get("/api/policy/offboarding", headers=h).json()["alerts"] == []
    uid2, h_m = _invite_with_id(client, h, "COMPANY_ADMIN")
    _parse(client, h, "S1", _raw("S1"), audit=False)
    client.post("/api/settlements", headers=h_m, json={"driver_id": "drv-1", "decision_type": "REFUND", "amount": 5.0, "reason": "abc"})
    client.post(f"/api/auth/user/{uid2}/suspend", headers=h)
    aid = client.get("/api/policy/offboarding", headers=h).json()["alerts"][0]["id"]
    assert client.post(f"/api/policy/offboarding/{aid}/acknowledge", headers=h).json()["status"] == "ACKNOWLEDGED"
    assert client.get("/api/policy/offboarding", headers=h_u).status_code in (401, 403)   # suspended/ordinary user can't read it


def test_offboarding_is_tenant_scoped_and_admin_only(client):
    h = _owner(client)
    h_user = _invite(client, h, "USER")
    assert client.get("/api/policy/offboarding", headers=h_user).status_code == 403
    assert client.post("/api/policy/offboarding/1/acknowledge", headers=h_user).status_code == 403
    assert client.post("/api/policy/alerts/1/return-to-open", headers=h_user, json={}).status_code == 403
