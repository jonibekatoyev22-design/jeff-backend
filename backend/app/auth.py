from datetime import datetime, timedelta
from passlib.context import CryptContext
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db
from app import models

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
# auto_error=False: don't 401 just because there's no Authorization header —
# get_current_user() below falls back to the httpOnly cookie in that case.
# Kept around (instead of extracting the header by hand) purely so this still
# shows up correctly in /docs and still works with Postman/curl-style API
# clients that send a real Bearer header instead of a cookie.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)

# Holds the session JWT as an httpOnly cookie — never readable by page
# JavaScript, unlike the old localStorage token, so a stored-XSS bug
# elsewhere on the page can no longer just read it out of browser storage.
# SameSite=None + Secure is required because the frontend (jeffworld.dev /
# Netlify) and this API (onrender.com) are different sites — the browser
# only attaches a cross-site cookie when both of those are set. Secure also
# means this cookie is simply never sent at all over plain http://, which is
# fine here since both sides are always served over https.
COOKIE_NAME = "jeff_access_token"

def set_auth_cookie(response: Response, token: str):
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=True,
        samesite="none",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

def clear_auth_cookie(response: Response):
    # Attributes must match what was used to set it, or some browsers won't
    # recognize it as the same cookie to delete.
    response.delete_cookie(key=COOKIE_NAME, path="/", samesite="none", secure=True)

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)

def create_access_token(data: dict) -> str:
    payload = data.copy()
    payload["exp"] = datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(payload, settings.SECRET_KEY, algorithm="HS256")

def get_current_user(
    request: Request,
    header_token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> models.User:
    creds_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    # Prefer an explicit Authorization header (API clients, Swagger "Authorize"
    # button) when present; otherwise fall back to the httpOnly cookie the
    # browser sends automatically. Either one is accepted — this is purely
    # additive, so any client still sending the header keeps working exactly
    # as before.
    token = header_token or request.cookies.get(COOKIE_NAME)
    if not token:
        raise creds_exception
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        user_id: int = payload.get("sub")
        if user_id is None:
            raise creds_exception
    except JWTError:
        raise creds_exception

    user = db.query(models.User).filter(models.User.id == int(user_id)).first()
    if user is None or not user.is_active:
        raise creds_exception
    return user

def require_admin(user: models.User = Depends(get_current_user)) -> models.User:
    if user.role not in ("COMPANY_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user

def require_super_admin(user: models.User = Depends(get_current_user)) -> models.User:
    if user.role != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Platform-owner access required")
    return user

def log_audit(db: Session, tenant_id: str, user_id: int | None, category: str, message: str, meta: dict | None = None):
    entry = models.AuditLogEntry(
        tenant_id=tenant_id, user_id=user_id, category=category, message=message, meta=meta or {},
    )
    db.add(entry)
