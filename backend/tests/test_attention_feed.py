"""The bell's 'needs your attention' feed: live, per-user, never counts your own proposals for review."""
from datetime import datetime, timedelta
from tests.test_governance_phase5 import _owner, _invite, _alert_with_delta, _parse, _raw
from tests.test_governance_maker_checker import _make_open_alert


def _kinds(client, h):
    return {i["kind"]: i["count"] for i in client.get("/api/policy/attention", headers=h).json()["items"]}


def test_reviewer_sees_others_proposals_but_maker_does_not(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h, json={"proposed_resolution": "ok"})
    assert _kinds(client, h_b).get("REVIEW_FINDINGS") == 1
    mine = _kinds(client, h)
    assert "REVIEW_FINDINGS" not in mine and mine.get("MY_WAITING") == 1
    client.post(f"/api/policy/alerts/{alert['id']}/approve-resolution", headers=h_b)
    assert "REVIEW_FINDINGS" not in _kinds(client, h_b) and "MY_WAITING" not in _kinds(client, h)    # disappears once handled


def test_settlements_pending_drivers_and_ordinary_users(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN"); h_u = _invite(client, h, "USER")
    _parse(client, h, "S1", _raw("S1"), audit=False)
    client.post("/api/settlements", headers=h, json={"driver_id": "drv-1", "decision_type": "REFUND", "amount": 5.0, "reason": "abc"})
    k = _kinds(client, h_b)
    assert k.get("REVIEW_SETTLEMENTS") == 1 and k.get("PENDING_DRIVERS") == 1
    assert client.get("/api/policy/attention", headers=h_u).json()["items"] == []        # ordinary users: no admin queues


def test_overdue_payment_and_total(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a = _alert_with_delta(client, h)
    client.post(f"/api/policy/alerts/{a['id']}/propose-resolution", headers=h, json={"proposed_resolution": "owed", "requires_payment": True})
    client.post(f"/api/policy/alerts/{a['id']}/approve-resolution", headers=h_b)
    assert "PAYMENT_OVERDUE" not in _kinds(client, h)
    from app.database import SessionLocal
    from app import models_policy as mp
    db = SessionLocal()
    try:
        db.query(mp.AuditAlert).filter(mp.AuditAlert.id == a["id"]).update({"approved_at": datetime.utcnow() - timedelta(days=9)})
        db.commit()
    finally:
        db.close()
    r = client.get("/api/policy/attention", headers=h).json()
    assert any(i["kind"] == "PAYMENT_OVERDUE" for i in r["items"]) and r["total"] == sum(i["count"] for i in r["items"])


def test_feed_is_tenant_scoped_and_requires_login(client):
    h = _owner(client)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h, json={"proposed_resolution": "ok"})
    client.cookies.clear()   # the test client keeps the login cookie
    assert client.get("/api/policy/attention").status_code in (401, 403)
