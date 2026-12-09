"""
Regression coverage for the AI Audit Chat's /api/ai/chat endpoint.

Specifically guards against a real production bug found via user report: a
request to list all of a tenant's drivers/trucks (dozens of names) came back
cut off mid-name after ~19 entries. The cause was `complete()`'s hardcoded
`max_tokens=600` default — nowhere near enough for a full, fact-grounded
roster, so the provider silently truncated the answer. Fixed by raising the
default to 2000; this test locks that in so it can't silently regress back
down, and separately confirms the "no provider configured" path still works
(conftest deliberately strips all provider API keys for every other test).
"""
from unittest.mock import MagicMock, patch

from tests.conftest import register_and_login


def test_chat_without_any_provider_configured_returns_503(client):
    """conftest strips every provider key for the whole test session — this
    is the actual state of a fresh install with no AI key set yet."""
    register_and_login(client, as_owner=True)
    r = client.post("/api/ai/chat", json={"message": "salom", "context": "test context"})
    assert r.status_code == 503
    assert "not configured" in r.json()["detail"].lower()


def test_chat_requests_enough_headroom_for_a_full_roster_answer(client, monkeypatch):
    """With a provider configured, the actual request sent to the LLM must
    ask for enough tokens to let a genuinely long, fact-grounded answer (a
    60-driver/truck roster, say) finish instead of being cut off mid-name."""
    monkeypatch.setenv("GROQ_API_KEY", "fake-test-key-not-real")

    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        choice = MagicMock()
        choice.message.content = "1. DRIVER ONE\n2. DRIVER TWO"
        resp = MagicMock()
        resp.choices = [choice]
        return resp

    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = MagicMock()
            self.chat.completions.create = fake_create

    register_and_login(client, as_owner=True)
    with patch("openai.OpenAI", FakeClient):
        r = client.post("/api/ai/chat", json={
            "message": "Uni Trans LLC kompaniyasidagi barcha 60 ta haydovchining ism-familiyasi",
            "context": "Drivers: 60 total ...",
        })

    assert r.status_code == 200
    assert r.json()["answer"] == "1. DRIVER ONE\n2. DRIVER TWO"
    # The actual regression check: the provider call must request at least
    # 2000 tokens of headroom, not the old 600 that caused the mid-name cutoff.
    assert captured.get("max_tokens") == 2000


def test_audit_engine_can_still_request_a_smaller_cap_explicitly(monkeypatch):
    """audit_engine.py calls complete(..., max_tokens=180, ...) for its short,
    one-line finding explanations — an explicit kwarg always overrides a
    function default in Python, but this locks the actual call signature in
    app/routers/ai.py so a future refactor can't accidentally drop the
    ability to override the (now higher) default down to a smaller cap."""
    import inspect
    from app.routers.ai import complete

    sig = inspect.signature(complete)
    assert sig.parameters["max_tokens"].default == 2000
    assert "max_tokens" in sig.parameters  # still overridable by keyword
