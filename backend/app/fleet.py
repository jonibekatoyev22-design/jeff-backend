"""Weekly FLEET charges ledger import + rule R8 (fleet ledger ↔ driver statement).

Input: the company's own fleet-accounting workbook, one sheet per DT batch, e.g. "DT # 57 || 1123-11292026".
Columns (by header text): WO #, RESPONSIBLE PARTY, CHARGE, REFUND, POST DATE…, PAYMENT METHOD, APPLIED DT #, NOTE 1/2.

R8 (Knowledge Base): every ledger charge in THIS batch must appear in the matching driver's statement as a
DEDUCTION (a refund as OTHER PAY) — never only inside Balances — and the amount must be the ledger amount.
Nothing is guessed:
  * Only rows tagged with this sheet's own "DT # n" are in scope. "next batch", blank and other-DT rows are
    listed in the reconciliation report but never raise a finding.
  * A ledger name is matched to a statement driver by exact normalised name or a human-confirmed alias only.
    No match ⇒ reported as "driver not matched" (could be a broker or a driver on another statement set).
  * Several identical amounts are matched one-to-one against statement lines.
"""
import io
import re
import zipfile
from datetime import date, datetime, timedelta

from app import models_policy as mp
from app.governance import normalize_name
from app.roster import MAX_UNZIPPED_BYTES, MAX_XLSX_BYTES, RosterError

MAX_ROWS = 2000
_SHEET_RE = re.compile(r"(?i)dt\s*#?\s*(\d+)\s*\|*\s*(\d{2})(\d{2})-(\d{2})(\d{2})(\d{4})")
_EPS = 0.02


class FleetError(RosterError):
    pass


def _norm(h):
    return re.sub(r"\s+", " ", str(h or "").strip().lower())


def sheet_info(name: str):
    m = _SHEET_RE.search(name or "")
    if not m:
        return None
    dt, m1, d1, m2, d2, y = (int(x) for x in m.groups())
    try:
        start = date(y if m1 <= m2 else y - 1, m1, d1)
        end = date(y, m2, d2)
    except ValueError:
        return None
    return dt, start, end


def _num(v):
    try:
        f = float(v)
        return f if f == f and 0 < abs(f) < 1e9 else None
    except (TypeError, ValueError):
        return None


def parse_fleet_xlsx(content: bytes, week_start: date, sheet_name: str | None = None):
    import openpyxl
    if len(content) > MAX_XLSX_BYTES:
        raise FleetError("File too large (max 8 MB)")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
                raise FleetError("Workbook expands to an unreasonable size")
    except zipfile.BadZipFile:
        raise FleetError("Not a valid .xlsx file")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise FleetError("The workbook could not be read")
    try:
        if sheet_name:
            if sheet_name not in wb.sheetnames:
                raise FleetError("Sheet not found")
            chosen = sheet_name
        else:
            hits = [s for s in wb.sheetnames if (sheet_info(s) or (0, None))[1] == week_start]
            if len(hits) != 1:
                raise FleetError("Could not pick exactly one sheet for that week (name it like 'DT # 57 || 1123-11292026'); sheets: "
                                 + ", ".join(s.strip() for s in wb.sheetnames[:12]))
            chosen = hits[0]
        grid = [list(r) for r in wb[chosen].iter_rows(min_row=1, max_row=MAX_ROWS + 20, max_col=15, values_only=True)]
    finally:
        wb.close()
    info = sheet_info(chosen)
    if not info or info[1] != week_start:
        raise FleetError("The sheet's date range does not start on the chosen week_start")
    dt_no, ws, we = info
    hi = next((i for i, r in enumerate(grid[:15]) if any("responsible" in _norm(c) for c in r)), None)
    if hi is None:
        raise FleetError("No 'RESPONSIBLE PARTY' header row found")
    heads = [_norm(c) for c in grid[hi]]

    def col(pred):
        return next((j for j, h in enumerate(heads) if h and pred(h)), None)
    c = {"wo": col(lambda h: h.startswith("wo")), "party": col(lambda h: "responsible" in h),
         "charge": col(lambda h: h == "charge"), "refund": col(lambda h: h == "refund"),
         "post": col(lambda h: h.startswith("post date")), "pay": col(lambda h: h.startswith("payment")),
         "applied": col(lambda h: h.startswith("applied")), "n1": col(lambda h: h == "note 1"), "n2": col(lambda h: h == "note 2")}
    miss = [k for k in ("party", "charge", "refund", "applied") if c[k] is None]
    if miss:
        raise FleetError("These columns were not found: " + ", ".join(miss))
    warnings, out = [], []

    def cell(row, k):
        j = c.get(k)
        return row[j] if j is not None and j < len(row) else None
    for i in range(hi + 1, len(grid)):
        row = grid[i]
        party = str(cell(row, "party") or "").strip()
        ch, rf = _num(cell(row, "charge")), _num(cell(row, "refund"))
        if not party and ch is None and rf is None:
            continue
        if len(out) >= MAX_ROWS:
            raise FleetError("Too many rows")
        if not party or (ch is None and rf is None):
            warnings.append(f"Row {i + 1}: skipped (needs a responsible party and a charge or refund)")
            continue
        if ch is not None and rf is not None:
            warnings.append(f"Row {i + 1} ({party[:40]}): has BOTH a charge and a refund — skipped, not guessed")
            continue
        applied = re.sub(r"\s+", " ", str(cell(row, "applied") or "")).strip()[:40]
        m = re.search(r"(?i)\bdt\s*#?\s*(\d+)", applied)
        if m:
            kind, adt = "BATCH" if int(m.group(1)) == dt_no else "OTHER", int(m.group(1))
        elif re.search(r"(?i)next\s+batch", applied):
            kind, adt = "NEXT", None
        elif not applied:
            kind, adt = "NONE", None
        else:
            kind, adt = "OTHER", None
        pd_ = cell(row, "post")
        post = pd_.date() if isinstance(pd_, datetime) else (pd_ if isinstance(pd_, date) else None)
        out.append({"row_no": i + 1, "wo_raw": (str(cell(row, "wo") or "").strip()[:40] or None), "party_name": party[:120],
                    "party_key": normalize_name(party), "charge": ch, "refund": rf, "post_date": post,
                    "pay_method": (str(cell(row, "pay") or "").strip()[:60] or None), "applied_raw": applied or None,
                    "applied_kind": kind, "applied_dt": adt,
                    "note_raw": (" | ".join(str(cell(row, k)).strip() for k in ("n1", "n2") if cell(row, k))[:300] or None)})
    if not out:
        raise FleetError("No ledger rows found")
    return chosen.strip(), dt_no, ws, we, out, warnings[:100]


