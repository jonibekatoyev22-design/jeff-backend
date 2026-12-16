# ───── Phase 5 governance helpers (Knowledge Base §5.1, §5.2, §5.3) ─────
# Pure functions + DB helpers shared by the parse-sections hook, the audit
# engine (R12) and the /api/drivers router. Nothing here ever guesses: it
# records what a statement said, flags what changed, and leaves every
# decision (alias confirmation, status change, explanation) to a human.
import re
from datetime import datetime, date
from difflib import SequenceMatcher

from sqlalchemy.orm import Session

from app import models, models_policy as mp

_LEADING_TAG_RE = re.compile(r"^\(\w\)\s*")
_LABEL_RE = re.compile(r"[A-Za-z][A-Za-z /\-]*")
_NAME_SUFFIXES = {"llc", "inc", "corp", "co", "ltd", "lc", "llp"}


def normalize_balance_type(text: str) -> str:
    """'(L) Escrow   ($800.00)  Escrow' -> 'escrow'. Only the leading label is
    used (never a substring search across the line, §2.3)."""
    t = _LEADING_TAG_RE.sub("", (text or "").strip())
    m = _LABEL_RE.match(t)
    label = re.sub(r"\s+", " ", m.group(0)).strip().lower() if m else ""
    return label or "unknown"


def _parse_date(s) -> date | None:
    if not s or not isinstance(s, str):
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _period_bounds(period: str | None):
    if not period:
        return None, None
    parts = [p.strip() for p in period.split("..")]
    start = _parse_date(parts[0]) if parts else None
    end = _parse_date(parts[1]) if len(parts) > 1 else start
    return start, end


def record_balances(db: Session, tenant_id: str, driver_id: str, statement_id: str,
                    period: str | None, balance_rows: list[dict], driver_name: str | None = None) -> int:
    """Append this statement's Balances values to the append-only history.
    Returns the number of rows appended. Never updates or deletes a row: an
    identical re-parse appends nothing; a corrected re-parse appends a new
    revision that points at the row it supersedes."""
    if not driver_id:
        return 0

    # Unknown driver ids are registered as PENDING — awaiting a human to
    # confirm them ACTIVE (§5.3) — never auto-activated.
    reg = db.query(mp.DriverRegistry).filter(
        mp.DriverRegistry.tenant_id == tenant_id, mp.DriverRegistry.driver_id == driver_id).first()
    if not reg:
        db.add(mp.DriverRegistry(tenant_id=tenant_id, driver_id=driver_id,
                                  display_name=(driver_name or None), status="PENDING"))
        db.add(mp.DriverStatusLog(tenant_id=tenant_id, driver_id=driver_id, from_status=None,
                                   to_status="PENDING", reason="First seen on an uploaded statement"))

    totals: dict[str, float] = {}
    for row in balance_rows or []:
        if row.get("amount") is None or not row.get("text"):
            continue
        t = normalize_balance_type(row["text"])
        totals[t] = round(totals.get(t, 0.0) + row["amount"], 2)

    start, _end = _period_bounds(period)
    appended = 0
    for btype, amount in totals.items():
        same_stmt = db.query(mp.DriverBalanceHistory).filter(
            mp.DriverBalanceHistory.tenant_id == tenant_id,
            mp.DriverBalanceHistory.driver_id == driver_id,
            mp.DriverBalanceHistory.statement_id == statement_id,
            mp.DriverBalanceHistory.balance_type == btype,
        ).order_by(mp.DriverBalanceHistory.id.desc()).first()
        if same_stmt and abs(same_stmt.amount - amount) < 0.005:
            continue   # identical re-parse — nothing new to record

        prev = db.query(mp.DriverBalanceHistory).filter(
            mp.DriverBalanceHistory.tenant_id == tenant_id,
            mp.DriverBalanceHistory.driver_id == driver_id,
            mp.DriverBalanceHistory.balance_type == btype,
            mp.DriverBalanceHistory.statement_id != statement_id,
        ).order_by(mp.DriverBalanceHistory.id.desc()).first()

        delta = round(amount - prev.amount, 2) if prev else None
        spans_gap = False
        if prev and start:
            _ps, prev_end = _period_bounds(prev.period)
            if prev_end and (start - prev_end).days > 10:   # more than one weekly period apart
                spans_gap = True
        db.add(mp.DriverBalanceHistory(
            tenant_id=tenant_id, driver_id=driver_id, statement_id=statement_id, period=period,
            balance_type=btype, amount=amount, previous_amount=prev.amount if prev else None,
            delta=delta, spans_gap=spans_gap,
            revision=(same_stmt.revision + 1) if same_stmt else 1,
            supersedes_id=same_stmt.id if same_stmt else None,
        ))
        appended += 1
    db.commit()
    return appended


