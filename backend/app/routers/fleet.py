# ───── Weekly fleet-charges ledger import (admin) + read-only reconciliation ─────
import hashlib
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func
from sqlalchemy.orm import Session

from datetime import datetime

from app import models, models_policy as mp, auth, fleet as fl
from app.governance import normalize_name
from app.database import get_db

router = APIRouter(prefix="/api/fleet", tags=["fleet"])


def _out(b, n=None):
    return {"id": b.id, "weekStart": b.week_start.isoformat(), "weekEnd": b.week_end.isoformat(), "dtNumber": b.dt_number,
            "revision": b.revision, "sheetName": b.sheet_name, "importedBy": b.imported_by,
            "importedAt": b.imported_at.isoformat() if b.imported_at else None, "warnings": b.warnings or [], "rowCount": n}


def _get(db, user, bid):
    b = db.query(mp.FleetBatch).filter(mp.FleetBatch.id == bid, mp.FleetBatch.tenant_id == user.tenant_id).first()
    if not b:
        raise HTTPException(404, "Not found")
    return b


@router.post("/import")
async def import_fleet(file: UploadFile = File(...), week_start: str = Form(...), sheet_name: str | None = Form(None, max_length=80),
                       user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        raise HTTPException(400, "week_start must be a date like 2026-11-23")
    if not (date(2000, 1, 1) <= ws <= date(2100, 1, 1)):
        raise HTTPException(400, "week_start is out of range")
    content = await file.read(fl.MAX_XLSX_BYTES + 1)
    if not content:
        raise HTTPException(400, "Uploaded file is empty")
    try:
        sheet, dt_no, ws_, we, rows, warnings = fl.parse_fleet_xlsx(content, ws, sheet_name)
    except fl.RosterError as e:
        raise HTTPException(400, str(e))
    digest = hashlib.sha256(content + sheet.encode()).hexdigest()
    dup = db.query(mp.FleetBatch).filter(mp.FleetBatch.tenant_id == user.tenant_id, mp.FleetBatch.source_sha256 == digest,
                                         mp.FleetBatch.week_start == ws_).first()
    if dup:
        raise HTTPException(409, {"message": "This exact sheet was already imported for that week.", "existingBatchId": dup.id})
    rev = (db.query(func.max(mp.FleetBatch.revision)).filter(mp.FleetBatch.tenant_id == user.tenant_id,
                                                              mp.FleetBatch.week_start == ws_).scalar() or 0) + 1
    b = mp.FleetBatch(tenant_id=user.tenant_id, week_start=ws_, week_end=we, dt_number=dt_no, revision=rev, sheet_name=sheet[:80],
                      source_sha256=digest, imported_by=user.id, warnings=warnings)
    db.add(b)
    db.flush()
    for r in rows:
        db.add(mp.FleetRow(tenant_id=user.tenant_id, batch_id=b.id, **r))
    auth.log_audit(db, user.tenant_id, user.id, "FLEET", f"Fleet ledger imported: DT # {dt_no} week {ws_} rev {rev} ({len(rows)} rows)")
    db.commit()
    db.refresh(b)
    return _out(b, len(rows))


@router.get("")
def list_batches(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    bs = db.query(mp.FleetBatch).filter(mp.FleetBatch.tenant_id == user.tenant_id).order_by(
        mp.FleetBatch.week_start.desc(), mp.FleetBatch.id.desc()).limit(300).all()
    cnt = dict(db.query(mp.FleetRow.batch_id, func.count(mp.FleetRow.id)).filter(mp.FleetRow.tenant_id == user.tenant_id).group_by(mp.FleetRow.batch_id).all())
    return [_out(b, cnt.get(b.id, 0)) for b in bs]


@router.get("/{batch_id}/reconcile")
def reconcile(batch_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    b = _get(db, user, batch_id)
    rep = fl.reconcile(db, user.tenant_id, b)
    summary = {}
    for r in rep:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    return {**_out(b, len(rep)), "summary": summary, "rows": rep}


def _party_out(n: mp.FleetPartyNote) -> dict:
    return {"id": n.id, "partyKey": n.party_key, "partyName": n.party_name, "note": n.note,
            "createdBy": n.created_by, "createdAt": n.created_at.isoformat() if n.created_at else None}


# ───── Non-driver responsible parties (§2.2: never guess who an unmatched ledger name is — ─────
# an admin records it once, with their own explanation, and it is recognized automatically after that) ─────
@router.get("/parties")
def list_parties(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    rows = db.query(mp.FleetPartyNote).filter(mp.FleetPartyNote.tenant_id == user.tenant_id).order_by(mp.FleetPartyNote.party_name).all()
    return [_party_out(n) for n in rows]


@router.post("/parties")
def mark_non_driver(payload: dict, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    party_name = str(payload.get("partyName") or "").strip()
    note = str(payload.get("note") or "").strip()
    if not party_name:
        raise HTTPException(400, "partyName is required")
    if not note:
        raise HTTPException(400, "A short note on who/what this is is required — nothing is recorded unexplained")
    if len(note) > 300:
        raise HTTPException(400, "Note is too long (max 300 characters)")
    key = normalize_name(party_name)
    existing = db.query(mp.FleetPartyNote).filter(mp.FleetPartyNote.tenant_id == user.tenant_id, mp.FleetPartyNote.party_key == key).first()
    if existing:
        existing.party_name, existing.note, existing.created_by = party_name[:120], note, user.id
        existing.created_at = datetime.utcnow()
        n = existing
    else:
        n = mp.FleetPartyNote(tenant_id=user.tenant_id, party_key=key, party_name=party_name[:120], note=note, created_by=user.id)
        db.add(n)
    auth.log_audit(db, user.tenant_id, user.id, "FLEET", f"Fleet ledger party marked non-driver: {party_name} — {note}")
    db.commit()
    db.refresh(n)
    return _party_out(n)


@router.delete("/parties/{note_id}")
def unmark_non_driver(note_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    n = db.query(mp.FleetPartyNote).filter(mp.FleetPartyNote.id == note_id, mp.FleetPartyNote.tenant_id == user.tenant_id).first()
    if not n:
        raise HTTPException(404, "Not found")
    db.delete(n)
    auth.log_audit(db, user.tenant_id, user.id, "FLEET", f"Fleet ledger non-driver note removed: {n.party_name}")
    db.commit()
    return {"ok": True}
