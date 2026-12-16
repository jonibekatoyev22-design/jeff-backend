# ───── Evidence Registry (Knowledge Base §5.10) ─────
# Generic supporting documents (a lease contract, an email thread, a
# screenshot) that a human explicitly attaches to a finding or driver as
# proof — distinct from the parsed DataTruck statements themselves, which
# stay in StatementRawSection/TenantData and are never duplicated here.
#
# Security notes (this is the part of the system that stores raw,
# tenant-uploaded file bytes long-term, so it gets extra scrutiny):
#  - SHA-256 is computed server-side from the actual uploaded bytes, never
#    trusted from the client — a client-supplied hash could otherwise be used
#    to falsely claim a tampered file is identical to a known-good one.
#  - A 15MB size cap (same ceiling already used for statement imports in
#    files.py) guards against memory-exhaustion / storage-bloat abuse; empty
#    uploads are rejected too.
#  - Every row is strictly tenant_id-scoped on every single query — the same
#    pattern as every other table in this codebase (see tests/test_tenant_isolation.py).
#  - The original row is NEVER updated or deleted by any endpoint in this
#    file — there is deliberately no PUT/PATCH/DELETE on the document itself,
#    only on the (separate) link rows. A "new version" is always a new row.
#  - Filenames are sanitized before being echoed back in a Content-Disposition
#    header, to avoid header-injection / path-trickery via a malicious
#    original filename.
#  - Every view/download is logged (EvidenceAccessLog) per §5.10.
import hashlib
import io
import math
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models, models_policy as mp, auth
from app.database import get_db

router = APIRouter(prefix="/api/evidence", tags=["evidence"])

_MAX_EVIDENCE_BYTES = 15 * 1024 * 1024   # 15MB — matches the existing statement-import cap


def _safe_filename(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in " ._-" else "" for c in (name or "")).strip()
    keep = keep.replace(" ", "_") or "evidence"
    return keep[:120]


def _tenant_of(user: models.User) -> str:
    return user.tenant_id


def _doc_out(d: mp.EvidenceDocument) -> dict:
    return {
        "id": d.id, "filename": d.filename, "contentType": d.content_type, "sizeBytes": d.size_bytes,
        "sha256": d.sha256_hash, "uploadedBy": d.uploaded_by,
        "uploadedAt": d.uploaded_at.isoformat() if d.uploaded_at else None,
        "supersedesEvidenceId": d.supersedes_evidence_id, "reviewRequired": d.review_required,
        "note": d.note,
    }


