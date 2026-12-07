from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from datetime import datetime
from app.database import get_db
from app import models, auth

router = APIRouter(prefix="/api/data", tags=["data"])

def _require_editor(user: models.User):
    """VIEWER is meant to be read-only everywhere (the frontend hides every Edit/Delete
    button for it — see AUTH.canEdit() in app.html). That was previously only a UI-level
    restriction: this endpoint itself accepted a PUT/PATCH from ANY authenticated user,
    VIEWER included, so a VIEWER could bypass the UI entirely (devtools console, curl,
    Postman — anything that can send an authenticated request) and still delete or edit
    data. Enforcing it here closes that gap at the only place that actually matters."""
    if user.role == "VIEWER":
        raise HTTPException(status_code=403, detail="Viewers have read-only access")

@router.get("/")
def get_data(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Get all tenant data for the current user."""
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    if not record:
        return {}
    return record.payload

@router.put("/")
def save_data(
    payload: dict,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Save (replace) all tenant data."""
    _require_editor(user)
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    if record:
        record.payload = payload
        record.updated_at = datetime.utcnow()
    else:
        record = models.TenantData(tenant_id=user.tenant_id, payload=payload)
        db.add(record)
    db.commit()
    return {"ok": True}

@router.patch("/")
def patch_data(
    patch: dict,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Merge patch into existing tenant data (top-level keys only)."""
    _require_editor(user)
    record = db.query(models.TenantData).filter(
        models.TenantData.tenant_id == user.tenant_id
    ).first()
    if not record:
        raise HTTPException(status_code=404, detail="No data found")
    merged = {**record.payload, **patch}
    record.payload = merged
    record.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True}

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
