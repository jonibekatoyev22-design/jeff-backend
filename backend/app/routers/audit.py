"""Phase 3 — triggers the Universal Audit Engine directly against sections
that are already stored (e.g. re-run after an admin edits a Policy row,
without re-uploading the statement). The parse-sections endpoint in files.py
covers the "just finished parsing a new statement" path; this one covers
"re-check this statement under today's policy"."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth
from app.database import get_db
from app.audit_engine import run_audit_for_statement, generate_ai_notes_for_alerts, non_escrow_balance_rollup

router = APIRouter(prefix="/api/audit", tags=["audit"])


class RunAuditRequest(BaseModel):
    statement_id: str
    driver_id: str | None = None
    gross: float | None = None
    generate_ai_notes: bool = True


def _alert_out(a):
    return {
        "id": a.id, "statementId": a.statement_id, "driverId": a.driver_id, "period": a.period,
        "ruleCode": a.rule_code, "title": a.title, "description": a.description,
        "expectedValue": a.expected_value, "actualValue": a.actual_value, "delta": a.delta,
        "sourceRefs": a.source_refs, "severity": a.severity, "status": a.status, "aiNote": a.ai_note,
        "createdAt": a.created_at.isoformat() if a.created_at else None,
    }


@router.post("/run")
def run_audit(
    body: RunAuditRequest,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    alerts = run_audit_for_statement(db, user.tenant_id, body.statement_id, body.driver_id, body.gross)
    if body.generate_ai_notes:
        generate_ai_notes_for_alerts(db, alerts)
    return {
        "statementId": body.statement_id,
        "alertCount": len(alerts),
        "alerts": [_alert_out(a) for a in alerts],
    }


@router.get("/balance-rollup")
def balance_rollup(
    statement_ids: str | None = None,   # comma-separated; omitted = every statement on file for this tenant
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """R10's deliverable: a plain driver / total-non-escrow-balance roll-up —
    per the Knowledge Base §7.5, deliberately NOT a multi-sheet workbook with
    a pivoted summary tab. Scope narrowly (default: current period's
    statements) unless a wider comparison was explicitly asked for (§7.6)."""
    ids = [s.strip() for s in statement_ids.split(",")] if statement_ids else None
    rows = non_escrow_balance_rollup(db, user.tenant_id, ids)
    return {
        "rows": rows,
        "grandTotal": round(sum(r["totalNonEscrowBalance"] for r in rows), 2),
    }


_ESCROW_KEYWORDS = ("escrow",)


def _escrow_amount(section: mp.StatementRawSection) -> float | None:
    for row in (section.structured_json or {}).get("rows", []):
        text = (row.get("text") or "").lower()
        if row.get("amount") is not None and any(kw in text for kw in _ESCROW_KEYWORDS):
            return row["amount"]
    return None


@router.get("/driver-balances")
def driver_balances(
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """The actual "Driver Balances" page deliverable: per driver, the latest
    known Escrow balance (with its prior value, for a one-step trend) and the
    running non-escrow balance total (R10's rollup) — plus how many OPEN
    audit alerts currently flag that driver's balances (R6 escrow trend,
    R10 negative-sign), so an accountant sees at a glance who has an
    unexplained week-over-week change, without opening every statement.
    Every number here comes straight from StatementRawSection/AuditAlert —
    nothing is computed or estimated beyond what's already stored there."""
    sections = db.query(mp.StatementRawSection).filter(
        mp.StatementRawSection.tenant_id == user.tenant_id,
        mp.StatementRawSection.section_type == "balances",
    ).order_by(mp.StatementRawSection.created_at.desc()).all()

    by_driver: dict[str, list[mp.StatementRawSection]] = {}
    for s in sections:
        key = s.driver_id or s.statement_id
        by_driver.setdefault(key, []).append(s)  # already newest-first

    non_escrow_totals = {r["driverId"]: r["totalNonEscrowBalance"] for r in non_escrow_balance_rollup(db, user.tenant_id)}

    open_alert_counts: dict[str, int] = {}
    alert_rows = db.query(mp.AuditAlert).filter(
        mp.AuditAlert.tenant_id == user.tenant_id,
        mp.AuditAlert.status == "OPEN",
        mp.AuditAlert.rule_code.in_(["R6_ESCROW_TREND", "R10_NEGATIVE_BALANCE_SIGN"]),
    ).all()
    for a in alert_rows:
        key = a.driver_id or a.statement_id
        open_alert_counts[key] = open_alert_counts.get(key, 0) + 1

    out = []
    for driver_id, driver_sections in by_driver.items():
        latest = driver_sections[0]
        latest_escrow = _escrow_amount(latest)
        prior_escrow = None
        for s in driver_sections[1:]:
            e = _escrow_amount(s)
            if e is not None:
                prior_escrow = e
                break
        escrow_delta = round(latest_escrow - prior_escrow, 2) if latest_escrow is not None and prior_escrow is not None else None
        out.append({
            "driverId": driver_id,
            "latestStatementId": latest.statement_id,
            "escrowBalance": latest_escrow,
            "priorEscrowBalance": prior_escrow,
            "escrowDelta": escrow_delta,
            "nonEscrowBalanceTotal": non_escrow_totals.get(driver_id, 0),
            "openAlertCount": open_alert_counts.get(driver_id, 0),
        })
    out.sort(key=lambda r: (-r["openAlertCount"], r["driverId"]))
    return {"rows": out}
