"""PUT/PATCH /api/data/ — shape validation (the core fix for the
'arbitrary JSON, no validation' finding)."""
from .conftest import register_and_login


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_put_rejects_non_list_drivers_field(client):
    token, _ = register_and_login(client, as_owner=True)
    r = client.put("/api/data/", json={"drivers": "oops"}, headers=_auth(token))
    assert r.status_code == 422
    assert "drivers" in r.json()["detail"]


def test_put_rejects_dict_instead_of_list(client):
    token, _ = register_and_login(client, as_owner=True)
    r = client.put("/api/data/", json={"statements": {"id": "s1"}}, headers=_auth(token))
    assert r.status_code == 422


def test_put_rejects_non_object_body(client):
    token, _ = register_and_login(client, as_owner=True)
    r = client.put("/api/data/", json=["not", "an", "object"], headers=_auth(token))
    assert r.status_code == 422


def test_put_accepts_well_shaped_payload_and_roundtrips(client):
    token, _ = register_and_login(client, as_owner=True)
    payload = {"drivers": [{"id": "d1", "name": "Alice"}], "mcs": [], "policy": None}
    r = client.put("/api/data/", json=payload, headers=_auth(token))
    assert r.status_code == 200

    r = client.get("/api/data/", headers=_auth(token))
    assert r.status_code == 200
    assert r.json()["drivers"] == [{"id": "d1", "name": "Alice"}]


def test_put_allows_unknown_new_top_level_keys_forward_compat(client):
    """A future frontend change adding a new top-level field must not be
    rejected by backend validation that doesn't know about it yet."""
    token, _ = register_and_login(client, as_owner=True)
    r = client.put("/api/data/", json={"drivers": [], "someBrandNewField": {"x": 1}}, headers=_auth(token))
    assert r.status_code == 200


def test_patch_merges_and_validates_only_the_patched_keys(client):
    token, _ = register_and_login(client, as_owner=True)
    client.put("/api/data/", json={"drivers": [{"id": "d1"}], "mcs": [{"id": "m1"}]}, headers=_auth(token))

    r = client.patch("/api/data/", json={"mcs": [{"id": "m1"}, {"id": "m2"}]}, headers=_auth(token))
    assert r.status_code == 200

    r = client.get("/api/data/", headers=_auth(token))
    body = r.json()
    assert len(body["mcs"]) == 2
    assert body["drivers"] == [{"id": "d1"}]  # untouched by the patch


def test_patch_rejects_bad_shape_in_patched_key(client):
    token, _ = register_and_login(client, as_owner=True)
    client.put("/api/data/", json={"drivers": []}, headers=_auth(token))
    r = client.patch("/api/data/", json={"drivers": "oops"}, headers=_auth(token))
    assert r.status_code == 422


def test_oversized_payload_rejected(client):
    token, _ = register_and_login(client, as_owner=True)
    huge = {"drivers": [{"id": f"d{i}", "blob": "x" * 1000} for i in range(20000)]}
    r = client.put("/api/data/", json=huge, headers=_auth(token))
    assert r.status_code == 413


def test_unauthenticated_request_rejected(client):
    r = client.get("/api/data/")
    assert r.status_code == 401


def test_viewer_role_cannot_write(client):
    """VIEWER is read-only everywhere — this was previously a UI-only
    restriction that a VIEWER could bypass by calling the API directly."""
    owner_token, owner_email = register_and_login(client, as_owner=True)
    # Create a second user in the owner's own tenant with VIEWER role via /invite,
    # then confirm that user cannot write through /api/data/.
    r = client.post("/api/auth/invite", json={
        "email": "viewer@test.jeff", "fullName": "Viewer", "temp_password": "ViewerPass123", "role": "USER",
    }, headers=_auth(owner_token))
    assert r.status_code == 200
    viewer_user_id = r.json()["id"]

    # Promote them to VIEWER (ASSIGNABLE_ROLES includes VIEWER even though /invite doesn't)
    r = client.patch(f"/api/auth/user/{viewer_user_id}/role", json={"role": "VIEWER"}, headers=_auth(owner_token))
    assert r.status_code == 200

    r = client.post("/api/auth/login", json={"email": "viewer@test.jeff", "password": "ViewerPass123"})
    assert r.status_code == 200
    viewer_token = r.json()["access_token"]

    r = client.put("/api/data/", json={"drivers": []}, headers=_auth(viewer_token))
    assert r.status_code == 403

    # But reading should still work fine for a VIEWER
    r = client.get("/api/data/", headers=_auth(viewer_token))
    assert r.status_code == 200
