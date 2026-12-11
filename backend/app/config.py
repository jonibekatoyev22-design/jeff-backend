from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    SECRET_KEY: str = "change-me"
    DATABASE_URL: str = "sqlite:///./jeff.db"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 hours
    CORS_ORIGINS: str = "http://localhost:5173,https://jeffworld.dev,https://frabjous-kheer-3528af.netlify.app"
    # The platform owner — auto-approved on register, the only account that can approve
    # or reject every other company that signs up. Override via env var in production.
    PLATFORM_OWNER_EMAIL: str = "jonibekatoyev22@gmail.com"
    # Powers the AI Audit Chat drawer (app/routers/ai.py). Either or both may be
    # set — Groq is tried first by default (it's free), OpenAI second, and if the
    # first configured provider's call fails (rate limit, outage), the other one
    # is tried automatically before giving up. With neither set, the chat falls
    # back to the deterministic ASK engine on the frontend — nothing breaks, the
    # AI reply just isn't available yet. Set in Render → Environment, never commit them.
    OPENAI_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "llama-3.3-70b-versatile"
    OPENAI_MODEL: str = "gpt-6-luna"  # cheapest current (non-deprecated) OpenAI model; override via env var if needed
    # LLM.kiwi — another genuinely free (no card) OpenAI-compatible provider,
    # tried between Groq and OpenAI. See https://llm.kiwi
    KIWI_API_KEY: str = ""
    KIWI_MODEL: str = "auto"
    # Claude (Anthropic) via its official OpenAI-SDK compatibility layer
    # (base_url points at Anthropic, not OpenAI). Anthropic documents this layer
    # as meant for testing/evaluation rather than long-term production use, so
    # it's tried after the free providers, same tier as OpenAI (paid, needs its
    # own billing at console.anthropic.com). Model: a current Claude model ID.
    # Also powers the Upload Center's AI file reader (app/ai_extract.py,
    # POST /api/files/import/ai), called through Anthropic's native Messages
    # API. Optional: ANTHROPIC_EXTRACT_MODEL env var to use a different model
    # just for file reading; otherwise ANTHROPIC_MODEL below is used.
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-5"
    # Optional override: "groq", "kiwi", "anthropic" or "openai" to force one,
    # instead of auto-preferring the free providers. Set to "anthropic" in Render to
    # make Claude the AI Audit Chat's answering model instead of Groq/OpenAI.
    AI_PROVIDER: str = ""

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",")]

    class Config:
        env_file = ".env"

settings = Settings()
