"""§5.8 — evidence matching only suggests; split allocation never exceeds the real payment."""
from tests.test_governance_phase5 import _owner, _invite, _alert_with_delta, _parse, _raw


def _two_alerts(client, h):
    a1 = _alert_with_delta(client, h)                                   # delta 200 (loan 100 -> 300)
    out = _parse(client, h, "S3", _raw("S3", loan="550.00"))            # 300 -> 550 : delta 250
    a2 = next(x for x in out["alerts"] if x["ruleCode"] == "R12_UNEXPLAINED_BALANCE_CHANGE")
    return a1, a2


def _upload(client, h, name, data):
    r = client.post("/api/evidence/upload", headers=h, files={"file": (name, data, "text/plain")})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_suggestions_match_by_amount_in_the_document_and_change_nothing(client):
    h = _owner(client)
    a1, a2 = _two_alerts(client, h)
    ev = _upload(client, h, "wire.txt", b"Wire transfer confirmation\nAmount sent: $200.00\nFee $5.00")
    r = client.get(f"/api/evidence/{ev}/suggestions", headers=h).json()
    assert 200.0 in r["extractedAmounts"]
    ids = [c["alertId"] for c in r["candidates"]]
    assert a1["id"] in ids and a2["id"] not in ids
    assert "amount matches" in r["candidates"][0]["reasons"]
    # driver hint adds a reason; typed amount finds the other one
    r2 = client.get(f"/api/evidence/{ev}/suggestions?amount=250&driver_id=drv-1", headers=h).json()
    got = {c["alertId"]: c for c in r2["candidates"]}
    assert a2["id"] in got and "driver matches" in got[a2["id"]]["reasons"]
    # nothing got linked and no status moved
    assert client.get(f"/api/evidence?alert_id={a1['id']}", headers=h).json() == []
    assert all(x["status"] == "OPEN" for x in client.get("/api/policy/alerts", headers=h).json() if x["id"] in (a1["id"], a2["id"]))


def test_split_allocation_never_exceeds_the_payment_total(client):
    h = _owner(client)
    a1, a2 = _two_alerts(client, h)
    ev = _upload(client, h, "p.txt", b"payment 300.00")
    body = {"payment_total": 300.0, "allocations": [{"alert_id": a1["id"], "amount": 200.0}, {"alert_id": a2["id"], "amount": 100.0}]}
    r = client.post(f"/api/evidence/{ev}/allocations", headers=h, json=body)
    assert r.status_code == 200 and r.json()["allocated"] == 300.0 and r.json()["unallocated"] == 0.0
    # nothing left to allocate; changing the declared total is refused
    more = {"payment_total": 300.0, "allocations": [{"alert_id": a2["id"], "amount": 1.0}]}
    assert client.post(f"/api/evidence/{ev}/allocations", headers=h, json=more).status_code in (400, 409)
    assert client.post(f"/api/evidence/{ev}/allocations", headers=h, json={**more, "payment_total": 999.0}).status_code == 409


def test_allocation_validation(client):
    h = _owner(client)
    a1, a2 = _two_alerts(client, h)
    ev = _upload(client, h, "p.txt", b"x 10.00")
    def post(total, items): return client.post(f"/api/evidence/{ev}/allocations", headers=h, json={"payment_total": total, "allocations": items})
    assert post(100.0, [{"alert_id": a1["id"], "amount": 60.0}, {"alert_id": a2["id"], "amount": 60.0}]).status_code == 400   # parts > total
    assert post(500.0, [{"alert_id": a1["id"], "amount": 201.0}]).status_code == 400                                          # more than owed
    assert post(100.0, [{"alert_id": a1["id"], "amount": 0}]).status_code == 400
    assert post(100.0, [{"alert_id": a1["id"], "amount": -5}]).status_code == 400
    assert post(100.0, [{"alert_id": a1["id"], "amount": 10}, {"alert_id": a1["id"], "amount": 10}]).status_code == 400       # duplicate finding
    assert post(100.0, [{"alert_id": 99999, "amount": 10}]).status_code == 404
    assert post(100.0, []).status_code == 422
    assert client.post(f"/api/evidence/{ev}/allocations", headers=h, content='{"payment_total": NaN, "allocations":[{"alert_id":1,"amount":1}]}').status_code in (400, 422)
    # all-or-nothing: a failed request left nothing behind
    assert client.get(f"/api/evidence/{ev}/allocations", headers=h).json()["allocations"] == []


def test_void_needs_a_second_admin_and_frees_the_amount(client):
    h = _owner(client); h_b = _invite(client, h, "COMPANY_ADMIN")
    a1, a2 = _two_alerts(client, h)
    ev = _upload(client, h, "p.txt", b"x 10.00")
    res = client.post(f"/api/evidence/{ev}/allocations", headers=h, json={"payment_total": 200.0, "allocations": [{"alert_id": a2["id"], "amount": 200.0}]}).json()
    aid = res["allocations"][0]["id"]
    v = client.post(f"/api/evidence/allocations/{aid}/propose-void", headers=h, json={"reason": "wrong finding"}).json()
    assert v["status"] == "VOID_PENDING"
    assert client.get(f"/api/evidence/{ev}/allocations", headers=h).json()["unallocated"] == 0.0      # still counted until approved
    assert client.post(f"/api/evidence/allocations/{aid}/approve-void", headers=h, json={}).status_code == 403
    assert client.post(f"/api/evidence/allocations/{aid}/reject-void", headers=h_b, json={}).status_code == 400
    assert client.post(f"/api/evidence/allocations/{aid}/approve-void", headers=h_b, json={}).json()["status"] == "VOID"
    listing = client.get(f"/api/evidence/{ev}/allocations", headers=h).json()
    assert listing["unallocated"] == 200.0 and len(listing["allocations"]) == 1                          # row kept, amount freed
    ok = client.post(f"/api/evidence/{ev}/allocations", headers=h, json={"payment_total": 200.0, "allocations": [{"alert_id": a1["id"], "amount": 200.0}]})
    assert ok.status_code == 200
    assert client.post(f"/api/evidence/allocations/{aid}/propose-void", headers=h, json={"reason": "again"}).status_code == 409


def test_matching_and_allocation_are_tenant_and_role_safe(client):
    h = _owner(client); h_u = _invite(client, h, "USER")
    a1, _ = _two_alerts(client, h)
    ev = _upload(client, h, "p.txt", b"x 200.00")
    assert client.post(f"/api/evidence/{ev}/allocations", headers=h_u, json={"payment_total": 10.0, "allocations": [{"alert_id": a1["id"], "amount": 5.0}]}).status_code == 403
    assert client.get(f"/api/evidence/{ev}/suggestions", headers=h_u).status_code == 200      # reading is open to the tenant
    assert client.get("/api/evidence/99999/suggestions", headers=h).status_code == 404
    assert client.get(f"/api/evidence/{ev}/suggestions?amount=-1", headers=h).status_code == 400