# ───── §5.2 driver identity matching ─────

def normalize_name(raw: str) -> str:
    """Order- and format-insensitive key: 'SMITH, JOHN', 'John Smith LLC' and
    'JOHN SMITH' all normalize to the same string."""
    s = (raw or "").strip().lower()
    if s.count(",") == 1:
        last, first = [p.strip() for p in s.split(",")]
        s = f"{first} {last}"
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    tokens = [t for t in s.split() if t not in _NAME_SUFFIXES]
    return " ".join(sorted(tokens))


def known_drivers(db: Session, tenant_id: str) -> dict[str, str]:
    """driver_id -> display name, from the registry plus the tenant's JSON
    driver list (drivers still live in TenantData.payload — see models_policy)."""
    out: dict[str, str] = {}
    data = db.query(models.TenantData).filter(models.TenantData.tenant_id == tenant_id).first()
    drivers = ((data.payload or {}).get("drivers") if data else None) or []
    if isinstance(drivers, list):
        for d in drivers:
            if isinstance(d, dict) and d.get("id"):
                out[str(d["id"])] = str(d.get("name") or d.get("fullName") or "")
    for r in db.query(mp.DriverRegistry).filter(mp.DriverRegistry.tenant_id == tenant_id).all():
        if r.driver_id not in out or not out[r.driver_id]:
            out[r.driver_id] = r.display_name or out.get(r.driver_id, "")
    return out


def match_driver(db: Session, tenant_id: str, name: str, limit: int = 5, threshold: float = 0.75) -> dict:
    key = normalize_name(name)
    alias = db.query(mp.DriverAlias).filter(
        mp.DriverAlias.tenant_id == tenant_id, mp.DriverAlias.alias_normalized == key).first() if key else None
    if alias:
        return {"normalized": key, "exact": alias.driver_id, "candidates": [], "requiresConfirmation": False}

    cands: dict[str, float] = {}
    names = dict(known_drivers(db, tenant_id))
    for driver_id, dname in names.items():
        nk = normalize_name(dname)
        if nk:
            cands[driver_id] = max(cands.get(driver_id, 0), SequenceMatcher(None, key, nk).ratio())
    for a in db.query(mp.DriverAlias).filter(mp.DriverAlias.tenant_id == tenant_id).all():
        cands[a.driver_id] = max(cands.get(a.driver_id, 0), SequenceMatcher(None, key, a.alias_normalized).ratio())
    ranked = sorted(((did, sc) for did, sc in cands.items() if sc >= threshold and key), key=lambda x: -x[1])[:limit]
    return {
        "normalized": key, "exact": None,
        "candidates": [{"driverId": did, "name": names.get(did, ""), "score": round(sc, 3)} for did, sc in ranked],
        # A fuzzy match is only ever a suggestion — a human must confirm it (§5.2).
        "requiresConfirmation": True,
    }


def raise_offboarding_alert(db, user, by_user_id):
    """§5.11: called when `user` is suspended. Counts the user's still-pending maker
    work and, if there is any, records ONE open Offboarding Alert for the admins.
    Nothing pending is touched — no auto-approve, no auto-reject, proposed_by stays."""
    pf = db.query(mp.AuditAlert).filter(
        mp.AuditAlert.tenant_id == user.tenant_id, mp.AuditAlert.status == "PENDING_RESOLUTION",
        mp.AuditAlert.proposed_by == user.id).count()
    pf += db.query(mp.AuditAlert).filter(
        mp.AuditAlert.tenant_id == user.tenant_id, mp.AuditAlert.pending_severity_downgrade_by == user.id).count()
    ps = db.query(mp.SettlementDecision).filter(
        mp.SettlementDecision.tenant_id == user.tenant_id, mp.SettlementDecision.status == "PENDING",
        mp.SettlementDecision.proposed_by == user.id).count()
    if not (pf or ps):
        return None
    existing = db.query(mp.OffboardingAlert).filter(
        mp.OffboardingAlert.tenant_id == user.tenant_id, mp.OffboardingAlert.user_id == user.id,
        mp.OffboardingAlert.status == "OPEN").first()
    if existing:
        existing.pending_findings, existing.pending_settlements = pf, ps
        return existing
    row = mp.OffboardingAlert(tenant_id=user.tenant_id, user_id=user.id, user_name=user.name,
                              pending_findings=pf, pending_settlements=ps, created_by=by_user_id)
    db.add(row)
    return row
