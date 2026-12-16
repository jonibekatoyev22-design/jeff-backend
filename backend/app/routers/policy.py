# ───── Per-Company Policy API (Phase 1 of the Universal Audit Engine spec) ─────
# Read: any authenticated user, scoped to their own tenant.
# Write (create/update/delete): COMPANY_ADMIN or SUPER_ADMIN only — these are
# exactly the numbers the spec says must never be hardcoded in the engine, so
# they live here, per tenant, editable only by the people who own the policy.
from datetime import date, datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
import math
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.database import get_db
from app import models, models_policy as mp, auth

router = APIRouter(prefix="/api/policy", tags=["policy"])


def _tenant_of(user: models.User) -> str:
    return user.tenant_id


# ───── Driver categories (Rule 1/2/13) ─────
class DriverCategoryIn(BaseModel):
    category_name: str
    payment_method: str   # per_mile | percentage | flat
    rate_value: float
    effective_date_from: date
    effective_date_to: date | None = None
    note: str | None = None

@router.get("/driver-categories")
def list_driver_categories(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.CompanyDriverCategory).filter(mp.CompanyDriverCategory.tenant_id == _tenant_of(user)).order_by(mp.CompanyDriverCategory.effective_date_from.desc()).all()
    return [_category_out(r) for r in rows]