def _batch_for(db, tenant_id, week_start):
    bs = db.query(mp.FleetBatch).filter(mp.FleetBatch.tenant_id == tenant_id, mp.FleetBatch.week_start == week_start).order_by(
        mp.FleetBatch.revision.desc()).first()
    return bs


def _driver_keys(db, tenant_id, driver_id, name):
    keys = {normalize_name(name or "")} - {""}
    if driver_id:
        keys |= {a.alias_normalized for a in db.query(mp.DriverAlias).filter(
            mp.DriverAlias.tenant_id == tenant_id, mp.DriverAlias.driver_id == driver_id).all()}
    return keys


def classify_rows(rows, keys, sections):
    """Match this driver's in-scope ledger rows to statement lines one-to-one.
    Returns [(row, status)] with status IN_SECTION | ONLY_IN_BALANCES | MISSING."""
    used = {"deductions": set(), "other_pay": set(), "balances": set()}

    def take(section, amount):
        for i, l in enumerate(sections.get(section) or []):
            a = l.get("amount")
            if i not in used[section] and a is not None and abs(abs(a) - amount) <= _EPS:
                used[section].add(i)
                return True
        return False
    res = []
    for r in rows:
        amt = r.charge if r.charge is not None else r.refund
        want = "deductions" if r.charge is not None else "other_pay"
        if take(want, amt):
            res.append((r, "IN_SECTION"))
        elif take("balances", amt):
            res.append((r, "ONLY_IN_BALANCES"))
        else:
            res.append((r, "MISSING"))
    return res


def fleet_findings(db, tenant_id, statement_id, driver_id, header, sections, mk):
    ws = None
    s = header.get("period_start")
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            ws = datetime.strptime(str(s), fmt).date()
            break
        except (TypeError, ValueError):
            pass
    if not ws:
        return []
    batch = _batch_for(db, tenant_id, ws)
    if not batch:
        return []                                    # no ledger for this week: the check could not run, not "all clear"
    keys = _driver_keys(db, tenant_id, driver_id, header.get("driver_name"))
    if not keys:
        return []
    rows = [r for r in db.query(mp.FleetRow).filter(mp.FleetRow.tenant_id == tenant_id, mp.FleetRow.batch_id == batch.id,
                                                    mp.FleetRow.applied_kind == "BATCH").order_by(mp.FleetRow.row_no).all()
            if r.party_key in keys]
    out = []
    for r, st in classify_rows(rows, keys, sections):
        if st == "IN_SECTION":
            continue
        amt = r.charge if r.charge is not None else r.refund
        kind = "charge" if r.charge is not None else "refund"
        want = "Deductions" if r.charge is not None else "Other Pay"
        label = f"{r.wo_raw or 'ledger row ' + str(r.row_no)} ({r.pay_method or 'no payment method'})"
        refs = [{"document": statement_id, "location": "balances" if st == "ONLY_IN_BALANCES" else want.lower().replace(" ", "_")},
                {"document": f"fleet ledger {batch.sheet_name} r{batch.revision}", "location": f"row {r.row_no}"}]
        if st == "ONLY_IN_BALANCES":
            out.append(mk(db, tenant_id, statement_id, driver_id, "R8_FLEET_ONLY_IN_BALANCES",
                          f"Fleet {kind} ${amt:,.2f} is only in Balances, not in {want}",
                          f"The fleet ledger ({batch.sheet_name}) tagged {label} for this batch, ${amt:,.2f}. The statement shows that amount "
                          f"only inside Balances. Per the audit rule a ledger {kind} must be taken in {want} this week.",
                          amt, 0.0, "HIGH", None, refs))
        else:
            out.append(mk(db, tenant_id, statement_id, driver_id, "R8_FLEET_ROW_MISSING",
                          f"Fleet {kind} ${amt:,.2f} is not on this statement",
                          f"The fleet ledger ({batch.sheet_name}) tagged {label} for this batch, ${amt:,.2f}, but no {want} line (and no "
                          f"Balances line) with that amount was found. It may be on a different statement or under a different amount — check.",
                          amt, 0.0, "HIGH", None, refs))
    return out


