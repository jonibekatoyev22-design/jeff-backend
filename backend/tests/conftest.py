"""
Shared test setup. The single most important thing here: force a throwaway
SQLite database BEFORE `main`/`app` is ever imported anywhere in the test
session. Settings are read from the environment once, at import time — if we
imported the app first and only then pointed DATABASE_URL at a temp file, it
would be too late and tests could end up running against whatever real
database is configured on this machine (e.g. a developer's local Postgres,
or — worst case — production, if this were ever run on Render itself).

Run with:  pytest -q          (from the backend/ directory)
"""
import os
import tempfile
import uuid

import pytest

_TMP_DB_FD, _TMP_DB_PATH = tempfile.mkstemp(suffix=".db", prefix="jeff_test_")
os.close(_TMP_DB_FD)

os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB_PATH}"
os.environ["SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["CORS_ORIGINS"] = "https://jeffworld.dev,https://frabjous-kheer-3528af.netlify.app"
os.environ["PLATFORM_OWNER_EMAIL"] = "owner@test.jeff"
# No AI provider keys set on purpose — AI tests (if any) exercise the
# "not configured" path only; we never want real test runs hitting a real,
# billed LLM provider.
for k in ("GROQ_API_KEY", "KIWI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AI_PROVIDER"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402
from main import app  # noqa: E402
from app.rate_limit import _attempts  # noqa: E402
from app.database import engine, Base  # noqa: E402
from app import models, models_policy  # noqa: E402,F401 — registers every table with Base.metadata


@pytest.fixture(autouse=True)
def _reset_state_between_tests():
    """Two kinds of state leak across tests if we don't reset them, and both
    would cause one test to spuriously pass or fail depending on what ran
    before it: (1) the rate limiter's in-memory attempt counts, keyed by
    TestClient's fixed fake IP, and (2) the database itself — tests that
    register "the" platform owner, or assert exact row counts/isolation,
    need a genuinely empty database each time, not whatever earlier tests
    left behind. Dropping and recreating all tables before every test is
    cheap on SQLite and gives each test a genuinely clean slate."""
    _attempts.clear()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    _attempts.clear()


@pytest.fixture
def client():
    # base_url must be https:// — the auth cookie is set with Secure=True
    # (required, since it's also SameSite=None for the real cross-site
    # frontend/backend split), and a Secure cookie is only ever stored/resent
    # by an HTTP client over an https:// origin — exactly like a real browser
    # would. Using the default http://testserver would silently make every
    # cookie-based auth test fail for a reason that has nothing to do with
    # the app itself, only with the test transport not being https.
    return TestClient(app, base_url="https://testserver")


def unique_email(prefix="user"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}@test.jeff"


def register_and_login(client, *, email=None, password="StrongPass123", company="TestCo", as_owner=False):
    """Helper: register a fresh company admin (or the platform owner) and
    return (token, email). Non-owner accounts are created PENDING and need
    platform-owner approval, so for most tests we register as the owner,
    who is auto-approved and auto-logged-in."""
    email = email or (os.environ["PLATFORM_OWNER_EMAIL"] if as_owner else unique_email())
    r = client.post("/api/auth/register", json={
        "email": email, "password": password, "fullName": "Test User", "companyName": company,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    if body.get("pending"):
        return None, email  # caller must approve via a super-admin token if they need access
    return body["access_token"], email