@router.post("/driver-categories")
def create_driver_category(body: DriverCategoryIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    if body.payment_method not in ("per_mile", "percentage", "flat"):
        raise HTTPException(400, "payment_method must be per_mile, percentage, or flat")
    row = mp.CompanyDriverCategory(tenant_id=_tenant_of(user), approved_by=user.id, **body.model_dump())
    db.add(row); db.commit(); db.refresh(row)
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", f"Added driver category '{body.category_name}' ({body.payment_method} {body.rate_value})")
    db.commit()
    return _category_out(row)

@router.put("/driver-categories/{row_id}")
def update_driver_category(row_id: int, body: DriverCategoryIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyDriverCategory).filter(mp.CompanyDriverCategory.id == row_id, mp.CompanyDriverCategory.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    for k, v in body.model_dump().items(): setattr(row, k, v)
    db.commit()
    return _category_out(row)

@router.delete("/driver-categories/{row_id}")
def delete_driver_category(row_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyDriverCategory).filter(mp.CompanyDriverCategory.id == row_id, mp.CompanyDriverCategory.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    db.delete(row); db.commit()
    return {"ok": True}

def _category_out(r):
    return {"id": r.id, "categoryName": r.category_name, "paymentMethod": r.payment_method, "rateValue": r.rate_value,
            "effectiveDateFrom": r.effective_date_from.isoformat() if r.effective_date_from else None,
            "effectiveDateTo": r.effective_date_to.isoformat() if r.effective_date_to else None,
            "approvedBy": r.approved_by, "note": r.note}


# ───── Fixed charges (Rule 3/7/9) ─────
class FixedChargeIn(BaseModel):
    charge_name: str
    amount: float
    applies_to_category: str | None = None
    proration_enabled: bool = True
    effective_date_from: date
    effective_date_to: date | None = None

@router.get("/fixed-charges")
def list_fixed_charges(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.CompanyFixedCharge).filter(mp.CompanyFixedCharge.tenant_id == _tenant_of(user)).order_by(mp.CompanyFixedCharge.effective_date_from.desc()).all()
    return [_charge_out(r) for r in rows]

@router.post("/fixed-charges")
def create_fixed_charge(body: FixedChargeIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = mp.CompanyFixedCharge(tenant_id=_tenant_of(user), **body.model_dump())
    db.add(row); db.commit(); db.refresh(row)
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", f"Added fixed charge '{body.charge_name}' ({body.amount})")
    db.commit()
    return _charge_out(row)

@router.put("/fixed-charges/{row_id}")
def update_fixed_charge(row_id: int, body: FixedChargeIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyFixedCharge).filter(mp.CompanyFixedCharge.id == row_id, mp.CompanyFixedCharge.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    for k, v in body.model_dump().items(): setattr(row, k, v)
    db.commit()
    return _charge_out(row)

@router.delete("/fixed-charges/{row_id}")
def delete_fixed_charge(row_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyFixedCharge).filter(mp.CompanyFixedCharge.id == row_id, mp.CompanyFixedCharge.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    db.delete(row); db.commit()
    return {"ok": True}

def _charge_out(r):
    return {"id": r.id, "chargeName": r.charge_name, "amount": r.amount, "appliesToCategory": r.applies_to_category,
            "prorationEnabled": r.proration_enabled,
            "effectiveDateFrom": r.effective_date_from.isoformat() if r.effective_date_from else None,
            "effectiveDateTo": r.effective_date_to.isoformat() if r.effective_date_to else None}


# ───── Escrow policy (Rule 8) — one row per tenant ─────
class EscrowIn(BaseModel):
    target_amount: float
    weekly_deduction_amount: float
    enabled: bool = True

@router.get("/escrow")
def get_escrow(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyEscrowPolicy).filter(mp.CompanyEscrowPolicy.tenant_id == _tenant_of(user)).first()
    if not row: return {"targetAmount": 0, "weeklyDeductionAmount": 0, "enabled": False}
    return {"targetAmount": row.target_amount, "weeklyDeductionAmount": row.weekly_deduction_amount, "enabled": row.enabled}

@router.put("/escrow")
def set_escrow(body: EscrowIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyEscrowPolicy).filter(mp.CompanyEscrowPolicy.tenant_id == _tenant_of(user)).first()
    if not row:
        row = mp.CompanyEscrowPolicy(tenant_id=_tenant_of(user))
        db.add(row)
    row.target_amount = body.target_amount
    row.weekly_deduction_amount = body.weekly_deduction_amount
    row.enabled = body.enabled
    row.updated_at = datetime.utcnow()
    db.commit()
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", "Updated escrow policy")
    db.commit()
    return {"ok": True}


# ───── Debt recovery policy (Rule 5) — one row per tenant ─────
class DebtRecoveryIn(BaseModel):
    max_single_week_recovery_pct: float
    min_net_pay_floor: float
    installment_required_above: float | None = None

@router.get("/debt-recovery")
def get_debt_recovery(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyDebtRecoveryPolicy).filter(mp.CompanyDebtRecoveryPolicy.tenant_id == _tenant_of(user)).first()
    if not row: return {"maxSingleWeekRecoveryPct": 100, "minNetPayFloor": 0, "installmentRequiredAbove": None}
    return {"maxSingleWeekRecoveryPct": row.max_single_week_recovery_pct, "minNetPayFloor": row.min_net_pay_floor,
            "installmentRequiredAbove": row.installment_required_above}

@router.put("/debt-recovery")
def set_debt_recovery(body: DebtRecoveryIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyDebtRecoveryPolicy).filter(mp.CompanyDebtRecoveryPolicy.tenant_id == _tenant_of(user)).first()
    if not row:
        row = mp.CompanyDebtRecoveryPolicy(tenant_id=_tenant_of(user))
        db.add(row)
    row.max_single_week_recovery_pct = body.max_single_week_recovery_pct
    row.min_net_pay_floor = body.min_net_pay_floor
    row.installment_required_above = body.installment_required_above
    row.updated_at = datetime.utcnow()
    db.commit()
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", "Updated debt recovery policy")
    db.commit()
    return {"ok": True}


# ───── MC / reconciliation groups (Rule 7) ─────
class MCIn(BaseModel):
    mc_name: str
    reconciliation_group: str | None = None

@router.get("/mc-list")
def list_mcs(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.CompanyMC).filter(mp.CompanyMC.tenant_id == _tenant_of(user)).order_by(mp.CompanyMC.mc_name).all()
    return [{"id": r.id, "mcName": r.mc_name, "reconciliationGroup": r.reconciliation_group} for r in rows]

@router.post("/mc-list")
def create_mc(body: MCIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = mp.CompanyMC(tenant_id=_tenant_of(user), **body.model_dump())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "mcName": row.mc_name, "reconciliationGroup": row.reconciliation_group}

@router.delete("/mc-list/{row_id}")
def delete_mc(row_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyMC).filter(mp.CompanyMC.id == row_id, mp.CompanyMC.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    db.delete(row); db.commit()
    return {"ok": True}


# ───── Approved driver exceptions (Rule 14) ─────
class ExceptionIn(BaseModel):
    driver_id: str
    rate_value: float
    reason: str | None = None
    effective_date: date

@router.get("/exceptions")
def list_exceptions(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.CompanyDriverException).filter(mp.CompanyDriverException.tenant_id == _tenant_of(user)).order_by(mp.CompanyDriverException.effective_date.desc()).all()
    return [{"id": r.id, "driverId": r.driver_id, "rateValue": r.rate_value, "reason": r.reason,
             "approvedBy": r.approved_by, "effectiveDate": r.effective_date.isoformat() if r.effective_date else None} for r in rows]

@router.post("/exceptions")
def create_exception(body: ExceptionIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = mp.CompanyDriverException(tenant_id=_tenant_of(user), approved_by=user.id, **body.model_dump())
    db.add(row); db.commit(); db.refresh(row)
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", f"Approved rate exception for driver {body.driver_id}")
    db.commit()
    return {"ok": True, "id": row.id}

@router.delete("/exceptions/{row_id}")
def delete_exception(row_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyDriverException).filter(mp.CompanyDriverException.id == row_id, mp.CompanyDriverException.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    db.delete(row); db.commit()
    return {"ok": True}


# ───── R11: per-tenant known charge-type whitelist. Confirming a new type
# (from a R11_UNRECOGNIZED_CHARGE_TYPE alert) adds it here, so it's
# recognized from then on — shrinking future noise automatically. ─────
class ChargeWhitelistIn(BaseModel):
    section_type: str   # deductions | other_pay
    charge_label: str

@router.get("/charge-whitelist")
def list_charge_whitelist(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.CompanyChargeTypeWhitelist).filter(mp.CompanyChargeTypeWhitelist.tenant_id == _tenant_of(user)).order_by(mp.CompanyChargeTypeWhitelist.section_type, mp.CompanyChargeTypeWhitelist.charge_label).all()
    return [{"id": r.id, "sectionType": r.section_type, "chargeLabel": r.charge_label, "approvedBy": r.approved_by} for r in rows]

@router.post("/charge-whitelist")
def add_charge_whitelist(body: ChargeWhitelistIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    if body.section_type not in ("deductions", "other_pay", "balances"):
        raise HTTPException(400, "section_type must be deductions, other_pay, or balances")
    label = body.charge_label.strip().lower()
    exists = db.query(mp.CompanyChargeTypeWhitelist).filter(
        mp.CompanyChargeTypeWhitelist.tenant_id == _tenant_of(user),
        mp.CompanyChargeTypeWhitelist.section_type == body.section_type,
        mp.CompanyChargeTypeWhitelist.charge_label == label,
    ).first()
    if exists:
        return {"ok": True, "id": exists.id}
    row = mp.CompanyChargeTypeWhitelist(tenant_id=_tenant_of(user), section_type=body.section_type, charge_label=label, approved_by=user.id)
    db.add(row); db.commit(); db.refresh(row)
    auth.log_audit(db, _tenant_of(user), user.id, "POLICY", f"Approved charge type '{label}' ({body.section_type})")
    db.commit()
    return {"ok": True, "id": row.id}

@router.delete("/charge-whitelist/{row_id}")
def delete_charge_whitelist(row_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.CompanyChargeTypeWhitelist).filter(mp.CompanyChargeTypeWhitelist.id == row_id, mp.CompanyChargeTypeWhitelist.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    db.delete(row); db.commit()
    return {"ok": True}


# ───── Audit alerts (Rule 12) — created later by the Universal Audit Engine (Phase 3);
# this is the human-review surface: list + resolve, never auto-close. ─────
#
# Knowledge Base §5.6 Finding Resolution Workflow (maker-checker): a finding
# is RESOLVED only via propose-resolution (one person) -> approve-resolution
# (a DIFFERENT authorized person). The single-step PATCH below can no longer
# set RESOLVED directly — that would be exactly the kind of bypass §5.6
# exists to prevent, even for a COMPANY_ADMIN acting alone. It still allows
# EXPLAINED, a lighter-weight single-step annotation that does not close the
# finding (the finding stays open for governance purposes; EXPLAINED is a
# note, not a resolution).
class AlertResolveIn(BaseModel):
    status: str                  # EXPLAINED only — see note above
    accountant_response: str = Field(max_length=4000)

@router.get("/alerts")
def list_alerts(status: str | None = None, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = db.query(mp.AuditAlert).filter(mp.AuditAlert.tenant_id == _tenant_of(user))
    if status: q = q.filter(mp.AuditAlert.status == status.upper())
    rows = q.order_by(mp.AuditAlert.created_at.desc()).limit(500).all()
    return [_alert_out(r) for r in rows]

@router.get("/alerts/{alert_id}/log")
def alert_resolution_log(alert_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """§5.6/§5.7 transparency: the full, append-only propose/approve/reject
    trail for one finding — who proposed what, who approved or rejected it
    and why. Read-only; nothing here can ever be edited."""
    alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not alert: raise HTTPException(404, "Not found")
    rows = db.query(mp.AlertResolutionLog).filter(
        mp.AlertResolutionLog.tenant_id == _tenant_of(user), mp.AlertResolutionLog.alert_id == alert_id,
    ).order_by(mp.AlertResolutionLog.at.asc()).all()
    return [{"id": r.id, "action": r.action, "actorId": r.actor_id, "note": r.note,
             "at": r.at.isoformat() if r.at else None} for r in rows]

@router.patch("/alerts/{alert_id}")
def resolve_alert(alert_id: int, body: AlertResolveIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    if body.status != "EXPLAINED":
        raise HTTPException(
            400,
            "Direct resolution is no longer allowed. A finding can only be closed (RESOLVED) through "
            "POST /alerts/{id}/propose-resolution followed by a DIFFERENT authorized person calling "
            "POST /alerts/{id}/approve-resolution (maker-checker, Knowledge Base §5.6). "
            "This endpoint now only accepts status=EXPLAINED (a note, not a closure).",
        )
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    row.status = body.status
    row.accountant_response = body.accountant_response
    row.resolved_by = user.id
    row.resolved_at = datetime.utcnow()
    db.commit()
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} marked {body.status}")
    db.commit()
    return _alert_out(row)


# ───── §5.6 Finding Resolution Workflow — propose / approve / reject ─────
class ProposeResolutionIn(BaseModel):
    proposed_resolution: str = Field(max_length=4000)
    evidence_ids: list[int] = Field(default_factory=list, max_length=50)
    # §5.13: set when approving this resolution still leaves real money to
    # move — the finding then parks in APPROVED_AWAITING_PAYMENT instead of
    # going straight to RESOLVED.
    requires_payment: bool = False

@router.post("/alerts/{alert_id}/propose-resolution")
def propose_resolution(alert_id: int, body: ProposeResolutionIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if row.status not in ("OPEN", "EXPLAINED"):   # EXPLAINED is only a note — the finding is still open and must be resolvable
        raise HTTPException(400, f"Only an OPEN finding can be proposed for resolution (current status: {row.status})")
    if not body.proposed_resolution.strip():
        raise HTTPException(400, "proposed_resolution is required")
    if body.evidence_ids:
        n = db.query(mp.EvidenceDocument).filter(
            mp.EvidenceDocument.tenant_id == _tenant_of(user), mp.EvidenceDocument.id.in_(body.evidence_ids),
        ).count()
        if n != len(set(body.evidence_ids)):
            raise HTTPException(400, "One or more evidence_ids do not exist in this tenant")
    row.status = "PENDING_RESOLUTION"
    row.proposed_resolution = body.proposed_resolution
    row.proposed_by = user.id
    row.proposed_at = datetime.utcnow()
    row.proposed_evidence_ids = body.evidence_ids
    row.requires_payment = bool(body.requires_payment)
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="PROPOSE",
                                  actor_id=user.id, note=body.proposed_resolution))
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Resolution proposed for alert #{alert_id}")
    db.commit()
    db.refresh(row)
    return _alert_out(row)

@router.post("/alerts/{alert_id}/approve-resolution")
def approve_resolution(alert_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if row.status != "PENDING_RESOLUTION":
        raise HTTPException(400, f"No pending resolution to approve (current status: {row.status})")
    if row.proposed_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this resolution cannot also approve it. "
                                  "A different authorized person must review and approve.")
    row.accountant_response = row.proposed_resolution
    row.approved_at = datetime.utcnow()
    if row.requires_payment:
        # §5.13: approved, but the money hasn't moved yet — a distinct 4th
        # state, aged from approved_at, closed only by a human confirming
        # real payment (confirm-payment below), never automatically.
        row.status = "APPROVED_AWAITING_PAYMENT"
    else:
        row.status = "RESOLVED"
        row.resolved_by = user.id
        row.resolved_at = row.approved_at
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="APPROVE", actor_id=user.id))
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} resolution approved (proposed by user #{row.proposed_by})")
    db.commit()
    db.refresh(row)
    return _alert_out(row)

class RejectResolutionIn(BaseModel):
    reason: str = Field(max_length=2000)

@router.post("/alerts/{alert_id}/reject-resolution")
def reject_resolution(alert_id: int, body: RejectResolutionIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if row.status != "PENDING_RESOLUTION":
        raise HTTPException(400, f"No pending resolution to reject (current status: {row.status})")
    if not body.reason.strip():
        raise HTTPException(400, "A reason is required to reject a proposed resolution")
    if row.proposed_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this resolution cannot also reject it. "
                                  "A different authorized person must review it.")
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="REJECT", actor_id=user.id, note=body.reason))
    row.status = "OPEN"
    row.proposed_resolution = None
    row.proposed_by = None
    row.proposed_at = None
    row.proposed_evidence_ids = None
    row.requires_payment = False
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} resolution rejected: {body.reason}")
    db.commit()
    db.refresh(row)
    return _alert_out(row)


# ───── "Needs your attention" feed for the bell ─────
# Derived live from the real records every time (no stored notifications to go stale or be
# missed): an item disappears the moment the underlying work is handled. Counts only items the
# CURRENT user can act on — never their own proposals (maker != checker) — and reveals nothing
# beyond their own tenant.
_OVERDUE_DAYS = 7

@router.get("/attention")
def attention(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    tid = _tenant_of(user)
    items = []
    def add(kind, title, message, count, route, level="info"):
        if count:
            items.append({"kind": kind, "title": title, "message": message, "count": int(count), "route": route, "level": level})
    if user.role in ("COMPANY_ADMIN", "SUPER_ADMIN"):
        A, S, R = mp.AuditAlert, mp.SettlementDecision, mp.AllocationReversal
        add("REVIEW_FINDINGS", "Resolutions waiting for your review", "Proposed by someone else — you can approve or reject.",
            db.query(A).filter(A.tenant_id == tid, A.status == "PENDING_RESOLUTION", A.proposed_by != user.id).count(), "findings", "warning")
        add("REVIEW_SEVERITY", "Severity downgrades waiting for review", "Someone proposed lowering a finding's severity.",
            db.query(A).filter(A.tenant_id == tid, A.pending_severity_downgrade_to.isnot(None), A.pending_severity_downgrade_by != user.id).count(), "findings", "warning")
        add("REVIEW_SETTLEMENTS", "Settlement decisions waiting for review", "Refund / write-off / adjustment proposed by someone else.",
            db.query(S).filter(S.tenant_id == tid, S.status == "PENDING", S.proposed_by != user.id).count(), "registry", "warning")
        add("REVIEW_REVERSALS", "Payment reversals waiting for review", "A recorded payment was proposed to be reversed.",
            db.query(R).filter(R.tenant_id == tid, R.status == "PENDING", R.proposed_by != user.id).count(), "findings", "warning")
        add("REVIEW_ALLOC_VOIDS", "Allocation voids waiting for review", "A split allocation was proposed to be voided.",
            db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.tenant_id == tid, mp.EvidenceAllocation.status == "VOID_PENDING",
                                                   mp.EvidenceAllocation.void_proposed_by != user.id).count(), "findings", "warning")
        add("OFFBOARDING", "Offboarding: pending work from people who left", "Nothing was decided automatically — please review.",
            db.query(mp.OffboardingAlert).filter(mp.OffboardingAlert.tenant_id == tid, mp.OffboardingAlert.status == "OPEN").count(), "findings", "critical")
        cutoff = datetime.utcnow() - timedelta(days=_OVERDUE_DAYS)
        add("PAYMENT_OVERDUE", f"Approved but unpaid for over {_OVERDUE_DAYS} days", "Waiting for the payment to actually happen.",
            db.query(A).filter(A.tenant_id == tid, A.status == "APPROVED_AWAITING_PAYMENT", A.approved_at.isnot(None), A.approved_at < cutoff).count(), "findings", "critical")
        add("PENDING_DRIVERS", "New drivers waiting for confirmation", "Seen on a statement but not yet confirmed.",
            db.query(mp.DriverRegistry).filter(mp.DriverRegistry.tenant_id == tid, mp.DriverRegistry.status == "PENDING").count(), "registry", "info")
        add("OPEN_CRITICAL", "Open CRITICAL findings", "Highest-priority findings that are still open.",
            db.query(A).filter(A.tenant_id == tid, A.status == "OPEN", A.severity == "CRITICAL").count(), "findings", "critical")
    # for everyone: their own proposals still waiting on someone else
    mine = (db.query(mp.AuditAlert).filter(mp.AuditAlert.tenant_id == tid, mp.AuditAlert.status == "PENDING_RESOLUTION", mp.AuditAlert.proposed_by == user.id).count()
            + db.query(mp.SettlementDecision).filter(mp.SettlementDecision.tenant_id == tid, mp.SettlementDecision.status == "PENDING", mp.SettlementDecision.proposed_by == user.id).count())
    add("MY_WAITING", "Your proposals waiting for a reviewer", "Another admin has to review them.", mine, "findings", "info")
    return {"items": items, "total": sum(i["count"] for i in items)}


# ───── §5.11 Offboarding — a departed maker's pending work is never auto-decided ─────
def _inactive_user_ids(db, tenant_id):
    return {u.id: u for u in db.query(models.User).filter(models.User.tenant_id == tenant_id, models.User.is_active == False).all()}  # noqa: E712


class ReturnOpenIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


@router.get("/offboarding")
def offboarding_overview(user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    """Open Offboarding Alerts plus the pending items whose maker is no longer active.
    Only an admin sees it; it never changes anything."""
    tid = _tenant_of(user)
    gone = _inactive_user_ids(db, tid)
    alerts = db.query(mp.OffboardingAlert).filter(mp.OffboardingAlert.tenant_id == tid).order_by(mp.OffboardingAlert.id.desc()).limit(100).all()
    findings = []
    if gone:
        findings = db.query(mp.AuditAlert).filter(
            mp.AuditAlert.tenant_id == tid, mp.AuditAlert.status == "PENDING_RESOLUTION",
            mp.AuditAlert.proposed_by.in_(list(gone))).order_by(mp.AuditAlert.id.desc()).limit(200).all()
    sett = []
    if gone:
        sett = db.query(mp.SettlementDecision).filter(
            mp.SettlementDecision.tenant_id == tid, mp.SettlementDecision.status == "PENDING",
            mp.SettlementDecision.proposed_by.in_(list(gone))).order_by(mp.SettlementDecision.id.desc()).limit(200).all()
    return {
        "alerts": [{"id": a.id, "userId": a.user_id, "userName": a.user_name, "pendingFindings": a.pending_findings,
                    "pendingSettlements": a.pending_settlements, "status": a.status,
                    "createdAt": a.created_at.isoformat() if a.created_at else None,
                    "acknowledgedBy": a.acknowledged_by,
                    "acknowledgedAt": a.acknowledged_at.isoformat() if a.acknowledged_at else None} for a in alerts],
        "orphanedFindings": [{"id": f.id, "title": f.title, "severity": f.severity, "proposedBy": f.proposed_by,
                              "proposedByName": gone[f.proposed_by].name} for f in findings],
        "orphanedSettlements": [{"id": d.id, "driverId": d.driver_id, "decisionType": d.decision_type, "amount": d.amount,
                                 "proposedBy": d.proposed_by, "proposedByName": gone[d.proposed_by].name} for d in sett],
    }


@router.post("/offboarding/{alert_id}/acknowledge")
def offboarding_acknowledge(alert_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    a = db.query(mp.OffboardingAlert).filter(mp.OffboardingAlert.id == alert_id, mp.OffboardingAlert.tenant_id == _tenant_of(user)).first()
    if not a:
        raise HTTPException(404, "Not found")
    if a.status != "OPEN":
        return {"ok": True, "status": a.status}
    a.status = "ACKNOWLEDGED"
    a.acknowledged_by = user.id
    a.acknowledged_at = datetime.utcnow()
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Offboarding alert #{alert_id} acknowledged")
    db.commit()
    return {"ok": True, "status": "ACKNOWLEDGED"}


@router.post("/alerts/{alert_id}/return-to-open")
def return_orphaned_to_open(alert_id: int, body: ReturnOpenIn | None = None, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    """§5.11 default when the evidence is unclear and the departed maker can't be asked:
    send the finding back to OPEN for a fresh review. Allowed ONLY when the proposer is
    no longer active — a live maker's proposal still needs the normal reject-with-reason."""
    tid = _tenant_of(user)
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == tid).first()
    if not row:
        raise HTTPException(404, "Not found")
    if row.status != "PENDING_RESOLUTION":
        raise HTTPException(400, f"Nothing pending on this finding (status: {row.status})")
    maker = db.query(models.User).filter(models.User.id == row.proposed_by, models.User.tenant_id == tid).first() if row.proposed_by else None
    if maker is not None and maker.is_active:
        raise HTTPException(409, "The person who proposed this is still active — use Reject with a reason instead")
    if row.proposed_by == user.id:
        raise HTTPException(403, "You proposed this resolution — a different admin must review it")
    n = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == row.id, mp.AuditAlert.status == "PENDING_RESOLUTION").update(
        {"status": "OPEN", "proposed_resolution": None, "proposed_by": None, "proposed_at": None,
         "proposed_evidence_ids": None, "requires_payment": False}, synchronize_session=False)
    if n != 1:
        db.rollback()
        raise HTTPException(409, "Already handled by someone else")
    note = "Returned to OPEN — the proposer left (offboarding)." + ((" " + body.note.strip()) if body and body.note and body.note.strip() else "")
    db.add(mp.AlertResolutionLog(tenant_id=tid, alert_id=alert_id, action="RETURNED_OPEN_OFFBOARDING", actor_id=user.id, note=note))
    auth.log_audit(db, tid, user.id, "AUDIT_ALERT", f"Alert #{alert_id} returned to OPEN (proposer offboarded)")
    db.commit()
    db.refresh(row)
    return _alert_out(row)


# ───── §5.7 Audit Finding Priority — free upgrade, governed downgrade ─────
_SEVERITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}

class SeverityChangeIn(BaseModel):
    new_severity: str = Field(max_length=20)
    reason: str | None = Field(default=None, max_length=2000)

@router.post("/alerts/{alert_id}/severity")
def change_severity(alert_id: int, body: SeverityChangeIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    new_sev = body.new_severity.upper()
    if new_sev not in _SEVERITY_RANK:
        raise HTTPException(400, "new_severity must be one of LOW, MEDIUM, HIGH, CRITICAL")
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if _SEVERITY_RANK[new_sev] >= _SEVERITY_RANK[row.severity]:
        # Upgrade (or same rank): free, immediate, no reason required (§5.7).
        old = row.severity
        row.severity = new_sev
        db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="SEVERITY_UPGRADE",
                                      actor_id=user.id, note=f"{old} -> {new_sev}"))
        auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} severity raised {old} -> {new_sev}")
        db.commit()
        db.refresh(row)
        return _alert_out(row)
    # Downgrade: requires a reason AND a second, different person's approval — does NOT change severity yet.
    if not body.reason or not body.reason.strip():
        raise HTTPException(400, "A reason is required to lower a finding's severity")
    row.pending_severity_downgrade_to = new_sev
    row.pending_severity_downgrade_reason = body.reason
    row.pending_severity_downgrade_by = user.id
    row.pending_severity_downgrade_at = datetime.utcnow()
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="SEVERITY_DOWNGRADE_PROPOSE",
                                  actor_id=user.id, note=f"{row.severity} -> {new_sev}: {body.reason}"))
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} severity downgrade proposed: {row.severity} -> {new_sev}")
    db.commit()
    db.refresh(row)
    return _alert_out(row)

@router.post("/alerts/{alert_id}/approve-severity-downgrade")
def approve_severity_downgrade(alert_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if not row.pending_severity_downgrade_to:
        raise HTTPException(400, "No pending severity downgrade on this alert")
    if row.pending_severity_downgrade_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this downgrade cannot also approve it.")
    old = row.severity
    row.severity = row.pending_severity_downgrade_to
    note = f"{old} -> {row.severity}"
    row.pending_severity_downgrade_to = None
    row.pending_severity_downgrade_reason = None
    row.pending_severity_downgrade_by = None
    row.pending_severity_downgrade_at = None
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="SEVERITY_DOWNGRADE_APPROVE", actor_id=user.id, note=note))
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} severity downgrade approved: {note}")
    db.commit()
    db.refresh(row)
    return _alert_out(row)

