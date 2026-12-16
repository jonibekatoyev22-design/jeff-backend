# ───── Weekly payroll roster import (admin) + read ─────
# Upload the company's own "Payroll Summary" .xlsx for one week and carrier. The sheet is parsed
# server-side; only the parsed rows are stored (not the file). Importing a corrected sheet for the
# same carrier + week creates the next REVISION — older revisions are never edited or deleted.
# An identical file already imported is refused (409). The audit engine reads the latest revision.
import hashlib
from datetime import date, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth, roster as rs
from app.database import get_db

router = APIRouter(prefix="/api/roster", tags=["roster"])


def _week_out(w: mp.RosterWeek, n_rows: int | None = None) -> dict:
    return {"id": w.id, "carrier": w.carrier, "weekStart": w.week_start.isoformat(), "weekEnd": w.week_end.isoformat(),
            "revision": w.revision, "sheetName": w.sheet_name, "importedBy": w.imported_by,
            "importedAt": w.imported_at.isoformat() if w.imported_at else None,
            "warnings": w.warnings or [], "rowCount": n_rows}


@router.post("/import")
async def import_roster(file: UploadFile = File(...), carrier: str = Form(..., max_length=40), week_start: str = Form(...),
                        sheet_name: str | None = Form(None, max_length=80),
                        user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    carrier = " ".join(carrier.split())
    if not carrier:
        raise HTTPException(400, "carrier is required")
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        raise HTTPException(400, "week_start must be a date like 2026-11-23")
    if not (date(2000, 1, 1) <= ws <= date(2100, 1, 1)):
        raise HTTPException(400, "week_start is out of range")
    content = await file.read(rs.MAX_XLSX_BYTES + 1)
    if not content:
        raise HTTPException(400, "Uploaded file is empty")
    try:
        sheet, rows, warnings = rs.parse_roster_xlsx(content, ws, sheet_name)
    except rs.RosterError as e:
        raise HTTPException(400, str(e))
    digest = hashlib.sha256(content + sheet.encode() + carrier.lower().encode()).hexdigest()
    dup = db.query(mp.RosterWeek).filter(mp.RosterWeek.tenant_id == user.tenant_id, mp.RosterWeek.source_sha256 == digest,
                                         mp.RosterWeek.week_start == ws).first()
    if dup:
        raise HTTPException(409, {"message": "This exact sheet was already imported for that carrier and week.", "existingRosterId": dup.id})
    rev = (db.query(func.max(mp.RosterWeek.revision)).filter(
        mp.RosterWeek.tenant_id == user.tenant_id, mp.RosterWeek.carrier == carrier, mp.RosterWeek.week_start == ws).scalar() or 0) + 1
    w = mp.RosterWeek(tenant_id=user.tenant_id, carrier=carrier, week_start=ws, week_end=ws + timedelta(days=6), revision=rev,
                      sheet_name=sheet[:80], source_sha256=digest, imported_by=user.id, warnings=warnings)
    db.add(w)
    db.flush()
    for r in rows:
        db.add(mp.RosterRow(tenant_id=user.tenant_id, roster_id=w.id, **r))
    auth.log_audit(db, user.tenant_id, user.id, "ROSTER", f"Roster imported: {carrier} week {ws} rev {rev} ({len(rows)} rows)")
    db.commit()
    db.refresh(w)
    return _week_out(w, len(rows))


@router.get("")
def list_weeks(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    ws = db.query(mp.RosterWeek).filter(mp.RosterWeek.tenant_id == user.tenant_id).order_by(
        mp.RosterWeek.week_start.desc(), mp.RosterWeek.id.desc()).limit(300).all()
    counts = dict(db.query(mp.RosterRow.roster_id, func.count(mp.RosterRow.id)).filter(
        mp.RosterRow.tenant_id == user.tenant_id).group_by(mp.RosterRow.roster_id).all())
    return [_week_out(w, counts.get(w.id, 0)) for w in ws]


@router.get("/{roster_id}")
def get_week(roster_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    w = db.query(mp.RosterWeek).filter(mp.RosterWeek.id == roster_id, mp.RosterWeek.tenant_id == user.tenant_id).first()
    if not w:
        raise HTTPException(404, "Not found")
    rows = db.query(mp.RosterRow).filter(mp.RosterRow.roster_id == w.id, mp.RosterRow.tenant_id == user.tenant_id).order_by(mp.RosterRow.row_no).all()
    out = _week_out(w, len(rows))
    out["rows"] = [{"rowNo": r.row_no, "driver": r.driver_name, "unit": r.unit, "teamSolo": r.team_solo, "rate": r.rate_raw,
                    "cpm": r.cpm, "weeklyPayment": r.weekly_payment, "note": r.note_raw, "noteKind": r.note_kind,
                    "noteDate": r.note_date.isoformat() if r.note_date else None, "odoStart": r.odo_start, "odoEnd": r.odo_end,
                    "resultMiles": r.result_miles, "perMileCharge": r.per_mile_charge} for r in rows]
    return out
