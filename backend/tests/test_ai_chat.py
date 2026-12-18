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


def test_forced_provider_falls_back_to_others_instead_of_hard_failing(client, monkeypatch):
    """A forced AI_PROVIDER whose account is out of credit (or briefly down)
    must not take the whole chat feature down with it when another
    configured provider is right there and working."""
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")
    monkeypatch.setenv("AI_PROVIDER", "groq")

    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("insufficient_quota")  # simulates the forced provider's credit being out
        choice = MagicMock()
        choice.message.content = "Fallback answer"
        resp = MagicMock()
        resp.choices = [choice]
        return resp

    class FakeClient:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = MagicMock()
            self.chat.completions.create = fake_create

    register_and_login(client, as_owner=True)
    with patch("openai.OpenAI", FakeClient):
        r = client.post("/api/ai/chat", json={"message": "salom", "context": "test"})

    assert r.status_code == 200
    assert r.json()["answer"] == "Fallback answer"
    assert r.json()["provider"] == "openai"
    assert len(calls) == 2   # the forced (failed) provider was tried first, then the fallback


def test_forced_provider_is_tried_first_when_it_works(client, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")
    monkeypatch.setenv("AI_PROVIDER", "openai")

    seen_base_urls = []

    def fake_create(**kwargs):
        choice = MagicMock()
        choice.message.content = "ok"
        resp = MagicMock()
        resp.choices = [choice]
        return resp

    class FakeClient:
        def __init__(self, **kwargs):
            seen_base_urls.append(kwargs.get("base_url"))
            self.chat = MagicMock()
            self.chat.completions.create = fake_create

    register_and_login(client, as_owner=True)
    with patch("openai.OpenAI", FakeClient):
        r = client.post("/api/ai/chat", json={"message": "salom", "context": "test"})

    assert r.status_code == 200 and r.json()["provider"] == "openai"
    assert seen_base_urls[0] is None   # OpenAI's own client config has no base_url override — tried first, succeeded


def test_unknown_forced_provider_name_falls_back_to_default_order(client, monkeypatch):
    """A typo or stale value in AI_PROVIDER (e.g. a provider that was never
    configured) must not disable the feature — it's simply ignored."""
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("AI_PROVIDER", "some-typo")

    def fake_create(**kwargs):
        choice = MagicMock()
        choice.message.content = "ok"
        resp = MagicMock()
        resp.choices = [choice]
        return resp

    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = MagicMock()
            self.chat.completions.create = fake_create

    register_and_login(client, as_owner=True)
    with patch("openai.OpenAI", FakeClient):
        r = client.post("/api/ai/chat", json={"message": "salom", "context": "test"})
    assert r.status_code == 200 and r.json()["provider"] == "groq"