@router.post("/upload")
async def upload_evidence(
    file: UploadFile = File(...),
    supersedes_evidence_id: int | None = Form(None),
    note: str | None = Form(None),
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    if note is not None and len(note) > 2000:
        raise HTTPException(400, "note too long (max 2000 characters)")
    content = await file.read()
    if not content:
        raise HTTPException(400, "Uploaded file is empty")
    if len(content) > _MAX_EVIDENCE_BYTES:
        raise HTTPException(413, f"File too large — max {_MAX_EVIDENCE_BYTES // (1024*1024)}MB")

    digest = hashlib.sha256(content).hexdigest()

    # §5.10 integrity: an exact byte-for-byte duplicate (same hash) already on
    # file for this tenant is blocked outright, whether or not a supersede
    # was requested — re-uploading the same bytes is never "a new version".
    existing = db.query(mp.EvidenceDocument).filter(
        mp.EvidenceDocument.tenant_id == _tenant_of(user), mp.EvidenceDocument.sha256_hash == digest,
    ).first()
    if existing:
        raise HTTPException(409, {
            "message": "An identical file (same SHA-256 content hash) is already on file — not uploaded again.",
            "existingEvidenceId": existing.id,
        })

    prior = None
    if supersedes_evidence_id is not None:
        prior = db.query(mp.EvidenceDocument).filter(
            mp.EvidenceDocument.id == supersedes_evidence_id, mp.EvidenceDocument.tenant_id == _tenant_of(user),
        ).first()
        if not prior:
            raise HTTPException(404, "supersedes_evidence_id does not exist in this tenant")

    doc = mp.EvidenceDocument(
        tenant_id=_tenant_of(user),
        filename=_safe_filename(file.filename or "evidence"),
        content_type=file.content_type,
        size_bytes=len(content),
        sha256_hash=digest,
        content=content,
        uploaded_by=user.id,
        uploaded_at=datetime.utcnow(),
        supersedes_evidence_id=prior.id if prior else None,
        review_required=bool(prior),
        note=note,
    )
    db.add(doc)
    auth.log_audit(db, _tenant_of(user), user.id, "EVIDENCE", f"Evidence uploaded: {doc.filename}",
                    {"sha256": digest, "supersedes": prior.id if prior else None})
    db.commit()
    db.refresh(doc)
    return _doc_out(doc)


@router.get("")
def list_evidence(
    alert_id: int | None = None,
    driver_id: str | None = None,
    user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """§5.10: "ko'rish huquqi: bitta tenant ichida BARCHA vakolatli
    foydalanuvchilar BARCHA hujjatlarni ko'ra oladi" — any authenticated
    tenant user, not just admins."""
    q = db.query(mp.EvidenceDocument).filter(mp.EvidenceDocument.tenant_id == _tenant_of(user))
    if alert_id is not None or driver_id is not None:
        link_q = db.query(mp.EvidenceLink.evidence_id).filter(mp.EvidenceLink.tenant_id == _tenant_of(user))
        if alert_id is not None:
            link_q = link_q.filter(mp.EvidenceLink.alert_id == alert_id)
        if driver_id is not None:
            link_q = link_q.filter(mp.EvidenceLink.driver_id == driver_id)
        link_rows = db.query(mp.EvidenceLink.evidence_id, mp.EvidenceLink.id).filter(
            mp.EvidenceLink.tenant_id == _tenant_of(user)
        )
        if alert_id is not None:
            link_rows = link_rows.filter(mp.EvidenceLink.alert_id == alert_id)
        if driver_id is not None:
            link_rows = link_rows.filter(mp.EvidenceLink.driver_id == driver_id)
        link_of = {}
        for ev_id, lk_id in link_rows.all():
            link_of.setdefault(ev_id, lk_id)
        ids = list(link_of)
        q = q.filter(mp.EvidenceDocument.id.in_(ids)) if ids else q.filter(False)
    else:
        link_of = {}
    rows = q.order_by(mp.EvidenceDocument.uploaded_at.desc()).limit(500).all()
    out = []
    for d in rows:
        item = _doc_out(d)
        if d.id in link_of:
            item["linkId"] = link_of[d.id]   # lets the UI detach THIS link (never the document)
        out.append(item)
    return out


@router.get("/{evidence_id}/download")
def download_evidence(evidence_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    doc = db.query(mp.EvidenceDocument).filter(
        mp.EvidenceDocument.id == evidence_id, mp.EvidenceDocument.tenant_id == _tenant_of(user),
    ).first()
    if not doc:
        raise HTTPException(404, "Not found")
    db.add(mp.EvidenceAccessLog(tenant_id=_tenant_of(user), evidence_id=doc.id, user_id=user.id, action="DOWNLOAD"))
    db.commit()
    safe_name = _safe_filename(doc.filename)
    return Response(
        content=doc.content,
        media_type=doc.content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


class LinkIn(BaseModel):
    alert_id: int | None = None
    driver_id: str | None = None
    note: str | None = None


@router.post("/{evidence_id}/link")
def link_evidence(evidence_id: int, body: LinkIn, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """§5.10: a link is always an explicit human choice — never created
    automatically by the system."""
    if body.alert_id is None and body.driver_id is None:
        raise HTTPException(400, "Provide alert_id and/or driver_id to link to")
    doc = db.query(mp.EvidenceDocument).filter(
        mp.EvidenceDocument.id == evidence_id, mp.EvidenceDocument.tenant_id == _tenant_of(user),
    ).first()
    if not doc:
        raise HTTPException(404, "Evidence not found")
    if body.alert_id is not None:
        alert = db.query(mp.AuditAlert).filter(mp.AuditAlert.id == body.alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
        if not alert:
            raise HTTPException(404, "alert_id does not exist in this tenant")
    link = mp.EvidenceLink(
        tenant_id=_tenant_of(user), evidence_id=evidence_id, alert_id=body.alert_id,
        driver_id=body.driver_id, linked_by=user.id, linked_at=datetime.utcnow(), note=body.note,
    )
    db.add(link)
    auth.log_audit(db, _tenant_of(user), user.id, "EVIDENCE",
                    f"Evidence #{evidence_id} linked to alert={body.alert_id} driver={body.driver_id}")
    db.commit()
    db.refresh(link)
    return {"id": link.id, "evidenceId": link.evidence_id, "alertId": link.alert_id, "driverId": link.driver_id,
            "linkedBy": link.linked_by, "linkedAt": link.linked_at.isoformat() if link.linked_at else None, "note": link.note}


@router.delete("/link/{link_id}")
def unlink_evidence(link_id: int, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    """Removes only the link, never the underlying evidence document — the
    document (and its content hash) stays on file regardless. Admin-only so
    an existing human-made link can't be quietly removed by just anyone."""
    link = db.query(mp.EvidenceLink).filter(mp.EvidenceLink.id == link_id, mp.EvidenceLink.tenant_id == _tenant_of(user)).first()
    if not link:
        raise HTTPException(404, "Not found")
    if link.alert_id is not None:
        # Once a resolution is proposed/approved it cites this evidence; removing the
        # link then would let the maker alter what the checker is reviewing.
        alert = db.query(mp.AuditAlert).filter(
            mp.AuditAlert.id == link.alert_id, mp.AuditAlert.tenant_id == _tenant_of(user)).first()
        if alert and alert.status not in ("OPEN", "EXPLAINED"):
            raise HTTPException(409, "Evidence cannot be detached while the finding is under review or closed")
    db.delete(link)
    auth.log_audit(db, _tenant_of(user), user.id, "EVIDENCE", f"Evidence link #{link_id} removed")
    db.commit()
    return {"ok": True}


# ───── §5.8 Evidence matching & split allocation ─────
# Matching only SUGGESTS. Nothing here links a document or changes a finding's status
# by itself — a human reads the candidates, then allocates / attaches explicitly.
_OPENISH = ("OPEN", "EXPLAINED", "APPROVED_AWAITING_PAYMENT")
_AMOUNT_RE = re.compile(r"\$?\s?(\d{1,3}(?:,\d{3})+|\d+)\.(\d{2})\b")
_EPS = 0.005
_MAX_ALLOC = 1_000_000_000.0


def _extract_amounts(doc: mp.EvidenceDocument) -> list[float]:
    """Best-effort dollar amounts from a text/CSV/PDF document, processed locally only.
    Any failure just means 'no extracted amounts' — the human can still type one."""
    try:
        name = (doc.filename or "").lower()
        text = ""
        if name.endswith(".pdf") or (doc.content_type or "") == "application/pdf":
            import pdfplumber
            with pdfplumber.open(io.BytesIO(doc.content)) as pdf:
                text = "\n".join((pg.extract_text() or "") for pg in pdf.pages[:20])
        elif name.endswith((".txt", ".csv", ".eml", ".md")) or (doc.content_type or "").startswith("text/"):
            text = doc.content[:2_000_000].decode("utf-8", errors="ignore")
        out, seen = [], set()
        for m in _AMOUNT_RE.finditer(text[:2_000_000]):
            v = round(float(m.group(1).replace(",", "") + "." + m.group(2)), 2)
            if v > 0 and v not in seen:
                seen.add(v); out.append(v)
            if len(out) >= 200:
                break
        return out
    except Exception:
        return []


def _get_doc(db, user, evidence_id):
    doc = db.query(mp.EvidenceDocument).filter(
        mp.EvidenceDocument.id == evidence_id, mp.EvidenceDocument.tenant_id == _tenant_of(user)).first()
    if not doc:
        raise HTTPException(404, "Not found")
    return doc


@router.get("/{evidence_id}/suggestions")
def suggest_matches(evidence_id: int, amount: float | None = None, driver_id: str | None = None,
                    user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    doc = _get_doc(db, user, evidence_id)
    if amount is not None and (not math.isfinite(amount) or amount <= 0 or amount > _MAX_ALLOC):
        raise HTTPException(400, "amount must be a positive, finite number")
    if driver_id is not None and len(driver_id) > 100:
        raise HTTPException(400, "driver_id too long")
    extracted = _extract_amounts(doc)
    wanted = set(extracted) | ({round(amount, 2)} if amount is not None else set())
    q = db.query(mp.AuditAlert).filter(mp.AuditAlert.tenant_id == _tenant_of(user), mp.AuditAlert.status.in_(_OPENISH))
    out = []
    for a in q.order_by(mp.AuditAlert.id.desc()).limit(2000).all():
        reasons, score = [], 0
        if a.delta is not None and any(abs(abs(a.delta) - w) <= _EPS for w in wanted):
            reasons.append("amount matches"); score += 2
        if driver_id and a.driver_id == driver_id:
            reasons.append("driver matches"); score += 1
        if reasons:
            out.append({"alertId": a.id, "title": a.title, "ruleCode": a.rule_code, "severity": a.severity, "status": a.status,
                        "driverId": a.driver_id, "statementId": a.statement_id, "delta": a.delta,
                        "reasons": reasons, "score": score})
    out.sort(key=lambda x: (-x["score"], -x["alertId"]))
    return {"evidenceId": doc.id, "extractedAmounts": extracted[:20], "candidates": out[:50],
            "note": "Suggestions only — nothing has been linked or changed."}


class AllocItem(BaseModel):
    alert_id: int
    amount: float
    note: str | None = Field(default=None, max_length=1000)


class AllocIn(BaseModel):
    payment_total: float
    allocations: list[AllocItem] = Field(min_length=1, max_length=50)


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class VoidDecideIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


def _alloc_out(r: mp.EvidenceAllocation) -> dict:
    return {"id": r.id, "evidenceId": r.evidence_id, "alertId": r.alert_id, "amount": r.amount, "declaredTotal": r.declared_total,
            "note": r.note, "status": r.status, "createdBy": r.created_by,
            "createdAt": r.created_at.isoformat() if r.created_at else None, "voidReason": r.void_reason,
            "voidProposedBy": r.void_proposed_by, "voidDecidedBy": r.void_decided_by, "voidNote": r.void_note}


def _live_sum(db, tenant_id, **flt):
    q = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.tenant_id == tenant_id,
                                               mp.EvidenceAllocation.status.in_(["ACTIVE", "VOID_PENDING"]))
    for k, v in flt.items():
        q = q.filter(getattr(mp.EvidenceAllocation, k) == v)
    return sum(r.amount for r in q.all())


@router.get("/{evidence_id}/allocations")
def list_allocations(evidence_id: int, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_doc(db, user, evidence_id)
    rows = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.tenant_id == _tenant_of(user),
                                                  mp.EvidenceAllocation.evidence_id == evidence_id).order_by(mp.EvidenceAllocation.id.asc()).all()
    total = rows[0].declared_total if rows else None
    used = round(sum(r.amount for r in rows if r.status in ("ACTIVE", "VOID_PENDING")), 2)
    return {"declaredTotal": total, "allocated": used, "unallocated": round(total - used, 2) if total is not None else None,
            "allocations": [_alloc_out(r) for r in rows]}


@router.post("/{evidence_id}/allocations")
def allocate(evidence_id: int, body: AllocIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    tid = _tenant_of(user)
    doc = db.query(mp.EvidenceDocument).filter(mp.EvidenceDocument.id == evidence_id, mp.EvidenceDocument.tenant_id == tid
                                               ).with_for_update().first()   # serialises concurrent allocations on Postgres
    if not doc:
        raise HTTPException(404, "Not found")
    if not math.isfinite(body.payment_total) or body.payment_total <= 0 or body.payment_total > _MAX_ALLOC:
        raise HTTPException(400, "payment_total must be a positive, finite number")
    ids = [a.alert_id for a in body.allocations]
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "Each finding may appear only once per request")
    for a in body.allocations:
        if not math.isfinite(a.amount) or a.amount <= 0 or a.amount > _MAX_ALLOC:
            raise HTTPException(400, "Every allocated amount must be a positive, finite number")
    first = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.tenant_id == tid,
                                                   mp.EvidenceAllocation.evidence_id == evidence_id).order_by(mp.EvidenceAllocation.id.asc()).first()
    declared = first.declared_total if first else round(body.payment_total, 2)
    if first and abs(first.declared_total - body.payment_total) > _EPS:
        raise HTTPException(409, f"This payment's total was already declared as {first.declared_total:.2f} and cannot be changed")
    new_sum = round(sum(a.amount for a in body.allocations), 2)
    if _live_sum(db, tid, evidence_id=evidence_id) + new_sum > declared + _EPS:
        raise HTTPException(400, "Allocated parts would exceed the actual payment amount")
    alerts = {a.id: a for a in db.query(mp.AuditAlert).filter(mp.AuditAlert.tenant_id == tid, mp.AuditAlert.id.in_(ids)).all()}
    created = []
    for it in body.allocations:
        al = alerts.get(it.alert_id)
        if not al:
            raise HTTPException(404, f"Finding #{it.alert_id} not found")
        if al.status not in _OPENISH:
            raise HTTPException(400, f"Finding #{al.id} is {al.status} — only open findings can receive an allocation")
        if al.delta is None:
            raise HTTPException(400, f"Finding #{al.id} has no monetary amount")
        if _live_sum(db, tid, alert_id=al.id) + it.amount > abs(al.delta) + _EPS:
            raise HTTPException(400, f"Allocation to finding #{al.id} would exceed the amount owed ({abs(al.delta):.2f})")
        if db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.tenant_id == tid, mp.EvidenceAllocation.evidence_id == evidence_id,
                                                  mp.EvidenceAllocation.alert_id == al.id, mp.EvidenceAllocation.status.in_(["ACTIVE", "VOID_PENDING"])).first():
            raise HTTPException(409, f"This document is already allocated to finding #{al.id}")
        row = mp.EvidenceAllocation(tenant_id=tid, evidence_id=evidence_id, alert_id=al.id, amount=round(it.amount, 2),
                                    declared_total=declared, note=it.note, status="ACTIVE", created_by=user.id)
        db.add(row); created.append(row)
    db.flush()
    if _live_sum(db, tid, evidence_id=evidence_id) > declared + _EPS:   # final guard after the writes
        db.rollback()
        raise HTTPException(400, "Allocated parts would exceed the actual payment amount")
    auth.log_audit(db, tid, user.id, "EVIDENCE", f"Evidence #{evidence_id} split across {len(created)} finding(s), total {new_sum:.2f} of {declared:.2f}")
    db.commit()
    return list_allocations(evidence_id, user, db)


def _get_alloc(db, user, alloc_id):
    r = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.id == alloc_id, mp.EvidenceAllocation.tenant_id == _tenant_of(user)).first()
    if not r:
        raise HTTPException(404, "Not found")
    return r


@router.post("/allocations/{alloc_id}/propose-void")
def propose_void(alloc_id: int, body: VoidIn, user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    r = _get_alloc(db, user, alloc_id)
    n = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.id == r.id, mp.EvidenceAllocation.status == "ACTIVE").update(
        {"status": "VOID_PENDING", "void_reason": body.reason.strip(), "void_proposed_by": user.id}, synchronize_session=False)
    if n != 1:
        db.rollback()
        raise HTTPException(409, f"Only an ACTIVE allocation can be voided (current status: {r.status})")
    auth.log_audit(db, _tenant_of(user), user.id, "EVIDENCE", f"Allocation #{alloc_id} void proposed")
    db.commit(); db.refresh(r)
    return _alloc_out(r)


def _decide_void(alloc_id, to_status, note, user, db):
    r = _get_alloc(db, user, alloc_id)
    if r.status != "VOID_PENDING":
        raise HTTPException(409, f"No void is pending on this allocation (status: {r.status})")
    if r.void_proposed_by == user.id:
        raise HTTPException(403, "Maker-checker: the person who proposed this void cannot also decide it.")
    if to_status == "ACTIVE" and not (note or "").strip():
        raise HTTPException(400, "A reason is required to reject")
    n = db.query(mp.EvidenceAllocation).filter(mp.EvidenceAllocation.id == r.id, mp.EvidenceAllocation.status == "VOID_PENDING").update(
        {"status": to_status, "void_decided_by": user.id, "void_decided_at": datetime.utcnow(), "void_note": (note or "").strip() or None},
        synchronize_session=False)
    if n != 1:
        db.rollback()
        raise HTTPException(409, "Already decided by someone else")
    auth.log_audit(db, _tenant_of(user), user.id, "EVIDENCE", f"Allocation #{alloc_id} void {'approved' if to_status == 'VOID' else 'rejected'}")
    db.commit(); db.refresh(r)
    return _alloc_out(r)


@router.post("/allocations/{alloc_id}/approve-void")
def approve_void(alloc_id: int, body: VoidDecideIn | None = None, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    return _decide_void(alloc_id, "VOID", body.note if body else None, user, db)


@router.post("/allocations/{alloc_id}/reject-void")
def reject_void(alloc_id: int, body: VoidDecideIn, user: models.User = Depends(auth.require_admin), db: Session = Depends(get_db)):
    return _decide_void(alloc_id, "ACTIVE", body.note, user, db)
