"""httpOnly cookie-based auth — the replacement for storing the JWT in
localStorage. Two things matter most: (1) login/register set a real,
properly-attributed cookie that get_current_user() will actually accept with
NO Authorization header at all, and (2) the OLD header-based path still works
unchanged (tested in test_auth.py / test_data_validation.py already, using
only the header) — this file focuses on the cookie path specifically."""
from .conftest import register_and_login


def test_login_sets_httponly_auth_cookie(client):
    register_and_login(client, as_owner=True)
    r = client.post("/api/auth/login", json={"email": "owner@test.jeff", "password": "StrongPass123"})
    assert r.status_code == 200
    set_cookie_headers = r.headers.get_list("set-cookie") if hasattr(r.headers, "get_list") else [r.headers.get("set-cookie")]
    joined = "; ".join(h for h in set_cookie_headers if h)
    assert "jeff_access_token=" in joined
    assert "HttpOnly" in joined
    assert "Secure" in joined
    assert "SameSite=none" in joined.lower() or "samesite=none" in joined.lower()


def test_cookie_alone_authenticates_request_with_no_auth_header(client):
    """The actual point of this whole change: NO Authorization header at all,
    relying purely on the cookie the TestClient's session jar now holds after
    login — this must still reach a protected endpoint successfully."""
    register_and_login(client, as_owner=True)
    login_resp = client.post("/api/auth/login", json={"email": "owner@test.jeff", "password": "StrongPass123"})
    assert login_resp.status_code == 200

    # No Authorization header passed here on purpose — only the cookie jar,
    # which TestClient persists automatically across requests on `client`.
    r = client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json()["user"]["email"] == "owner@test.jeff"


def test_register_as_owner_also_sets_cookie_and_authenticates(client):
    token, email = register_and_login(client, as_owner=True)
    assert token  # body still carries it too, for API/Swagger compatibility
    # and the cookie alone (no header) should also work immediately after register
    r = client.get("/api/auth/me")
    assert r.status_code == 200


def test_logout_clears_the_cookie_and_subsequent_requests_are_unauthenticated(client):
    register_and_login(client, as_owner=True)
    client.post("/api/auth/login", json={"email": "owner@test.jeff", "password": "StrongPass123"})
    assert client.get("/api/auth/me").status_code == 200

    r = client.post("/api/auth/logout")
    assert r.status_code == 200

    r = client.get("/api/auth/me")
    assert r.status_code == 401


def test_explicit_header_still_works_with_no_cookie_at_all(client):
    """Full backward-compat guarantee: a client that only ever sends the
    Authorization header (never touches cookies) must keep working forever."""
    token, _ = register_and_login(client, as_owner=True)
    # Deliberately use a client with an empty cookie jar but a real header.
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}, cookies={})
    assert r.status_code == 200


def test_header_takes_precedence_over_a_stale_or_different_cookie(client):
    """If both are present, the explicit header wins — documented behavior,
    useful for e.g. testing as a different user without clearing cookies."""
    token_a, _ = register_and_login(client, as_owner=True)
    # log in as owner (sets cookie for owner), then call /me with a header
    # for a *different*, non-existent/garbage bearer token shouldn't somehow
    # fall back to the valid cookie and silently succeed as the wrong identity
    # — garbage header must fail outright, not silently defer to the cookie.
    client.post("/api/auth/login", json={"email": "owner@test.jeff", "password": "StrongPass123"})
    r = client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-real-token"})
    assert r.status_code == 401
