"""CORS allowlist + baseline browser security headers."""


def test_security_headers_present_on_every_response(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "geolocation=()" in r.headers["permissions-policy"]
    assert "max-age=" in r.headers["strict-transport-security"]


def test_cors_rejects_unlisted_origin(client):
    r = client.options("/api/auth/login", headers={
        "Origin": "https://evil.example.com",
        "Access-Control-Request-Method": "POST",
    })
    assert r.headers.get("access-control-allow-origin") != "https://evil.example.com"


def test_cors_allows_configured_frontend_origin(client):
    r = client.options("/api/auth/login", headers={
        "Origin": "https://jeffworld.dev",
        "Access-Control-Request-Method": "POST",
    })
    assert r.headers.get("access-control-allow-origin") == "https://jeffworld.dev"