def _week_statements(db, tenant_id, ws):
    """Latest parsed header per statement whose period starts on `ws`."""
    from app.audit_engine import _load_sections
    latest = {}
    for r in db.query(mp.StatementRawSection).filter(mp.StatementRawSection.tenant_id == tenant_id,
                                                     mp.StatementRawSection.section_type == "header").order_by(
            mp.StatementRawSection.created_at.asc()).all():
        h = (r.structured_json or {}).get("header", {})
        d = None
        for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
            try:
                d = datetime.strptime(str(h.get("period_start")), fmt).date()
                break
            except (TypeError, ValueError):
                pass
        if d == ws:
            latest[r.statement_id] = (r.driver_id, h)
    return {sid: (did, h, _load_sections(db, tenant_id, sid)) for sid, (did, h) in latest.items()}


def reconcile(db, tenant_id, batch):
    """Read-only report for every ledger row. Never changes anything."""
    from difflib import SequenceMatcher
    stmts = _week_statements(db, tenant_id, batch.week_start)
    rows = db.query(mp.FleetRow).filter(mp.FleetRow.tenant_id == tenant_id, mp.FleetRow.batch_id == batch.id).order_by(mp.FleetRow.row_no).all()
    by_stmt = {sid: _driver_keys(db, tenant_id, did, h.get("driver_name")) for sid, (did, h, _s) in stmts.items()}
    out, status = [], {}
    for sid, keys in by_stmt.items():
        mine = [r for r in rows if r.applied_kind == "BATCH" and r.party_key in keys]
        for r, st in classify_rows(mine, keys, stmts[sid][2]):
            status[r.id] = (st, sid)
    names = sorted({h.get("driver_name") for _d, h, _s in stmts.values() if h.get("driver_name")})
    notes = {n.party_key: n for n in db.query(mp.FleetPartyNote).filter(mp.FleetPartyNote.tenant_id == tenant_id).all()}
    for r in rows:
        note = None
        if r.applied_kind != "BATCH":
            st, sid, sug = "NOT_THIS_BATCH", None, []
        elif r.id in status:
            st, sid = status[r.id]
            sug = []
        elif r.party_key in notes:
            st, sid, sug, note = "NOT_A_DRIVER", None, [], notes[r.party_key].note
        else:
            st, sid = "DRIVER_NOT_MATCHED", None
            k = r.party_key
            sug = [n for sc, n in sorted(((SequenceMatcher(None, k, normalize_name(n)).ratio(), n) for n in names), reverse=True)[:3] if sc >= 0.75]
        # The driver whose statement this row is reconciled against (when matched),
        # so the report can be grouped by driver/statement instead of raw spreadsheet
        # row order, and the UI can link straight to that statement — "where does
        # this fleet charge actually show up" was the whole point of this page, and
        # raw import order made that answer harder to find than it needed to be.
        driver_name = stmts[sid][1].get("driver_name") if sid and sid in stmts else None
        out.append({"rowNo": r.row_no, "wo": r.wo_raw, "party": r.party_name, "partyKey": r.party_key, "charge": r.charge, "refund": r.refund,
                    "payMethod": r.pay_method, "applied": r.applied_raw, "status": st, "statementId": sid, "driverName": driver_name,
                    "suggestions": sug, "note": note})
    # Group by the driver this row reconciles against (unmatched/other-batch rows —
    # which have no driver_name — sort after all matched ones, by their raw party
    # name so they're at least grouped with each other); row_no as a stable tiebreak
    # within the same driver.
    out.sort(key=lambda x: (x["driverName"] is None, (x["driverName"] or x["party"] or "").lower(), x["rowNo"]))
    return out
