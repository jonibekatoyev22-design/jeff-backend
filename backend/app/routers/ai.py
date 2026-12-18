"""
AI Audit Chat — the real LLM layer behind the chat drawer's text Q&A.

Design principle (carried over from the deterministic ASK engine on the
frontend): the model is NEVER allowed to invent a number, name, date, or ID.
It only ever explains / phrases / summarizes facts the frontend already
computed from the tenant's own real data (drivers, statements, audit runs,
policy) and sent along as `context`. The system prompt enforces this, and if
the question can't be answered from context, the model is told to say so
instead of guessing.

This keeps the "zero fabrication" rule intact even once a real LLM is in the
loop — the LLM is a language layer on top of already-computed truth, not a
second source of truth.

Four providers, one code path: Groq, LLM.kiwi, Claude (Anthropic, via its
official OpenAI-SDK compatibility layer), and OpenAI are all called through
the same `openai` client — only `base_url`, the API key, and the model name
differ. Any subset may be configured; if the preferred provider's call fails
for any reason, the next configured one is tried automatically before giving
up, so a single provider outage/rate-limit doesn't take the whole chat down.
Note: Anthropic documents its OpenAI-compatibility layer as intended for
testing/evaluation rather than long-term production use — it works fine
here, but isn't Anthropic's recommended integration path for a real product.
"""
import logging
import os
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import models, auth
from app.config import settings

router = APIRouter(prefix="/api/ai", tags=["ai"])
logger = logging.getLogger("jeff.ai")

SYSTEM_PROMPT = (
    "You are Jeff, a friendly AI assistant inside a trucking-company accounting/audit "
    "platform called Jeff Accountant. You behave like a normal, warm chat assistant: "
    "greetings (hi, salom, hello), thanks, small talk, and questions about what you can "
    "do should get a natural, conversational reply — NEVER 'information not found' for "
    "these. Saying you have no data is ONLY for when the user asks about a specific fact, "
    "number, name, date, or record and that fact genuinely is not present below. "
    "\n\n"
    "The strict rule is about FACTS, not about conversation: whenever you state any "
    "number, amount, date, driver name, statement ID, or work order ID, it must come "
    "from the facts given to you below under CONTEXT — real, already-computed data "
    "pulled from this company's own records (statements, drivers, audit findings, "
    "accounting policy). Never invent such a fact. If a specific factual question can't "
    "be answered from CONTEXT, say plainly that you don't have that information in the "
    "records rather than guessing or estimating — but still do this politely, as part of "
    "a normal conversation, not as a blanket refusal. "
    "If CONTEXT includes a file the user attached in this chat, you may read, summarize, and "
    "answer questions about its contents — but that file is for discussion only. Never say or "
    "imply that any driver, statement, or other record has been created, saved, imported, or "
    "approved just because it was discussed here; creating real records only ever happens "
    "through the app's Upload Center with an admin's explicit approval, not through this chat. "
    "Reply in the same language the user writes in (Uzbek or English, matching their script). "
    "Be concise, professional, warm, and numbers-first when the question is about data."
)


class ChatRequest(BaseModel):
    message: str
    context: str = ""


def _providers():
    """Returns an ordered list of (label, client_kwargs, model) for every
    provider that has a key configured, in the order they should be tried.
    Default order prefers the two genuinely-free providers (Groq, then
    LLM.kiwi) over the pay-as-you-go ones (Anthropic, OpenAI).

    AI_PROVIDER only picks which one goes FIRST — it does not exclude the
    others. A forced provider whose account has run out of credit, is
    rate-limited, or is briefly down would otherwise fail every single chat
    request with no recourse, even though other configured, working keys
    were sitting right there unused. complete() below already tries each
    entry in order and only raises once every one of them has failed, so
    putting the rest after the forced choice costs nothing when the forced
    one works and saves the feature when it doesn't."""
    groq_key = settings.GROQ_API_KEY or os.environ.get("GROQ_API_KEY")
    kiwi_key = settings.KIWI_API_KEY or os.environ.get("KIWI_API_KEY")
    anthropic_key = settings.ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY")
    openai_key = settings.OPENAI_API_KEY or os.environ.get("OPENAI_API_KEY")
    groq = ("groq", dict(api_key=groq_key, base_url="https://api.groq.com/openai/v1"), settings.GROQ_MODEL) if groq_key else None
    kiwi = ("kiwi", dict(api_key=kiwi_key, base_url="https://api.llm.kiwi/v1"), settings.KIWI_MODEL) if kiwi_key else None
    anthropic_ = ("anthropic", dict(api_key=anthropic_key, base_url="https://api.anthropic.com/v1/"), settings.ANTHROPIC_MODEL) if anthropic_key else None
    openai_ = ("openai", dict(api_key=openai_key), settings.OPENAI_MODEL) if openai_key else None

    ordered = [p for p in [groq, kiwi, anthropic_, openai_] if p]
    forced = (settings.AI_PROVIDER or os.environ.get("AI_PROVIDER") or "").strip().lower()
    if forced:
        primary = next((p for p in ordered if p[0] == forced), None)
        if primary:
            ordered = [primary] + [p for p in ordered if p[0] != forced]
    return ordered


def complete(system_prompt: str, user_message: str, *, max_tokens: int = 2000, temperature: float = 0.2) -> dict:
    """Reusable 'ask the configured LLM' call, shared by the /chat endpoint
    and by anything else in the backend that needs an AI-phrased answer
    grounded in data it already computed (e.g. the audit engine's suggested
    explanations). Raises HTTPException on total failure — callers that must
    degrade gracefully (like the audit engine, which should never block on
    AI) should catch it themselves rather than let a request fail because the
    AI step did."""
    providers = _providers()
    if not providers:
        raise HTTPException(503, "AI is not configured yet. Set GROQ_API_KEY or OPENAI_API_KEY in Render → Environment.")
    if not user_message or not user_message.strip():
        raise HTTPException(400, "Empty message")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message.strip()},
    ]

    from openai import OpenAI
    last_error = None
    for label, client_kwargs, model in providers:
        try:
            client = OpenAI(**client_kwargs)
            create_kwargs = dict(model=model, messages=messages, max_tokens=max_tokens)
            if label == "anthropic":
                # Claude's OpenAI-compatibility layer errors (400) on temperature < 1 for
                # Claude 4.7+ and Claude 5.x models — which is exactly what ANTHROPIC_MODEL
                # points to. The low "precise, numbers-first" temperature used for
                # Groq/OpenAI below would make every single Claude call fail, so it's
                # omitted entirely here and the model's own default is used instead.
                pass
            else:
                create_kwargs["temperature"] = temperature
            resp = client.chat.completions.create(**create_kwargs)
            answer = (resp.choices[0].message.content or "").strip()
            if answer:
                return {"answer": answer, "provider": label}
            last_error = f"{label}: empty response"
        except Exception as e:
            # Log the real error server-side only (it can contain internal details —
            # request params, provider error bodies, etc.) — never hand it back to
            # the client, who is just an authenticated tenant user, not an operator.
            logger.warning("AI provider '%s' call failed", label, exc_info=True)
            last_error = f"{label} failed"
            continue  # try the next configured provider, if any

    raise HTTPException(502, "AI is temporarily unavailable. Please try again in a moment.")


@router.post("/chat")
def ai_chat(req: ChatRequest, user: models.User = Depends(auth.get_current_user)):
    full_system = SYSTEM_PROMPT + "\n\nCONTEXT:\n" + (req.context.strip() or "(no data context was provided for this question)")
    return complete(full_system, req.message)
