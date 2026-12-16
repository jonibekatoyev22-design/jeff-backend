# ───── Final Settlement Decisions — Knowledge Base §5.4 (maker-checker) ─────
# Refund / write-off / adjustment decisions about a driver's leftover balance.
#   * Anyone in the tenant may PROPOSE (the "maker" is usually an ordinary user).
#   * Only a COMPANY_ADMIN may APPROVE or REJECT — and never their own proposal,
#     not even the owner (segregation of duties, enforced here on the server).
#   * Rows are never edited or deleted. A decision is PENDING → APPROVED or
#     REJECTED exactly once (compare-and-set, so two admins clicking at the same
#     moment cannot both "win"). Changing one's mind = a new proposal.
import math
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth
from app.database import get_db

router = APIRouter(prefix="/api/settlements", tags=["settlements"])

_TYPES = ("REFUND", "WRITE_OFF", "ADJUSTMENT")


class ProposeIn(BaseModel):
    driver_id: str = Field(min_length=1, max_length=100)
    decision_type: str = Field(max_length=20)
    balance_type: str | None = Field(default=None, max_length=60)
    amount: float
    reason: str = Field(min_length=3, max_length=4000)
    evidence_ids: list[int] = Field(default_factory=list, max_length=50)


class DecideIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


def _out(r: mp.SettlementDecision) -> dict:
    return {"id": r.id, "driverId": r.driver_id, "decisionType": r.decision_type, "balanceType": r.balance_type,
            "amount": r.amount, "reason": r.reason, "evidenceIds": r.evidence_ids or [], "status": r.status,
            "proposedBy": r.proposed_by, "proposedAt": r.proposed_at.isoformat() if r.proposed_at else None,
            "decidedBy": r.decided_by, "decidedAt": r.decided_at.isoformat() if r.decided_at else None,
            "decisionNote": r.decision_note}


@router.get("")
def list_decisions(driver_id: str | None = None, status: str | None = None,
                   user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = db.query(mp.SettlementDecision).filter(mp.SettlementDecision.tenant_id == user.tenant_id)
    if driver_id:
        q = q.filter(mp.SettlementDecision.driver_id == driver_id)
    if status:
        q = q.filter(mp.SettlementDecision.status == status)
    return [_out(r) for r in q.order_by(mp.SettlementDecision.id.desc()).limit(500).all()]


@router.post("")
def propose(body: ProposeIn, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if body.decision_type not in _TYPES:
        raise HTTPException(400, f"decision_type must be one of {', '.join(_TYPES)}")
    if not math.isfinite(body.amount) or body.amount <= 0 or body.amount > 1_000_000_000:
        raise HTTPException(400, "amount must be a finite number above 0")
    if not db.query(mp.DriverRegistry).filter(
            mp.DriverRegistry.tenant_id == user.tenant_id, mp.DriverRegistry.driver_id == body.driver_id).first():
        raise HTTPException(404, "Driver is not in the registry")
    ev_ids = sorted(set(body.evidence_ids))
    if ev_ids:
        found = db.query(mp.EvidenceDocument.id).filter(
            mp.EvidenceDocument.tenant_id == user.tenant_id, mp.EvidenceDocument.id.in_(ev_ids)).count()
        if found != len(ev_ids):
            raise HTTPException(400, "One or more evidence documents do not exist")
    dup = db.query(mp.SettlementDecision).filter(
        mp.SettlementDecision.tenant_id == user.tenant_id, mp.SettlementDecision.driver_id == body.driver_id,
        mp.SettlementDecision.decision_type == body.decision_type, mp.SettlementDecision.balance_type == body.balance_type,
        mp.SettlementDecision.amount == body.amount, mp.SettlementDecision.status == "PENDING").first()
    if dup:
        raise HTTPException(409, f"An identical decision (#{dup.id}) is already waiting for review")
    row = mp.SettlementDecision(
        tenant_id=user.tenant_id, driver_id=body.driver_id, decision_type=body.decision_type,
        balance_type=(body.balance_type or None), amount=body.amount, reason=body.reason.strip(),
        evidence_ids=ev_ids, status="PENDING", proposed_by=user.id, proposed_at=datetime.utcnow())
    db.add(row)
    auth.log_audit(db, user.tenant_id, user.id, "SETTLEMENT",
                   f"{body.decision_type} of {body.amount:.2f} proposed for driver {body.driver_id}")
    db.commit()
    db.refresh(row)
    return _out(row)


def _decide(decision_id: int, to_status: str, note: str | None, user: models.User, db: Session) -> dict:
    row = db.query(mp.SettlementDecision).filter(
        mp.SettlementDecision.id == decision_id, mp.SettlementDecision.tenant_id == user.tenant_id).first()
    if not row:
        raise HTTPException(404, "Not found")
    if row.status != "PENDING":
        raise HTTPException(409, f"Already {row.status} — a decision is final")
    if row.proposed_by == user.id:
        raise HTTPException(403, "You proposed this decision — a different admin must review it")
    if to_status == "REJECTED" and not (note or "").strip():
        raise HTTPException(400, "A reason is required to reject")
    # compare-and-set: only one reviewer can move it out of PENDING
    n = db.query(mp.SettlementDecision).filter(
        mp.SettlementDecision.id == row.id, mp.SettlementDecision.status == "PENDING"
    ).update({"status": to_status, "decided_by": user.id, "decided_at": datetime.utcnow(),
              "decision_note": (note or "").strip() or None}, synchronize_session=False)
    if n != 1:
        db.rollback()
        raise HTTPException(409, "Already decided by someone else")
    auth.log_audit(db, user.tenant_id, user.id, "SETTLEMENT",
                   f"Settlement decision #{row.id} {to_status} ({row.decision_type} {row.amount:.2f}, driver {row.driver_id})")
    db.commit()
    db.refresh(row)
    return _out(row)


@router.post("/{decision_id}/approve")
def approve(decision_id: int, body: DecideIn | None = None, user: models.User = Depends(auth.require_admin),
            db: Session = Depends(get_db)):
    return _decide(decision_id, "APPROVED", body.note if body else None, user, db)


@router.post("/{decision_id}/reject")
def reject(decision_id: int, body: DecideIn, user: models.User = Depends(auth.require_admin),
           db: Session = Depends(get_db)):
    return _decide(decision_id, "REJECTED", body.note, user, db)