@router.post("/alerts/{alert_id}/reject-severity-downgrade")
def reject_severity_downgrade(alert_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not row: raise HTTPException(404, "Not found")
    if not row.pending_severity_downgrade_to:
        raise HTTPException(400, "No pending severity downgrade on this alert")
    if row.pending_severity_downgrade_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this downgrade cannot also reject it.")
    db.add(mp.AlertResolutionLog(tenant_id=_tenant_of(user), alert_id=alert_id, action="SEVERITY_DOWNGRADE_REJECT", actor_id=user.id,
                                  note=f"proposed {row.pending_severity_downgrade_to}"))
    row.pending_severity_downgrade_to = None
    row.pending_severity_downgrade_reason = None
    row.pending_severity_downgrade_by = None
    row.pending_severity_downgrade_at = None
    auth.log_audit(db, _tenant_of(user), user.id, "AUDIT_ALERT", f"Alert #{alert_id} severity downgrade rejected")
    db.commit()
    db.refresh(row)
    return _alert_out(row)


# ───── §5.13/§5.14 payment tracking on a finding ─────
_PAY_EPS = 0.005
_MAX_PAYMENT = 1_000_000_000.0

class FindingPaymentIn(BaseModel):
    amount: float
    note: str | None = Field(default=None, max_length=1000)

def _payment_totals(db, tenant_id: str, alert: "mp.AuditAlert") -> dict:
    rows = db.query(mp.FindingPayment).filter(
        mp.FindingPayment.tenant_id == tenant_id, mp.FindingPayment.alert_id == alert.id,
    ).order_by(mp.FindingPayment.id.asc()).all()
    due = round(abs(alert.delta), 2) if alert.delta is not None else None
    revs = db.query(mp.AllocationReversal).filter(
        mp.AllocationReversal.tenant_id == tenant_id, mp.AllocationReversal.alert_id == alert.id).all()
    reversed_ids = {r.payment_id for r in revs if r.status == "APPROVED"}
    pending_ids = {r.payment_id for r in revs if r.status == "PENDING"}
    paid = round(sum(r.amount for r in rows if r.id not in reversed_ids), 2)   # §5.9: a reversed payment no longer counts
    return {
        "due": due, "paidSoFar": paid,
        "remaining": round(max(0.0, due - paid), 2) if due is not None else None,
        "overpaid": round(max(0.0, paid - due), 2) if due is not None else 0.0,
        "payments": [{"id": r.id, "amount": r.amount, "recordedBy": r.recorded_by, "note": r.note,
                      "reversed": r.id in reversed_ids, "reversalPending": r.id in pending_ids,
                      "recordedAt": r.recorded_at.isoformat() if r.recorded_at else None} for r in rows],
    }

@router.get("/alerts/{alert_id}/payments")
def list_finding_payments(alert_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
    if not alert: raise HTTPException(404, "Not found")
    return _payment_totals(db, _tenant_of(user), alert)

@router.post("/alerts/{alert_id}/payments")
def record_finding_payment(alert_id: int, body: FindingPaymentIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    """§5.14: each partial payment is its own, individually confirmed ledger
    row. Totals are derived, never typed in. Paying more than is owed
    immediately opens a separate OVERPAYMENT finding — nothing is ever
    clawed back automatically."""
    tid = _tenant_of(user)
    if not math.isfinite(body.amount) or body.amount <= 0 or body.amount > _MAX_PAYMENT:
        raise HTTPException(400, "amount must be a positive, finite number")
    alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == tid).first()
    if not alert: raise HTTPException(404, "Not found")
    if alert.rule_code == "OVERPAYMENT":
        raise HTTPException(400, "Record payments against the original finding, not its OVERPAYMENT finding")
    if alert.delta is None:
        raise HTTPException(400, "This finding has no monetary amount to pay against")
    if alert.status == "RESOLVED":
        raise HTTPException(400, "This finding is already RESOLVED")
    db.add(mp.FindingPayment(tenant_id=tid, alert_id=alert_id, amount=round(body.amount, 2),
                              recorded_by=user.id, note=body.note))
    db.flush()
    totals = _payment_totals(db, tid, alert)
    overpay_id = None
    if totals["overpaid"] > _PAY_EPS:
        # One OPEN OVERPAYMENT finding per source finding, kept in step with the real total.
        existing = None
        for a in db.query(mp.AuditAlert).filter(
                mp.AuditAlert.tenant_id == tid, mp.AuditAlert.rule_code == "OVERPAYMENT",
                mp.AuditAlert.statement_id == alert.statement_id, mp.AuditAlert.status == "OPEN").all():
            if any(isinstance(r, dict) and r.get("alert") == alert.id for r in (a.source_refs or [])):
                existing = a
                break
        if existing:
            existing.actual_value = totals["overpaid"]
            existing.delta = totals["overpaid"]
            overpay = existing
        else:
            overpay = mp.AuditAlert(
                tenant_id=tid, statement_id=alert.statement_id, driver_id=alert.driver_id, period=alert.period,
                rule_code="OVERPAYMENT", severity="HIGH", status="OPEN",
                title=f"Overpayment on finding #{alert.id}: {totals['overpaid']:.2f} more than owed",
                description=(f"Payments recorded against finding #{alert.id} total {totals['paidSoFar']:.2f}, "
                             f"but only {totals['due']:.2f} was owed. Nothing is reclaimed automatically — "
                             f"a decision is needed on how to handle the excess."),
                expected_value=0.0, actual_value=totals["overpaid"], delta=totals["overpaid"],
                source_refs=[{"document": alert.statement_id, "location": "payments"}, {"alert": alert.id}],
            )
            db.add(overpay)
        db.flush()
        overpay_id = overpay.id
    auth.log_audit(db, tid, user.id, "AUDIT_ALERT", f"Payment {body.amount:.2f} recorded on alert #{alert_id}")
    db.commit()
    totals["overpaymentAlertId"] = overpay_id
    return totals

# ───── §5.9 Allocation Reversal (maker-checker) ─────
class ReversalProposeIn(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)

class ReversalDecideIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)

def _rev_out(r):
    return {"id": r.id, "paymentId": r.payment_id, "alertId": r.alert_id, "amount": r.amount, "reason": r.reason,
            "status": r.status, "proposedBy": r.proposed_by,
            "proposedAt": r.proposed_at.isoformat() if r.proposed_at else None,
            "decidedBy": r.decided_by, "decidedAt": r.decided_at.isoformat() if r.decided_at else None,
            "decisionNote": r.decision_note}

@router.get("/reversals")
def list_reversals(alert_id: int | None = None, status: str | None = None,
                   user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = db.query(mp.AllocationReversal).filter(mp.AllocationReversal.tenant_id == _tenant_of(user))
    if alert_id is not None:
        q = q.filter(mp.AllocationReversal.alert_id == alert_id)
    if status:
        q = q.filter(mp.AllocationReversal.status == status)
    return [_rev_out(r) for r in q.order_by(mp.AllocationReversal.id.desc()).limit(500).all()]

@router.post("/payments/{payment_id}/propose-reversal")
def propose_reversal(payment_id: int, body: ReversalProposeIn, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    tid = _tenant_of(user)
    pay = db.query(mp.FindingPayment).filter(mp.FindingPayment.id == payment_id, mp.FindingPayment.tenant_id == tid).first()
    if not pay:
        raise HTTPException(404, "Not found")
    alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == pay.alert_id, mp.AuditAlert.tenant_id == tid).first()
    if not alert:
        raise HTTPException(404, "Not found")
    if alert.status == "RESOLVED":
        raise HTTPException(400, "This finding is already RESOLVED — a closed finding is not reopened by a reversal")
    live = db.query(mp.AllocationReversal).filter(
        mp.AllocationReversal.tenant_id == tid, mp.AllocationReversal.payment_id == payment_id,
        mp.AllocationReversal.status.in_(["PENDING", "APPROVED"])).first()
    if live:
        raise HTTPException(409, f"This payment already has a {live.status.lower()} reversal (#{live.id})")
    row = mp.AllocationReversal(tenant_id=tid, payment_id=payment_id, alert_id=alert.id, amount=pay.amount,
                                reason=body.reason.strip(), status="PENDING", proposed_by=user.id)
    db.add(row)
    auth.log_audit(db, tid, user.id, "AUDIT_ALERT", f"Reversal of payment #{payment_id} ({pay.amount:.2f}) proposed on alert #{alert.id}")
    db.commit()
    db.refresh(row)
    return _rev_out(row)

def _decide_reversal(reversal_id: int, to_status: str, note, user, db):
    tid = _tenant_of(user)
    rv = db.query(mp.AllocationReversal).filter(mp.AllocationReversal.id == reversal_id, mp.AllocationReversal.tenant_id == tid).first()
    if not rv:
        raise HTTPException(404, "Not found")
    if rv.status != "PENDING":
        raise HTTPException(409, f"Already {rv.status} — a reversal decision is final")
    if rv.proposed_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this reversal cannot also decide it.")
    if to_status == "REJECTED" and not (note or "").strip():
        raise HTTPException(400, "A reason is required to reject")
    alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == rv.alert_id, mp.AuditAlert.tenant_id == tid).first()
    overpay = None
    before = after = 0.0
    if to_status == "APPROVED":
        if alert is None or alert.status == "RESOLVED":
            raise HTTPException(409, "The finding is already RESOLVED — this reversal can no longer be applied")
        before = _payment_totals(db, tid, alert)["overpaid"]
        for a in db.query(mp.AuditAlert).filter(
                mp.AuditAlert.tenant_id == tid, mp.AuditAlert.rule_code == "OVERPAYMENT",
                mp.AuditAlert.statement_id == alert.statement_id).all():
            if any(isinstance(r, dict) and r.get("alert") == alert.id for r in (a.source_refs or [])):
                overpay = a if (overpay is None or a.status == "OPEN") else overpay
    n = db.query(mp.AllocationReversal).filter(mp.AllocationReversal.id == rv.id, mp.AllocationReversal.status == "PENDING").update(
        {"status": to_status, "decided_by": user.id, "decided_at": datetime.utcnow(), "decision_note": (note or "").strip() or None},
        synchronize_session=False)
    if n != 1:
        db.rollback()
        raise HTTPException(409, "Already decided by someone else")
    if to_status == "APPROVED":
        db.expire_all()
        alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == rv.alert_id).first()
        after = _payment_totals(db, tid, alert)["overpaid"]
        if abs(after - before) > _PAY_EPS and overpay is not None:
            if overpay.status != "OPEN":
                db.rollback()   # undoes the status change too — the pool and the payment can never drift apart
                raise HTTPException(409, "The linked OVERPAYMENT finding is already under review or closed — return it to Open first, then approve this reversal")
            if after <= _PAY_EPS:
                overpay.status = "RESOLVED"
                overpay.resolved_by = user.id
                overpay.resolved_at = datetime.utcnow()
                overpay.accountant_response = f"Cleared by approved allocation reversal #{rv.id}"
                overpay.actual_value = 0.0
                overpay.delta = 0.0
                db.add(mp.AlertResolutionLog(tenant_id=tid, alert_id=overpay.id, action="APPROVE", actor_id=user.id,
                                              note=f"cleared by allocation reversal #{rv.id}"))
            else:
                overpay.actual_value = after
                overpay.delta = after
        db.add(mp.AlertResolutionLog(tenant_id=tid, alert_id=alert.id, action="ALLOCATION_REVERSED", actor_id=user.id,
                                      note=f"payment #{rv.payment_id} ({rv.amount:.2f}) reversed: {rv.reason}"))
    auth.log_audit(db, tid, user.id, "AUDIT_ALERT", f"Allocation reversal #{rv.id} {to_status}")
    db.commit()
    db.refresh(rv)
    return _rev_out(rv)

