"""Minimal in-memory rate limiter for sensitive endpoints (login, register).

No extra dependency (no Redis/slowapi) — keeps a small dict in process memory.
Good enough to stop basic brute-force / credential-stuffing against a
single-worker deployment like this one. If the service ever runs multiple
worker processes behind a load balancer, this would need to move to a shared
store (e.g. Redis) since each worker would otherwise keep its own counts.
"""
import time
from collections import defaultdict
from fastapi import HTTPException, Request

# key -> list of attempt timestamps (seconds)
_attempts: dict[str, list[float]] = defaultdict(list)

def _client_key(request: Request, extra: str = "") -> str:
    ip = request.client.host if request.client else "unknown"
    return f"{ip}:{extra}"

def check_rate_limit(request: Request, extra: str = "", max_attempts: int = 8, window_seconds: int = 300):
    """Raise 429 if this client has already made >= max_attempts in the
    trailing window_seconds. Call this BEFORE doing the password check, and
    call record_attempt() after a failed attempt (not after a success)."""
    key = _client_key(request, extra)
    now = time.time()
    _attempts[key] = [t for t in _attempts[key] if now - t < window_seconds]
    if len(_attempts[key]) >= max_attempts:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a few minutes and try again.")

def record_attempt(request: Request, extra: str = ""):
    key = _client_key(request, extra)
    _attempts[key].append(time.time())

def clear_attempts(request: Request, extra: str = ""):
    key = _client_key(request, extra)
    _attempts.pop(key, None)
