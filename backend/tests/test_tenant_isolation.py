"""The single most important invariant in a multi-tenant system: company A
can never read or write company B's data, through ANY endpoint — not just
the obvious /api/data/ one. These tests register two real companies and
prove cross-tenant access is blocked everywhere data is exposed."""
from .conftest import unique_email, register_and_login


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _two_approved_companies(client):
    owner_token, owner_email = register_and_login(client, as_owner=True)

    email_b = unique_email("companyb")
    r = client.post("/api/auth/register", json={
        "email": email_b, "password": "StrongPass123", "fullName": "B Admin", "companyName": "Company B",
    })
    assert r.status_code == 200
    assert r.json()["pending"] is True

    # Approve company B as the platform owner
    r = client.get("/api/auth/pending", headers=_auth(owner_token))
    pending = r.json()
    user_b_id = next(u["id"] for u in pending if u["email"] == email_b)
    r = client.post(f"/api/auth/approve/{user_b_id}", headers=_auth(owner_token))
    assert r.status_code == 200

    r = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"})
    assert r.status_code == 200
    token_b = r.json()["access_token"]

    return owner_token, token_b


def test_data_blob_is_isolated_between_tenants(client):
    token_a, token_b = _two_approved_companies(client)

    client.put("/api/data/", json={"drivers": [{"id": "secret-a", "name": "Company A Driver"}]}, headers=_auth(token_a))
    client.put("/api/data/", json={"drivers": [{"id": "secret-b", "name": "Company B Driver"}]}, headers=_auth(token_b))

    data_a = client.get("/api/data/", headers=_auth(token_a)).json()
    data_b = client.get("/api/data/", headers=_auth(token_b)).json()

    assert data_a["drivers"] == [{"id": "secret-a", "name": "Company A Driver"}]
    assert data_b["drivers"] == [{"id": "secret-b", "name": "Company B Driver"}]


def test_policy_endpoints_are_isolated_between_tenants(client):
    token_a, token_b = _two_approved_companies(client)

    r = client.post("/api/policy/fixed-charges", json={
        "charge_name": "Company A Insurance", "amount": 100.0,
        "effective_date_from": "2026-01-01",
    }, headers=_auth(token_a))
    assert r.status_code == 200

    # Company B should see an empty list, not company A's charge
    r = client.get("/api/policy/fixed-charges", headers=_auth(token_b))
    assert r.status_code == 200
    assert r.json() == []

    r = client.get("/api/policy/fixed-charges", headers=_auth(token_a))
    assert len(r.json()) == 1
    assert r.json()[0]["chargeName"] == "Company A Insurance"


def test_cannot_delete_another_tenants_policy_row_by_guessing_its_id(client):
    token_a, token_b = _two_approved_companies(client)

    r = client.post("/api/policy/fixed-charges", json={
        "charge_name": "A-only", "amount": 50.0, "effective_date_from": "2026-01-01",
    }, headers=_auth(token_a))
    row_id = r.json()["id"]

    # Company B tries to delete company A's row by ID
    r = client.delete(f"/api/policy/fixed-charges/{row_id}", headers=_auth(token_b))
    assert r.status_code == 404  # not 200 — must not find/affect another tenant's row

    # Still there from company A's point of view
    r = client.get("/api/policy/fixed-charges", headers=_auth(token_a))
    assert len(r.json()) == 1


def test_audit_log_is_isolated_between_tenants(client):
    # NOTE: token_a here belongs to the platform owner (SUPER_ADMIN), who is
    # BY DESIGN allowed to see every tenant's audit log (see get_audit_log's
    # own docstring) — so token_a's log legitimately spans both tenants.
    # The actual invariant to check is the other direction: company B (an
    # ordinary COMPANY_ADMIN, not the platform owner) must see ONLY its own
    # tenant's entries, never company A's.
    token_a, token_b = _two_approved_companies(client)

    me_b = client.get("/api/auth/me", headers=_auth(token_b)).json()
    tenant_b_id = me_b["tenant"]["id"]

    log_b = client.get("/api/data/audit-log", headers=_auth(token_b)).json()
    assert log_b, "expected at least company B's own registration entry"
    assert all(e["tenantId"] == tenant_b_id for e in log_b), log_b


def test_non_admin_user_cannot_write_policy(client):
    """Read is open to any authenticated tenant member; write requires an admin role."""
    owner_token, _ = register_and_login(client, as_owner=True)
    r = client.post("/api/auth/invite", json={
        "email": unique_email("staff"), "fullName": "Staff", "temp_password": "StaffPass123", "role": "USER",
    }, headers=_auth(owner_token))
    assert r.status_code == 200
    staff_email = r.json()["email"]

    r = client.post("/api/auth/login", json={"email": staff_email, "password": "StaffPass123"})
    staff_token = r.json()["access_token"]

    r = client.post("/api/policy/fixed-charges", json={
        "charge_name": "Should be blocked", "amount": 1.0, "effective_date_from": "2026-01-01",
    }, headers=_auth(staff_token))
    assert r.status_code == 403