@router.post("/reversals/{reversal_id}/approve")
def approve_reversal(reversal_id: int, body: ReversalDecideIn | None = None, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    return _decide_reversal(reversal_id, "APPROVED", body.note if body else None, user, db)

@router.post("/reversals/{reversal_id}/reject")
def reject_reversal(reversal_id: int, body: ReversalDecideIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    return _decide_reversal(reversal_id, "REJECTED", body.note, user, db)


@router.post("/alerts/{alert_id}/confirm-payment")
def confirm_payment(alert_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    """§5.13: only a human confirming the real payment moves a finding from
    APPROVED_AWAITING_PAYMENT to RESOLVED — never automatic. If partial
    payments were recorded and some amount is still outstanding, it stays put."""
    tid = _tenant_of(user)
    row = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == alert_id, mp.AuditAlert.tenant_id == tid).first()
    if not row: raise HTTPException(404, "Not found")
    if row.status != "APPROVED_AWAITING_PAYMENT":
        raise HTTPException(400, f"Only an APPROVED_AWAITING_PAYMENT finding can be confirmed (current status: {row.status})")
    totals = _payment_totals(db, tid, row)
    if any(not p["reversed"] for p in totals["payments"]) and totals["remaining"] is not None and totals["remaining"] > _PAY_EPS:
        raise HTTPException(400, f"Partial payment only — {totals['remaining']:.2f} still outstanding")
    row.status = "RESOLVED"
    row.resolved_by = user.id
    row.resolved_at = datetime.utcnow()
    row.payment_confirmed_by = user.id
    row.payment_confirmed_at = row.resolved_at
    db.add(mp.AlertResolutionLog(tenant_id=tid, alert_id=alert_id, action="PAYMENT_CONFIRMED", actor_id=user.id,
                                  note=f"paid {totals['paidSoFar']:.2f}"))
    auth.log_audit(db, tid, user.id, "AUDIT_ALERT", f"Alert #{alert_id} payment confirmed, resolved")
    db.commit()
    db.refresh(row)
    return _alert_out(row)


def _alert_out(r):
    return {"id": r.id, "statementId": r.statement_id, "driverId": r.driver_id, "period": r.period, "ruleCode": r.rule_code,
            "title": r.title, "description": r.description, "expectedValue": r.expected_value, "actualValue": r.actual_value,
            "delta": r.delta, "sourceRefs": r.source_refs, "severity": r.severity, "status": r.status,
            "accountantResponse": r.accountant_response, "resolvedBy": r.resolved_by,
            "createdAt": r.created_at.isoformat() if r.created_at else None,
            "resolvedAt": r.resolved_at.isoformat() if r.resolved_at else None,
            "proposedResolution": r.proposed_resolution, "proposedBy": r.proposed_by,
            "proposedAt": r.proposed_at.isoformat() if r.proposed_at else None,
            "proposedEvidenceIds": r.proposed_evidence_ids,
            "pendingSeverityDowngradeTo": r.pending_severity_downgrade_to,
            "pendingSeverityDowngradeReason": r.pending_severity_downgrade_reason,
            "pendingSeverityDowngradeBy": r.pending_severity_downgrade_by,
            "requiresPayment": bool(r.requires_payment),
            "approvedAt": r.approved_at.isoformat() if r.approved_at else None,
            "awaitingPaymentDays": ((datetime.utcnow() - r.approved_at).days
                                    if r.status == "APPROVED_AWAITING_PAYMENT" and r.approved_at else None),
            "paymentConfirmedBy": r.payment_confirmed_by,
            "paymentConfirmedAt": r.payment_confirmed_at.isoformat() if r.payment_confirmed_at else None}
