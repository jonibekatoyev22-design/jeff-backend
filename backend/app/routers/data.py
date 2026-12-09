import json
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy.orm import Session
from datetime import datetime
from app.database import get_db
from app import models, auth

router = APIRouter(prefix="/api/data", tags=["data"])

# Top-level shape of a tenant's data blob. This is intentionally loose —
# the frontend is a single evolving file and new top-level keys get added
# there over time without a matching backend change, so we do NOT reject
# unknown keys. What we DO check: a handful of known keys must have the
# right JSON *type* (list vs dict) when present, and the whole payload
# can't be absurdly large. This catches the dangerous mistakes (a bad
# request body replacing "drivers" with a string, null, or a single
# object instead of a list — which would corrupt every page that reads
# data.drivers.forEach/.filter/etc and is hard to notice until much later)
# without being strict enough to break a legitimate save the moment the
# frontend's data shape evolves.
_LIST_KEYS = (
    "mcs", "drivers", "trucks", "statements", "uploads", "fleet", "balances",
    "auditRuns", "auditLog", "policyHistory", "users", "periods",
    "comcheck", "pendingDrivers", "leaseMiles",
)
_DICT_OR_NULL_KEYS = ("policy",)
_MAX_PAYLOAD_BYTES = 15 * 1024 * 1024  # 15 MB — generous for a JSON blob of one company's records

def _validate_tenant_payload(payload: dict, *, partial: bool):
    """Raises HTTPException(422) on a structurally unsafe payload. `partial=True`
    is used for PATCH, where only the keys actually present need checking."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")

    try:
        size = len(json.dumps(payload))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Request body is not valid JSON-serializable data")
    if size > _MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Request body too large ({size} bytes, max {_MAX_PAYLOAD_BYTES})")

    for key in _LIST_KEYS:
        if key in payload and payload[key] is not None and not isinstance(payload[key], list):
            raise HTTPException(status_code=422, detail=f"Field '{key}' must be a list, got {type(payload[key]).__name__}")
    for key in _DICT_OR_NULL_KEYS:
        if key in payload and payload[key] is not None and not isinstance(payload[key], dict):
            raise HTTPException(status_code=422, detail=f"Field '{key}' must be an object or null, got {type(payload[key]).__name__}")

def _require_editor(user: models.User):
    """VIEWER is meant to be read-only everywhere (the frontend hides every Edit/Delete
    button for it — see AUTH.canEdit() in app.html). That was previously only a UI-level
    restriction: this endpoint itself accepted a PUT/PATCH from ANY authenticated user,
    VIEWER included, so a VIEWER could bypass the UI entirely (devtools console, curl,
    Postman — anything that can send an authenticated request) and still delete or edit
    data. Enforcing it here closes that gap at the only place that actually matters."""
    if user.role == "VIEWER":
        raise HTTPException(status_code=403, detail="Viewers have read-only access")

def _check_version_or_409(record: "models.TenantData | None", expected_version: Optional[int]):
    """Optimistic concurrency check. Entirely OPT-IN and backward-compatible:
    if the caller doesn't send X-Expected-Version (older frontend, or any
    other API client), this does nothing and the save proceeds exactly as
    before — last write wins, same as always. A client that DOES send it is
    saying "I last saw version N" — if the record has since moved past N
    (someone else saved in the meantime), we reject with 409 instead of
    silently clobbering their change, and tell the caller the current
    version so it can decide whether to reload and retry."""
    if expected_version is None or record is None:
        return
    if record.version != expected_version:
        raise HTTPException(
            status_code=409,
            detail="This company's data was changed by someone else since you last loaded it. Please refresh and try again.",
            headers={"X-Data-Version": str(record.version)},
        )

@router.get("/")
def get_data(
    response: Response,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Get all tenant data for the current user."""
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    if not record:
        response.headers["X-Data-Version"] = "0"
        return {}
    response.headers["X-Data-Version"] = str(record.version)
    return record.payload

@router.put("/")
def save_data(
    payload: dict,
    response: Response,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
    x_expected_version: Optional[int] = Header(default=None, alias="X-Expected-Version"),
):
    """Save (replace) all tenant data."""
    _require_editor(user)
    _validate_tenant_payload(payload, partial=False)
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    _check_version_or_409(record, x_expected_version)
    if record:
        record.payload = payload
        record.version = (record.version or 1) + 1
        record.updated_at = datetime.utcnow()
    else:
        record = models.TenantData(tenant_id=user.tenant_id, payload=payload, version=1)
        db.add(record)
    db.commit()
    db.refresh(record)
    response.headers["X-Data-Version"] = str(record.version)
    return {"ok": True, "version": record.version}

@router.patch("/")
def patch_data(
    patch: dict,
    response: Response,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
    x_expected_version: Optional[int] = Header(default=None, alias="X-Expected-Version"),
):
    """Merge patch into existing tenant data (top-level keys only)."""
    _require_editor(user)
    _validate_tenant_payload(patch, partial=True)
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    if not record:
        raise HTTPException(status_code=404, detail="No data found")
    _check_version_or_409(record, x_expected_version)
    merged = {**record.payload, **patch}
    record.payload = merged
    record.version = (record.version or 1) + 1
    record.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(record)
    response.headers["X-Data-Version"] = str(record.version)
    return {"ok": True, "version": record.version}

@router.get("/audit-log")
def get_audit_log(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Server-recorded audit trail (who changed what, with a timestamp the client can't edit).
    Platform owner sees every tenant's entries; everyone else sees only their own tenant's."""
    q = db.query(models.AuditLogEntry)
    if user.role != "SUPER_ADMIN":
        q = q.filter(models.AuditLogEntry.tenant_id == user.tenant_id)
    rows = q.order_by(models.AuditLogEntry.created_at.desc()).limit(500).all()
    return [
        {
            "id": r.id, "tenantId": r.tenant_id, "userId": r.user_id,
            "category": r.category, "message": r.message, "meta": r.meta,
            "createdAt": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
