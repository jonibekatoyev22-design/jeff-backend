"""Knowledge Base §5.6/§5.7/§5.10 governance layer: Finding Resolution
Workflow (maker-checker), Audit Finding Priority (free upgrade / governed
downgrade), and the Evidence Registry. Each enforces "the proposer cannot
also be the approver" — these tests prove that, not just that the happy
path works."""
import hashlib

from tests.conftest import unique_email, register_and_login


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _second_admin(client, h_owner):
    email_b = unique_email("secondadmin")
    inv = client.post("/api/auth/invite", headers=h_owner, json={
        "email": email_b, "fullName": "Second Admin", "temp_password": "StrongPass123", "role": "COMPANY_ADMIN",
    })
    assert inv.status_code == 200, inv.text
    tok_b = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"]
    return _auth(tok_b)


def _statement_raw(stmt_id: str, escrow: str) -> str:
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt_id}   Driver: TADEE BAHATI   Unit Number: 271300F
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $3,000.00
Balances
Description                 Total amount                Note
(L) Escrow                  (${escrow})                 Escrow
Powered by datatruck.io
"""


def _make_open_alert(client, h):
    """Produces one real, reproducible R6_ESCROW_TREND OPEN alert to exercise
    the resolution/severity workflows against."""
    client.put("/api/policy/escrow", headers=h, json={
        "target_amount": 1000.0, "weekly_deduction_amount": 200.0, "enabled": True,
    })
    client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": "ST-WK1", "raw_text": _statement_raw("ST-WK1", "800.00"),
        "driver_id": "drv-1", "gross": 4730.00, "run_audit": True,
    })
    client.post("/api/files/parse-sections", headers=h, json={
        "statement_id": "ST-WK2", "raw_text": _statement_raw("ST-WK2", "850.00"),
        "driver_id": "drv-1", "gross": 4730.00, "run_audit": True,
    })
    alerts = client.get("/api/policy/alerts?status=OPEN", headers=h).json()
    return next(a for a in alerts if a["ruleCode"] == "R6_ESCROW_TREND")


# ───── §5.6 Finding Resolution Workflow ─────

def test_direct_patch_can_no_longer_resolve_an_alert(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    resp = client.patch(f"/api/policy/alerts/{alert['id']}", headers=h, json={
        "status": "RESOLVED", "accountant_response": "trying to bypass maker-checker",
    })
    assert resp.status_code == 400
    assert "propose-resolution" in resp.text


def test_patch_still_allows_explained_as_a_non_closing_note(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    resp = client.patch(f"/api/policy/alerts/{alert['id']}", headers=h, json={
        "status": "EXPLAINED", "accountant_response": "just a note",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "EXPLAINED"


def test_propose_then_approve_by_a_different_admin_resolves_it(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)

    r = client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                     json={"proposed_resolution": "Confirmed with driver."})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "PENDING_RESOLUTION"
    assert r.json()["proposedBy"] is not None

    r = client.post(f"/api/policy/alerts/{alert['id']}/approve-resolution", headers=h_b)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "RESOLVED"
    assert r.json()["accountantResponse"] == "Confirmed with driver."


def test_proposer_cannot_approve_their_own_proposal(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "x"})
    r = client.post(f"/api/policy/alerts/{alert['id']}/approve-resolution", headers=h)
    assert r.status_code == 403


def test_proposer_cannot_reject_their_own_proposal_either(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "x"})
    r = client.post(f"/api/policy/alerts/{alert['id']}/reject-resolution", headers=h, json={"reason": "no"})
    assert r.status_code == 403


def test_rejecting_a_proposal_requires_a_reason_and_returns_it_to_open(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "x"})

    no_reason = client.post(f"/api/policy/alerts/{alert['id']}/reject-resolution", headers=h_b, json={"reason": ""})
    assert no_reason.status_code == 400

    r = client.post(f"/api/policy/alerts/{alert['id']}/reject-resolution", headers=h_b,
                     json={"reason": "Not enough evidence"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "OPEN"
    assert r.json()["proposedBy"] is None

    log = client.get(f"/api/policy/alerts/{alert['id']}/log", headers=h).json()
    actions = [row["action"] for row in log]
    assert actions == ["PROPOSE", "REJECT"]


def test_cannot_propose_resolution_on_a_non_open_alert(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "x"})
    r = client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                     json={"proposed_resolution": "y"})
    assert r.status_code == 400


# ───── §5.7 Audit Finding Priority ─────

def test_severity_upgrade_is_free_and_immediate(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    assert alert["severity"] == "MEDIUM"
    r = client.post(f"/api/policy/alerts/{alert['id']}/severity", headers=h, json={"new_severity": "CRITICAL"})
    assert r.status_code == 200, r.text
    assert r.json()["severity"] == "CRITICAL"


def test_severity_downgrade_requires_reason_and_a_second_approver(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/severity", headers=h, json={"new_severity": "CRITICAL"})

    no_reason = client.post(f"/api/policy/alerts/{alert['id']}/severity", headers=h, json={"new_severity": "LOW"})
    assert no_reason.status_code == 400

    proposed = client.post(f"/api/policy/alerts/{alert['id']}/severity", headers=h,
                            json={"new_severity": "LOW", "reason": "double-checked, not material"})
    assert proposed.status_code == 200, proposed.text
    # severity must NOT change yet — only a pending downgrade is recorded
    assert proposed.json()["severity"] == "CRITICAL"
    assert proposed.json()["pendingSeverityDowngradeTo"] == "LOW"

    self_approve = client.post(f"/api/policy/alerts/{alert['id']}/approve-severity-downgrade", headers=h)
    assert self_approve.status_code == 403

    approved = client.post(f"/api/policy/alerts/{alert['id']}/approve-severity-downgrade", headers=h_b)
    assert approved.status_code == 200, approved.text
    assert approved.json()["severity"] == "LOW"
    assert approved.json()["pendingSeverityDowngradeTo"] is None


def test_severity_downgrade_can_be_rejected(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)
    client.post(f"/api/policy/alerts/{alert['id']}/severity", headers=h,
                json={"new_severity": "LOW", "reason": "trying it"})
    r = client.post(f"/api/policy/alerts/{alert['id']}/reject-severity-downgrade", headers=h_b)
    assert r.status_code == 200, r.text
    assert r.json()["severity"] == "MEDIUM"  # unchanged
    assert r.json()["pendingSeverityDowngradeTo"] is None


# ───── §5.10 Evidence Registry ─────

def test_upload_download_roundtrip_and_hash(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    content = b"a lease contract PDF, pretend bytes"
    r = client.post("/api/evidence/upload", headers=h, files={"file": ("lease.pdf", content, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sha256"] == hashlib.sha256(content).hexdigest()
    assert body["filename"] == "lease.pdf"

    dl = client.get(f"/api/evidence/{body['id']}/download", headers=h)
    assert dl.status_code == 200
    assert dl.content == content


def test_duplicate_byte_identical_upload_is_blocked(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    content = b"identical bytes"
    r1 = client.post("/api/evidence/upload", headers=h, files={"file": ("a.pdf", content, "application/pdf")})
    assert r1.status_code == 200
    r2 = client.post("/api/evidence/upload", headers=h, files={"file": ("b.pdf", content, "application/pdf")})
    assert r2.status_code == 409


def test_supersede_marks_review_required_and_keeps_original_untouched(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    r1 = client.post("/api/evidence/upload", headers=h, files={"file": ("v1.pdf", b"version one", "application/pdf")})
    old_id = r1.json()["id"]
    r2 = client.post("/api/evidence/upload", headers=h,
                      files={"file": ("v2.pdf", b"version two", "application/pdf")},
                      data={"supersedes_evidence_id": str(old_id)})
    assert r2.status_code == 200, r2.text
    assert r2.json()["supersedesEvidenceId"] == old_id
    assert r2.json()["reviewRequired"] is True
    # The old document is still there, unchanged, and still downloadable as-is.
    dl_old = client.get(f"/api/evidence/{old_id}/download", headers=h)
    assert dl_old.content == b"version one"


def test_linking_evidence_to_a_finding_is_explicit_and_queryable(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    alert = _make_open_alert(client, h)
    ev = client.post("/api/evidence/upload", headers=h, files={"file": ("proof.pdf", b"proof", "application/pdf")}).json()

    link = client.post(f"/api/evidence/{ev['id']}/link", headers=h, json={"alert_id": alert["id"]})
    assert link.status_code == 200, link.text

    scoped = client.get(f"/api/evidence?alert_id={alert['id']}", headers=h).json()
    assert len(scoped) == 1 and scoped[0]["id"] == ev["id"]

    unlinked = client.delete(f"/api/evidence/link/{link.json()['id']}", headers=h)
    assert unlinked.status_code == 200
    scoped_after = client.get(f"/api/evidence?alert_id={alert['id']}", headers=h).json()
    assert scoped_after == []
    # The document itself still exists — only the link was removed.
    assert client.get(f"/api/evidence/{ev['id']}/download", headers=h).status_code == 200


def test_evidence_is_isolated_per_tenant(client):
    owner_token, _ = register_and_login(client, as_owner=True)
    h_a = _auth(owner_token)
    ev = client.post("/api/evidence/upload", headers=h_a, files={"file": ("secret.pdf", b"company A only", "application/pdf")}).json()

    email_b = unique_email("companyb")
    client.post("/api/auth/register", json={
        "email": email_b, "password": "StrongPass123", "fullName": "B Admin", "companyName": "Company B",
    })
    pending = client.get("/api/auth/pending", headers=h_a).json()
    user_b_id = next(u["id"] for u in pending if u["email"] == email_b)
    client.post(f"/api/auth/approve/{user_b_id}", headers=h_a)
    tok_b = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"}).json()["access_token"]
    h_b = _auth(tok_b)

    assert client.get("/api/evidence", headers=h_b).json() == []
    assert client.get(f"/api/evidence/{ev['id']}/download", headers=h_b).status_code == 404


def test_empty_upload_is_rejected(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    r = client.post("/api/evidence/upload", headers=h, files={"file": ("empty.pdf", b"", "application/pdf")})
    assert r.status_code == 400


def test_an_explained_finding_can_still_go_through_resolution(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)
    client.patch(f"/api/policy/alerts/{alert['id']}", headers=h, json={"status": "EXPLAINED", "accountant_response": "note"})
    r = client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h, json={"proposed_resolution": "done"})
    assert r.status_code == 200, r.text
    assert client.post(f"/api/policy/alerts/{alert['id']}/approve-resolution", headers=h_b).json()["status"] == "RESOLVED"


def test_evidence_link_can_be_detached_only_while_finding_is_open(client):
    token, _ = register_and_login(client, as_owner=True)
    h = _auth(token)
    h_b = _second_admin(client, h)
    alert = _make_open_alert(client, h)
    up = client.post("/api/evidence/upload", headers=h, files={"file": ("a.pdf", b"proof-1", "application/pdf")}).json()
    assert client.post(f"/api/evidence/{up['id']}/link", headers=h, json={"alert_id": alert["id"]}).status_code == 200
    lst = client.get(f"/api/evidence?alert_id={alert['id']}", headers=h).json()
    assert len(lst) == 1 and isinstance(lst[0]["linkId"], int)
    # unfiltered list carries no link id
    assert "linkId" not in client.get("/api/evidence", headers=h).json()[0]
    # once under review the link is frozen
    client.post(f"/api/policy/alerts/{alert['id']}/propose-resolution", headers=h,
                json={"proposed_resolution": "ok", "evidence_ids": [up["id"]]})
    assert client.delete(f"/api/evidence/link/{lst[0]['linkId']}", headers=h_b).status_code == 409
    client.post(f"/api/policy/alerts/{alert['id']}/reject-resolution", headers=h_b, json={"reason": "redo"})
    assert client.delete(f"/api/evidence/link/{lst[0]['linkId']}", headers=h_b).status_code == 200
    # the document itself is still on file
    assert len(client.get("/api/evidence", headers=h).json()) == 1
    assert client.get(f"/api/evidence?alert_id={alert['id']}", headers=h).json() == []
