"""Auth: registration, login, password policy, rate limiting."""
from .conftest import unique_email, register_and_login


def test_register_rejects_short_password(client):
    r = client.post("/api/auth/register", json={
        "email": unique_email(), "password": "short", "fullName": "A", "companyName": "Co",
    })
    assert r.status_code == 400
    assert "8 characters" in r.json()["detail"]


def test_register_accepts_valid_password_and_logs_in_owner(client):
    token, _ = register_and_login(client, as_owner=True)
    assert token


def test_non_owner_registration_is_pending_not_auto_logged_in(client):
    token, email = register_and_login(client, as_owner=False)
    assert token is None  # pending approval, no token issued yet


def test_duplicate_email_registration_rejected(client):
    email = unique_email()
    r1 = client.post("/api/auth/register", json={
        "email": email, "password": "StrongPass123", "fullName": "A", "companyName": "Co1",
    })
    assert r1.status_code == 200
    r2 = client.post("/api/auth/register", json={
        "email": email, "password": "AnotherPass123", "fullName": "B", "companyName": "Co2",
    })
    assert r2.status_code == 400


def test_login_wrong_password_rejected(client):
    _, email = register_and_login(client, as_owner=True)
    r = client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
    assert r.status_code == 401


def test_login_correct_password_succeeds(client):
    _, email = register_and_login(client, as_owner=True)
    r = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123"})
    assert r.status_code == 200
    assert r.json()["access_token"]


def test_login_rate_limited_after_repeated_failures(client):
    _, email = register_and_login(client, as_owner=True)
    statuses = []
    for _ in range(9):
        r = client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
        statuses.append(r.status_code)
    assert 429 in statuses, f"expected a 429 among {statuses}"
    # And the correct password is ALSO blocked while locked out (lockout is
    # per account+IP, not just "wrong password streak") — proves it's a real
    # lockout window, not just a failed-attempt counter that a good login resets.
    r = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123"})
    assert r.status_code == 429


def test_successful_login_clears_the_failure_counter(client):
    _, email = register_and_login(client, as_owner=True)
    for _ in range(3):
        client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
    r = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123"})
    assert r.status_code == 200
    # Fresh failures after a successful login should count from zero again,
    # not resume from 3 — confirms clear_attempts() actually ran.
    statuses = []
    for _ in range(7):
        r = client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
        statuses.append(r.status_code)
    assert all(s == 401 for s in statuses), f"expected all 401 (not yet locked out), got {statuses}"


def test_lockout_is_scoped_per_account_not_global(client):
    """A different account should be unaffected by another account's lockout."""
    _, email_a = register_and_login(client, as_owner=True)
    for _ in range(9):
        client.post("/api/auth/login", json={"email": email_a, "password": "WrongPassword!"})
    # account A is now locked out
    assert client.post("/api/auth/login", json={"email": email_a, "password": "StrongPass123"}).status_code == 429

    # a brand new account should register and log in fine
    token_b, email_b = register_and_login(client, as_owner=False)
    r = client.post("/api/auth/login", json={"email": email_b, "password": "StrongPass123"})
    # account B is PENDING (not owner), so login is blocked for a DIFFERENT reason (403), never 429
    assert r.status_code == 403
