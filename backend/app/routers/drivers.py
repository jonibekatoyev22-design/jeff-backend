# ───── Driver governance API (Knowledge Base §5.1, §5.2, §5.3) ─────
# Read: any authenticated user, scoped to their own tenant.
# Write (status change, alias confirmation): COMPANY_ADMIN / SUPER_ADMIN only —
# every one of these is a human decision the system must never take for itself.
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth
from app.database import get_db
from app import governance

router = APIRouter(prefix="/api/drivers", tags=["drivers"])

_STATUSES = ("ACTIVE", "INACTIVE", "PENDING")


def _tid(user: models.User) -> str:
    return user.tenant_id


def _reg_out(r: mp.DriverRegistry) -> dict:
    return {"driverId": r.driver_id, "displayName": r.display_name, "status": r.status,
            "createdAt": r.created_at.isoformat() if r.created_at else None,
            "statusChangedAt": r.status_changed_at.isoformat() if r.status_changed_at else None}


# ───── §5.1 balance history (read-only, append-only by construction) ─────
@router.get("/balance-history")
def balance_history(driver_id: str | None = None, balance_type: str | None = None,
                    user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = db.query(mp.DriverBalanceHistory).filter(mp.DriverBalanceHistory.tenant_id == _tid(user))
    if driver_id: q = q.filter(mp.DriverBalanceHistory.driver_id == driver_id)
    if balance_type: q = q.filter(mp.DriverBalanceHistory.balance_type == balance_type.strip().lower())
    rows = q.order_by(mp.DriverBalanceHistory.id.asc()).limit(2000).all()
    return [{"id": r.id, "driverId": r.driver_id, "statementId": r.statement_id, "period": r.period,
             "balanceType": r.balance_type, "amount": r.amount, "previousAmount": r.previous_amount,
             "delta": r.delta, "spansGap": r.spans_gap, "revision": r.revision, "supersedesId": r.supersedes_id,
             "recordedAt": r.recorded_at.isoformat() if r.recorded_at else None} for r in rows]


# ───── §5.3 driver master registry ─────
@router.get("/registry")
def list_registry(status: str | None = None, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = db.query(mp.DriverRegistry).filter(mp.DriverRegistry.tenant_id == _tid(user))
    if status: q = q.filter(mp.DriverRegistry.status == status.upper())
    return [_reg_out(r) for r in q.order_by(mp.DriverRegistry.driver_id.asc()).limit(2000).all()]


class StatusChangeIn(BaseModel):
    status: str = Field(max_length=20)
    reason: str | None = Field(default=None, max_length=1000)


def _final_settlement_checklist(db: Session, tenant_id: str, driver_id: str) -> list[dict]:
    """Open questions for the accountant when a driver goes INACTIVE (§5.3):
    every balance type whose latest recorded value is non-zero, plus any
    unresolved findings. The system lists them — it never decides them."""
    latest: dict[str, mp.DriverBalanceHistory] = {}
    for h in db.query(mp.DriverBalanceHistory).filter(
            mp.DriverBalanceHistory.tenant_id == tenant_id, mp.DriverBalanceHistory.driver_id == driver_id,
    ).order_by(mp.DriverBalanceHistory.id.asc()).all():
        latest[h.balance_type] = h
    decisions = db.query(mp.SettlementDecision).filter(
        mp.SettlementDecision.tenant_id == tenant_id, mp.SettlementDecision.driver_id == driver_id,
        mp.SettlementDecision.status.in_(["APPROVED", "PENDING"])).all()

    def _decided(t: str, status: str) -> list:
        return [d for d in decisions if d.status == status and (d.balance_type or "").strip().lower() == t.strip().lower()]
    items = []
    for t, h in sorted(latest.items()):
        if abs(h.amount) <= 0.005:
            continue
        approved = _decided(t, "APPROVED")
        pending = _decided(t, "PENDING")
        covered = sum(d.amount for d in approved)
        # The system only REPORTS state. It never settles, nets or zeroes a balance (§5.3/§5.4).
        if approved and covered + 0.005 >= abs(h.amount):
            state, q = "DECIDED", f"'{t}' balance of {h.amount:.2f} is covered by approved decision(s) totalling {covered:.2f}."
        elif approved:
            state, q = "PARTIAL", f"'{t}' balance of {h.amount:.2f}: approved decisions cover only {covered:.2f} — the rest still needs a decision."
        elif pending:
            state, q = "PENDING_DECISION", f"'{t}' balance of {h.amount:.2f}: a decision is waiting for a second admin's review."
        else:
            state, q = "OPEN", f"'{t}' balance of {h.amount:.2f} is still on file — what should happen to it?"
        items.append({"kind": "BALANCE", "balanceType": t, "amount": h.amount, "state": state,
                      "decidedAmount": covered, "decisionIds": [d.id for d in approved + pending], "question": q})
    open_n = db.query(mp.AuditAlert).filter(
        mp.AuditAlert.tenant_id == tenant_id, mp.AuditAlert.driver_id == driver_id,
        mp.AuditAlert.status.in_(["OPEN", "PENDING_RESOLUTION", "APPROVED_AWAITING_PAYMENT"])).count()
    if open_n:
        items.append({"kind": "FINDINGS", "count": open_n,
                      "question": f"{open_n} unresolved finding(s) exist for this driver."})
    return items


@router.put("/registry/{driver_id}/status")
def change_status(driver_id: str, body: StatusChangeIn, user: models.User = Depends(auth.require_admin),
                  db: Session = Depends(get_db)):
    new = body.status.upper()
    if new not in _STATUSES:
        raise HTTPException(400, "status must be ACTIVE, INACTIVE or PENDING")
    if len(driver_id) > 100:
        raise HTTPException(400, "driver_id too long")
    tid = _tid(user)
    reg = db.query(mp.DriverRegistry).filter(mp.DriverRegistry.tenant_id == tid, mp.DriverRegistry.driver_id == driver_id).first()
    if not reg:
        if driver_id not in governance.known_drivers(db, tid):
            raise HTTPException(404, "Unknown driver")
        reg = mp.DriverRegistry(tenant_id=tid, driver_id=driver_id,
                                display_name=governance.known_drivers(db, tid).get(driver_id) or None, status="PENDING")
        db.add(reg)
        db.flush()
    if new == "INACTIVE" and not (body.reason and body.reason.strip()):
        raise HTTPException(400, "A reason is required to deactivate a driver")
    old = reg.status
    if old == new:
        return {"registry": _reg_out(reg), "finalSettlementChecklist": []}
    reg.status = new
    reg.status_changed_at = datetime.utcnow()
    db.add(mp.DriverStatusLog(tenant_id=tid, driver_id=driver_id, from_status=old, to_status=new,
                               changed_by=user.id, reason=body.reason))
    auth.log_audit(db, tid, user.id, "DRIVER", f"Driver {driver_id} status {old} -> {new}")
    db.commit()
    checklist = _final_settlement_checklist(db, tid, driver_id) if new == "INACTIVE" else []
    return {"registry": _reg_out(reg), "finalSettlementChecklist": checklist}


@router.get("/registry/{driver_id}/checklist")
def settlement_checklist(driver_id: str, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if len(driver_id) > 100:
        raise HTTPException(400, "driver_id too long")
    return _final_settlement_checklist(db, _tid(user), driver_id)


@router.get("/registry/{driver_id}/log")
def status_log(driver_id: str, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.DriverStatusLog).filter(
        mp.DriverStatusLog.tenant_id == _tid(user), mp.DriverStatusLog.driver_id == driver_id,
    ).order_by(mp.DriverStatusLog.id.asc()).all()
    return [{"fromStatus": r.from_status, "toStatus": r.to_status, "changedBy": r.changed_by, "reason": r.reason,
             "at": r.at.isoformat() if r.at else None} for r in rows]


# ───── §5.2 identity matching + permanent alias table ─────
class MatchIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


@router.post("/match")
def match(body: MatchIn, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Suggests who a statement's driver name probably is. A suggestion only —
    nothing is linked until a human confirms it via POST /aliases."""
    return governance.match_driver(db, _tid(user), body.name)


class AliasIn(BaseModel):
    alias: str = Field(min_length=1, max_length=200)
    driver_id: str = Field(min_length=1, max_length=100)


@router.get("/aliases")
def list_aliases(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.DriverAlias).filter(mp.DriverAlias.tenant_id == _tid(user)).order_by(mp.DriverAlias.id.asc()).limit(5000).all()
    return [{"id": r.id, "driverId": r.driver_id, "alias": r.alias_raw, "confirmedBy": r.confirmed_by,
             "createdAt": r.created_at.isoformat() if r.created_at else None} for r in rows]


@router.post("/aliases")
def confirm_alias(body: AliasIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    tid = _tid(user)
    key = governance.normalize_name(body.alias)
    if not key:
        raise HTTPException(400, "alias has no usable characters")
    if body.driver_id not in governance.known_drivers(db, tid):
        raise HTTPException(404, "Unknown driver")
    existing = db.query(mp.DriverAlias).filter(mp.DriverAlias.tenant_id == tid, mp.DriverAlias.alias_normalized == key).first()
    if existing:
        if existing.driver_id == body.driver_id:
            return {"id": existing.id, "driverId": existing.driver_id, "alias": existing.alias_raw}
        raise HTTPException(409, "That name is already confirmed as a different driver")
    row = mp.DriverAlias(tenant_id=tid, driver_id=body.driver_id, alias_raw=body.alias.strip(),
                          alias_normalized=key, confirmed_by=user.id)
    db.add(row)
    auth.log_audit(db, tid, user.id, "DRIVER", f"Alias '{body.alias.strip()}' confirmed for driver {body.driver_id}")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That name is already confirmed")
    db.refresh(row)
    return {"id": row.id, "driverId": row.driver_id, "alias": row.alias_raw}


@router.delete("/aliases/{alias_id}")
def delete_alias(alias_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.DriverAlias).filter(mp.DriverAlias.id == alias_id, mp.DriverAlias.tenant_id == _tid(user)).first()
    if not row:
        raise HTTPException(404, "Not found")
    auth.log_audit(db, _tid(user), user.id, "DRIVER", f"Alias '{row.alias_raw}' for driver {row.driver_id} removed")
    db.delete(row)
    db.commit()
    return {"ok": True}
