import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from app.config import settings
from app.database import engine, Base
from app import models_policy  # noqa: F401 — registers the Policy-schema tables with Base.metadata
from app.routers import auth, data, files, ai, policy, audit, evidence, drivers, payments, settlements, roster, fleet

logger = logging.getLogger("jeff.migrate")
logging.basicConfig(level=logging.INFO)

# Fail fast instead of silently signing every JWT with a publicly-known
# string. SECRET_KEY has a "change-me" default (app/config.py) so local dev
# works with zero setup — but if that default ever reached production
# un-overridden, anyone could forge a valid auth token for any user_id,
# including SUPER_ADMIN (the platform owner), with no credentials at all.
# This check costs nothing and turns that into a boot-time crash (visible
# immediately in Render's logs) instead of a silent, invisible vulnerability.
if settings.SECRET_KEY == "change-me":  # noqa: S105 — comparing against the known-insecure default, not a real secret
    raise RuntimeError(
        "SECRET_KEY is still the default ('change-me'). Set a real, random SECRET_KEY "
        "in Render → Environment before starting this service — this is required for "
        "auth tokens to be unforgeable. Refusing to start with the default."
    )
# Security audit (2026-12): the python-jose version this app uses has an
# unpatched upstream bug (CVE-2026-120459) where its HMAC key handling
# accepts a zero-length secret — meaning if SECRET_KEY were ever blank
# (empty env var, typo in Render, etc.) ANY signature, including an empty
# one, would verify as valid and every account — SUPER_ADMIN included —
# could be impersonated with no credentials at all. The "change-me" check
# above doesn't catch an empty string, so it's checked separately here.
# Also reject anything short enough to be brute-forceable (HS256 signatures
# are only as strong as the key signing them).
if not settings.SECRET_KEY or len(settings.SECRET_KEY) < 32:
    raise RuntimeError(
        "SECRET_KEY is missing or too short (minimum 32 characters). Set a real, "
        "random SECRET_KEY in Render → Environment before starting this service — "
        "this is required for auth tokens to be unforgeable. Refusing to start."
    )

Base.metadata.create_all(bind=engine)

# Lightweight, idempotent column migration — there's no Alembic here, and
# create_all() only creates tables that don't exist yet, never adds columns
# to a table that's already live in Postgres. Safe to run on every boot.
#
# Each ALTER TABLE runs in its OWN transaction (not all-or-nothing) so one
# unexpected failure (e.g. a column added by hand with a slightly different
# type) can't block every other, unrelated column from being added. Any
# failure is logged (visible in Render's Logs tab) instead of silently
# swallowed — previously a real migration failure here would look exactly
# like "nothing to do", with no way to notice until something downstream
# broke from a missing column.
_MIGRATIONS = [
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR",
    "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS ai_note TEXT",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS ai_note_generated_at TIMESTAMP",
    "ALTER TABLE statement_raw_sections ADD COLUMN IF NOT EXISTS driver_id VARCHAR",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS period VARCHAR",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS delta FLOAT",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS source_refs JSON",
    "ALTER TABLE tenant_data ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1",
    # §5.6/§5.7 governance layer (2026-12): maker-checker resolution + severity
    # downgrade fields on an existing, already-live audit_alerts table —
    # create_all() alone would never add these to a table Render's Postgres
    # already has from an earlier deploy, so they're migrated explicitly here.
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS proposed_resolution TEXT",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS proposed_by INTEGER",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS proposed_at TIMESTAMP",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS proposed_evidence_ids JSON",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS pending_severity_downgrade_to VARCHAR",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS pending_severity_downgrade_reason TEXT",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS pending_severity_downgrade_by INTEGER",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS pending_severity_downgrade_at TIMESTAMP",
    # §5.13 APPROVED_AWAITING_PAYMENT support
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS requires_payment BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS approved_at TIMESTAMP",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS payment_confirmed_by INTEGER",
    "ALTER TABLE audit_alerts ADD COLUMN IF NOT EXISTS payment_confirmed_at TIMESTAMP",
]

def _migrate():
    for stmt in _MIGRATIONS:
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception:
            # e.g. local sqlite dev DB, which doesn't support IF NOT EXISTS here — harmless.
            # On Postgres (production) this logs so a real failure is actually visible.
            logger.warning("Migration statement failed (continuing): %s", stmt, exc_info=True)

_migrate()

app = FastAPI(title="Jeff Accountant API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_list,
    # Must be True for the httpOnly auth cookie to be sent/accepted cross-site
    # (jeffworld.dev/Netlify <-> onrender.com are different sites). Safe only
    # because allow_origins above is an explicit list, never "*" — the CORS
    # spec (and browsers) forbid combining a wildcard origin with credentials.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(data.router)
app.include_router(files.router)
app.include_router(ai.router)
app.include_router(policy.router)
app.include_router(audit.router)
app.include_router(evidence.router)
app.include_router(drivers.router)
app.include_router(payments.router)
app.include_router(settlements.router)
app.include_router(roster.router)
app.include_router(fleet.router)

# Global request-size guard (2026-12 security audit): every individual
# upload endpoint (evidence, xlsx/pdf import) already enforces its own
# ~15MB cap on the bytes it actually reads, but nothing previously stopped
# an oversized request from reaching ANY endpoint in the first place — a
# cheap, app-wide denial-of-service vector (e.g. a multi-GB body aimed at a
# small JSON endpoint, tying up a worker before any route-level check runs).
# This rejects on the Content-Length header alone, before a single byte of
# the body is read, for every request across the whole API. It's a
# complement to — not a replacement for — the per-endpoint checks below,
# which still apply (and still matter for chunked requests with no
# Content-Length header, which this can't see).
_MAX_REQUEST_BYTES = 25 * 1024 * 1024   # 25MB — above the largest single-field cap (15MB) plus JSON/multipart overhead

@app.middleware("http")
async def max_request_size(request, call_next):
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > _MAX_REQUEST_BYTES:
                from fastapi.responses import JSONResponse
                return JSONResponse(status_code=413, content={"detail": "Request body too large"})
        except ValueError:
            pass
    return await call_next(request)

# Baseline browser-security headers on every response. None of these change
# what the API returns — they only tell the BROWSER to be stricter about how
# it's allowed to use the response, which costs nothing and closes off a
# few common attack classes (clickjacking, MIME-sniffing, leaking the full
# URL — including query strings — to third-party sites via the Referer header).
@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    return response

@app.get("/")
def health():
    return {"status": "ok", "app": "Jeff Accountant API"}
