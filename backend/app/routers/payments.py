# ───── Statement payment status (Knowledge Base §5.13) ─────
# PAID is a historical fact: once recorded it is never reverted, edited or
# deleted — there is deliberately no PUT/PATCH/DELETE here. "No row" means
# unpaid. Re-auditing a PAID statement never alters this record; the audit
# engine adds a separate ADJUSTMENT_REQUIRED finding instead.
import math
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth
from app.database import get_db

router = APIRouter(prefix="/api/payments", tags=["payments"])


def _out(p: mp.StatementPayment) -> dict:
    return {"statementId": p.statement_id, "status": "PAID", "amount": p.amount, "recordedBy": p.recorded_by,
            "paidAt": p.paid_at.isoformat() if p.paid_at else None, "note": p.note}


class MarkPaidIn(BaseModel):
    amount: float | None = None
    note: str | None = Field(default=None, max_length=1000)


@router.get("/statements")
def list_paid(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.StatementPayment).filter(mp.StatementPayment.tenant_id == user.tenant_id)\
        .order_by(mp.StatementPayment.id.desc()).limit(2000).all()
    return [_out(r) for r in rows]


@router.get("/statements/{statement_id}")
def get_status(statement_id: str, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    p = db.query(mp.StatementPayment).filter(
        mp.StatementPayment.tenant_id == user.tenant_id, mp.StatementPayment.statement_id == statement_id).first()
    return _out(p) if p else {"statementId": statement_id, "status": "UNPAID"}


@router.post("/statements/{statement_id}/paid")
def mark_paid(statement_id: str, body: MarkPaidIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    if not statement_id.strip() or len(statement_id) > 100:
        raise HTTPException(400, "Invalid statement id")
    if body.amount is not None and (not math.isfinite(body.amount) or body.amount < 0 or body.amount > 1_000_000_000):
        raise HTTPException(400, "amount must be a finite, non-negative number")
    if db.query(mp.StatementPayment).filter(
            mp.StatementPayment.tenant_id == user.tenant_id, mp.StatementPayment.statement_id == statement_id).first():
        raise HTTPException(409, "This statement is already marked PAID — a PAID record is never changed or reverted")
    p = mp.StatementPayment(tenant_id=user.tenant_id, statement_id=statement_id, amount=body.amount,
                             recorded_by=user.id, paid_at=datetime.utcnow(), note=body.note)
    db.add(p)
    auth.log_audit(db, user.tenant_id, user.id, "PAYMENT", f"Statement {statement_id} marked PAID")
    try:
        db.commit()
    except IntegrityError:   # two simultaneous requests: the DB unique constraint is the final arbiter
        db.rollback()
        raise HTTPException(409, "This statement is already marked PAID — a PAID record is never changed or reverted")
    db.refresh(p)
    return _out(p)
