from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from app.config import settings
from app.database import engine, Base
from app import models_policy  # noqa: F401 — registers the Policy-schema tables with Base.metadata
from app.routers import auth, data, files, ai, policy, audit

Base.metadata.create_all(bind=engine)

# Lightweight, idempotent column migration — there's no Alembic here, and
# create_all() only creates tables that don't exist yet, never adds columns
# to a table that's already live in Postgres. Safe to run on every boot.
def _migrate():
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR"))
            conn.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE"))
            conn.execute(text("ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS ai_note TEXT"))
            conn.execute(text("ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS ai_note_generated_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE statement_raw_sections ADD COLUMN IF NOT EXISTS driver_id VARCHAR"))
            conn.execute(text("ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS period VARCHAR"))
            conn.execute(text("ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS delta FLOAT"))
            conn.execute(text("ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS source_refs JSON"))
    except Exception:
        pass  # e.g. local sqlite dev DB, which doesn't support IF NOT EXISTS here — harmless

_migrate()

app = FastAPI(title="Jeff Accountant API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(data.router)
app.include_router(files.router)
app.include_router(ai.router)
app.include_router(policy.router)
app.include_router(audit.router)

@app.get("/")
def health():
    return {"status": "ok", "app": "Jeff Accountant API"}
