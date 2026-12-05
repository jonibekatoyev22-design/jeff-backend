"""Phase 3 — triggers the Universal Audit Engine directly against sections
that are already stored (e.g. re-run after an admin edits a Policy row,
without re-uploading the statement). The parse-sections endpoint in files.py
covers the "just finished parsing a new statement" path; this one covers
"re-check this statement under today's policy"."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import models, auth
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
