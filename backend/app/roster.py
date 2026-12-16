# ───── Weekly payroll roster: import + the rules that need it (Spec rules 3 and lease-mile) ─────
# The roster ("Payroll Summary" sheet) is the company's own record of, per driver and truck:
#   RATE "$11/$900"  = 11 cents per mile / $900 weekly truck payment
#   notes            = START / STOP / P CODE UPDATE + date, or free text
#   odometer start / end  -> miles for the per-mile lease charge
# Verified against a real week (K&F 11/23-11/29): roster miles and per-mile charge matched every
# statement's "N Cents Per Mile" line, and weekly truck payments matched except where a mid-week
# swap prorated them. Nothing here guesses: a difference is raised with both numbers and a human
# decides (§2.2). Where the roster alone cannot say which side of a boundary day a charge belongs
# to (STOP/START day), BOTH readings are accepted and the alert lists them.
import io
import itertools
import re
import zipfile
from datetime import date, datetime, timedelta

from app import models_policy as mp
from app.governance import normalize_name

MAX_XLSX_BYTES = 8 * 1024 * 1024
MAX_UNZIPPED_BYTES = 80 * 1024 * 1024
MAX_ROWS = 500

_RATE_RE = re.compile(r"^\s*\$?\s*(\d+(?:\.\d+)?)\s*/\s*\$?\s*(\d+(?:\.\d+)?)\s*$")
_NOTE_RE = re.compile(r"(?i)\b(START|STOP|P\s*CODE\s*UPDATE)\b\s*(\d{1,2})\s*/\s*(\d{1,2})")


class RosterError(ValueError):
    pass


def _norm(h) -> str:
    return re.sub(r"\s+", " ", str(h or "")).strip().lower()


def _near_date(month: int, day: int, anchor: date) -> date | None:
    for y in (anchor.year, anchor.year - 1, anchor.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if abs((d - anchor).days) <= 200:
            return d
    return None


def unit_key(text: str | None) -> str | None:
    """'UNIT 271300F' / 'SUBUNIT # 22617' / 'Truck Lease for UNIT# 271300F' -> '271300f'."""
    toks = re.findall(r"[A-Za-z0-9]+", str(text or ""))
    toks = [t for t in toks if t.lower() not in ("unit", "subunit", "sub", "for", "truck", "lease", "per", "mile", "charge")]
    for t in reversed(toks):
        if re.search(r"\d", t):
            return t.lower()
    return None


def pick_sheet(wb, week_start: date, sheet_name: str | None) -> str:
    names = wb.sheetnames
    if sheet_name:
        if sheet_name not in names:
            raise RosterError("That sheet name is not in the workbook")
        return sheet_name
    tag = f"{week_start.month:02d}.{week_start.day:02d}"
    for n in names:
        if tag in n.replace(" ", ""):
            return n
    raise RosterError(f"No sheet whose name contains {tag} — choose the sheet name explicitly")


def parse_roster_xlsx(content: bytes, week_start: date, sheet_name: str | None = None) -> tuple[str, list[dict], list[str]]:
    import openpyxl
    if len(content) > MAX_XLSX_BYTES:
        raise RosterError("File too large (max 8 MB)")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:     # zip-bomb guard before openpyxl touches it
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
                raise RosterError("Workbook expands to an unreasonable size")
    except zipfile.BadZipFile:
        raise RosterError("Not a valid .xlsx file")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise RosterError("The workbook could not be read")
    try:
        sheet = pick_sheet(wb, week_start, sheet_name)
        ws = wb[sheet]
        grid = [list(r) for r in ws.iter_rows(min_row=1, max_row=MAX_ROWS + 30, max_col=40, values_only=True)]
    finally:
        wb.close()
    hdr_i = None
    for i, row in enumerate(grid[:20]):
        if any(_norm(c) == "driver name" for c in row):
            hdr_i = i
            break
    if hdr_i is None:
        raise RosterError("No 'Driver name' header row found in the first 20 rows")
    heads = [_norm(c) for c in grid[hdr_i]]

    def col(pred):
        for j, h in enumerate(heads):
            if h and pred(h):
                return j
        return None
    c = {"driver": col(lambda h: h == "driver name"),
         "unit": col(lambda h: h.startswith("unit")),
         "rate": col(lambda h: "rate" in h and "last" not in h),
         "note": col(lambda h: h.startswith("notes")),
         "team": col(lambda h: h.startswith("team")),
         "start": col(lambda h: h == "start odometer"),
         "end": col(lambda h: h == "end odometer"),
         "result": col(lambda h: h == "result"),
         "charge": col(lambda h: h == "per mile charge")}
    missing = [k for k in ("driver", "unit", "rate", "start", "end", "result", "charge") if c[k] is None]
    if missing:
        raise RosterError("These columns were not found: " + ", ".join(missing))
    warnings: list[str] = []
    out: list[dict] = []
    for i in range(hdr_i + 1, len(grid)):
        row = grid[i]
        name = row[c["driver"]] if c["driver"] < len(row) else None
        if not name or not str(name).strip():
            if out:
                break
            continue
        if len(out) >= MAX_ROWS:
            raise RosterError("Too many rows")
        def cell(k):
            j = c.get(k)
            return row[j] if j is not None and j < len(row) else None
        def num(v):
            try:
                f = float(v)
                return f if f == f and abs(f) < 1e12 else None
            except (TypeError, ValueError):
                return None
        rate_raw = str(cell("rate") or "").strip()[:60]
        m = _RATE_RE.match(rate_raw)
        cpm, weekly = (float(m.group(1)) / 100.0, float(m.group(2))) if m else (None, None)
        if not m:
            warnings.append(f"Row {i + 1} ({str(name).strip()[:40]}): rate '{rate_raw}' not understood")
        note = str(cell("note") or "").strip()[:300] or None
        kind, ndate = (None, None)
        if note:
            nm = _NOTE_RE.search(note)
            if nm:
                kw = re.sub(r"\s+", "", nm.group(1)).upper()
                kind = "START" if kw == "START" else ("STOP" if kw == "STOP" else "PCODE")
                ndate = _near_date(int(nm.group(2)), int(nm.group(3)), week_start)
                if ndate is None:
                    kind = "TEXT"
            else:
                kind = "TEXT"
        s_, e_, r_, ch_ = num(cell("start")), num(cell("end")), num(cell("result")), num(cell("charge"))
        if s_ is not None and e_ is not None and r_ is not None and int(e_) - int(s_) != int(r_):
            warnings.append(f"Row {i + 1} ({str(name).strip()[:40]}): roster RESULT {int(r_)} ≠ end − start odometer {int(e_) - int(s_)}")
        if r_ is not None and cpm is not None and ch_ is not None and abs(round(r_ * cpm, 2) - ch_) > 0.02:
            warnings.append(f"Row {i + 1} ({str(name).strip()[:40]}): roster per-mile charge {ch_:.2f} ≠ result × rate {round(r_ * cpm, 2):.2f}")
        unit = str(cell("unit") or "").strip()[:60] or None
        out.append({"row_no": i + 1, "driver_name": str(name).strip()[:120], "driver_key": normalize_name(str(name)),
                    "unit": unit, "unit_key": unit_key(unit), "team_solo": (str(cell("team") or "").strip()[:20] or None),
                    "rate_raw": rate_raw or None, "cpm": cpm, "weekly_payment": weekly, "note_raw": note,
                    "note_kind": kind, "note_date": ndate,
                    "odo_start": int(s_) if s_ is not None else None, "odo_end": int(e_) if e_ is not None else None,
                    "result_miles": int(r_) if r_ is not None else None, "per_mile_charge": ch_})
    if not out:
        raise RosterError("No driver rows found under the header")
    return sheet, out, warnings[:100]


# ───── rules ─────
_EPS = 0.03
_LINE_TAIL = re.compile(r"(\d[\d,]*)\s+\$\s*(\d+(?:\.\d+)?)\s+\(?-?\$?\s*[\d,]+\.\d{2}\)?\s*$")


def _parse_permile_line(text: str) -> tuple[int, float] | None:
    m = _LINE_TAIL.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", "")), float(m.group(2))
    except ValueError:
        return None


def _day_options(row, ws: date, we: date) -> set[int]:
    k, d = row.note_kind, row.note_date
    if k not in ("START", "STOP", "PCODE") or d is None:
        return {7}
    if k == "STOP":
        if d < ws: return {0}
        if d > we: return {7}
        return {n for n in (((d - ws).days), ((d - ws).days + 1)) if 0 <= n <= 7}
    if d < ws: return {7}
    if d > we: return {0}
    return {n for n in (((we - d).days), ((we - d).days + 1)) if 0 <= n <= 7}


def expected_lease_totals(rows, ws: date, we: date) -> list[float]:
    opts = [sorted(_day_options(r, ws, we)) for r in rows]
    combos = list(itertools.product(*opts))
    marked = sum(1 for r in rows if r.note_kind in ("START", "STOP", "PCODE") and r.note_date)
    if len(rows) >= 2 and marked:
        constrained = [c for c in combos if sum(c) == 7]
        if constrained:
            combos = constrained
    totals = set()
    for c in combos:
        totals.add(round(sum((r.weekly_payment or 0.0) * n / 7.0 for r, n in zip(rows, c)), 2))
    return sorted(totals)


def _parse_header_date(s):
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s).strip(), fmt).date()
        except (ValueError, TypeError):
            pass
    return None


def roster_findings(db, tenant_id: str, statement_id: str, driver_id, header: dict, deductions: list[dict], mk) -> list:
    """Returns new alerts via the engine's own `mk` (_mk_alert). Runs only when a roster exists for the
    statement's week; otherwise it does nothing (no roster = this check could not run, not 'all clear')."""
    ws = _parse_header_date(header.get("period_start"))
    if not ws:
        return []
    weeks = db.query(mp.RosterWeek).filter(mp.RosterWeek.tenant_id == tenant_id, mp.RosterWeek.week_start == ws).all()
    if not weeks:
        return []
    latest = {}
    for w in weeks:                                            # newest revision per carrier
        if w.carrier not in latest or w.revision > latest[w.carrier].revision:
            latest[w.carrier] = w
    we = ws + timedelta(days=6)
    roster_rows = db.query(mp.RosterRow).filter(mp.RosterRow.tenant_id == tenant_id,
                                                mp.RosterRow.roster_id.in_([w.id for w in latest.values()])).all()
    name = header.get("driver_name") or ""
    key = normalize_name(name)
    rows = [r for r in roster_rows if r.driver_key == key] if key else []
    if not rows and driver_id:                                 # a human-confirmed alias (§5.2) counts as an exact match
        alias_keys = {a.alias_normalized for a in db.query(mp.DriverAlias).filter(
            mp.DriverAlias.tenant_id == tenant_id, mp.DriverAlias.driver_id == driver_id).all()}
        rows = [r for r in roster_rows if r.driver_key in alias_keys]
    sheet_of = {w.id: w for w in latest.values()}

    # The charge TYPE column varies ("Truck Lease", "Truck Rental"), the DESCRIPTION says "Truck Lease". Match the phrase
    # "truck lease" anywhere in the row, but NOT a "Truck Rental" row with another description (e.g. "9 days charge for
    # short notice") — that is a different charge and is never assumed to be the weekly truck payment.
    lease_lines = [l for l in deductions if re.search(r"(?i)\btruck\s+lease\b", l.get("text") or "")]
    mile_lines = [l for l in deductions if re.search(r"(?i)\bcents? per mile\b|per mile charge", l.get("text") or "")]
    out = []
    ref_stmt = {"document": statement_id, "location": "deductions"}

    if not rows:
        if lease_lines or mile_lines:
            from difflib import SequenceMatcher
            cands = sorted({(round(SequenceMatcher(None, key, r.driver_key).ratio(), 2), r.driver_name) for r in roster_rows}, reverse=True)
            cands = [c for c in cands if c[0] >= 0.75][:3]
            hint = (" Possible roster names (suggestions only — confirm under Driver Registry → Name aliases): "
                    + ", ".join(f"{n} ({int(s * 100)}%)" for s, n in cands)) if cands else ""
            out.append(mk(db, tenant_id, statement_id, driver_id, "ROSTER_DRIVER_NOT_FOUND",
                          f"Driver '{name}' is not on the {ws:%m/%d} roster",
                          f"The statement has truck-lease / per-mile charges but no roster row matches this driver, so they "
                          f"could not be checked against the roster.{hint}",
                          None, None, "MEDIUM", None, [ref_stmt]))
        return out

    # ── R4: weekly truck payment (and proration on STOP/START/swap) ──
    paid_rows = [r for r in rows if r.weekly_payment]
    actual_lease = round(sum(l.get("amount") or 0 for l in lease_lines), 2)
    if paid_rows:
        totals = expected_lease_totals(paid_rows, ws, we)
        if not any(abs(t - actual_lease) <= _EPS for t in totals):
            nearest = min(totals, key=lambda t: abs(t - actual_lease))
            notes = "; ".join(f"{r.unit or '?'} {r.rate_raw or ''} {r.note_raw or ''}".strip() for r in paid_rows)
            if not lease_lines:
                title = "Truck payment missing — the roster says one is due"
            elif nearest == 0:
                title = "Truck payment charged although the roster shows the driver stopped"
            else:
                title = "Truck payment does not match the roster"
            acceptable = ", ".join(f"${t:,.2f}" for t in totals)
            out.append(mk(db, tenant_id, statement_id, driver_id, "R4_TRUCK_PAYMENT_PRORATION", title,
                          f"Roster ({notes}) implies a total truck payment of {acceptable} for the week "
                          f"(more than one value only where the STOP/START day could count for either unit); "
                          f"the statement charged ${actual_lease:,.2f} across {len(lease_lines)} truck-lease line(s).",
                          nearest, actual_lease, "HIGH", None,
                          [ref_stmt] + [{"document": f"Roster {sheet_of[r.roster_id].carrier} {ws:%m/%d} (rev {sheet_of[r.roster_id].revision})",
                                         "location": f"row {r.row_no}"} for r in paid_rows]))
    elif lease_lines and actual_lease > _EPS:
        out.append(mk(db, tenant_id, statement_id, driver_id, "R4_TRUCK_PAYMENT_PRORATION",
                      "Truck payment charged but the roster has no truck payment for this driver",
                      f"The roster rate has no weekly truck payment; the statement charged ${actual_lease:,.2f}.",
                      0.0, actual_lease, "HIGH", None, [ref_stmt]))

    # ── R2: per-mile rate vs roster ──  and ── R3: miles vs odometer ──
    parsed = [(l, _parse_permile_line(l.get("text") or "")) for l in mile_lines]
    parsed = [(l, p) for l, p in parsed if p]
    cpms = {r.cpm for r in rows if r.cpm is not None}
    by_unit = {r.unit_key: r for r in rows if r.unit_key}
    s_miles, s_amount = 0, 0.0
    rate_issues = []
    for l, (qty, rate) in parsed:
        s_miles += qty
        s_amount += (l.get("amount") or 0)
        row = by_unit.get(unit_key(l.get("text"))) if len(rows) > 1 else (rows[0] if rows else None)
        want = row.cpm if (row and row.cpm is not None) else (next(iter(cpms)) if len(cpms) == 1 else None)
        if want is not None and abs(rate - want) > 0.0005:
            rate_issues.append((qty, rate, want, l.get("amount") or 0))
    if rate_issues:
        exp = round(sum(q * w for q, _, w, _ in rate_issues), 2)
        act = round(sum(a for *_, a in rate_issues), 2)
        out.append(mk(db, tenant_id, statement_id, driver_id, "R2_PER_MILE_RATE_MISMATCH",
                      "Per-mile rate differs from the roster rate",
                      "; ".join(f"{q:,} miles charged at ${r:.2f}/mi, roster rate ${w:.2f}/mi" for q, r, w, _ in rate_issues),
                      exp, act, "HIGH", None, [ref_stmt]))
    roster_miles = sum(r.result_miles if r.odo_start is None or r.odo_end is None else (r.odo_end - r.odo_start)
                       for r in rows if (r.result_miles is not None or (r.odo_start is not None and r.odo_end is not None)))
    if parsed and len(parsed) == len(mile_lines) and s_miles != roster_miles:
        rate_used = (s_amount / s_miles) if s_miles else (next(iter(cpms)) if len(cpms) == 1 else None)
        if rate_used is not None:
            texts = [r.note_raw for r in rows if r.note_kind == "TEXT" and r.note_raw]
            sev = "LOW" if texts else "HIGH"
            note = (f" The roster has a note on this driver: “{'; '.join(texts)[:200]}” — please check whether it explains the difference."
                    if texts else " The roster has no note explaining it.")
            out.append(mk(db, tenant_id, statement_id, driver_id, "R3_LEASE_MILES_VS_ODOMETER",
                          "Per-mile lease miles differ from the roster odometer miles",
                          f"Statement charged {s_miles:,} miles; roster odometer (end − start) shows {roster_miles:,}. "
                          f"Difference {s_miles - roster_miles:+,} miles at ${rate_used:.2f}/mi.{note}",
                          round(roster_miles * rate_used, 2), round(s_amount, 2), sev, None,
                          [ref_stmt] + [{"document": f"Roster {sheet_of[r.roster_id].carrier} {ws:%m/%d} (rev {sheet_of[r.roster_id].revision})",
                                         "location": f"row {r.row_no}"} for r in rows]))
    elif not mile_lines and any((r.result_miles or 0) > 0 and r.cpm for r in rows):
        exp = round(sum((r.per_mile_charge if r.per_mile_charge is not None else (r.result_miles or 0) * (r.cpm or 0)) for r in rows), 2)
        out.append(mk(db, tenant_id, statement_id, driver_id, "R3_LEASE_MILES_VS_ODOMETER",
                      "Per-mile lease charge missing — the roster shows miles driven",
                      f"The roster shows {roster_miles:,} miles at the roster rate (${exp:,.2f}) but the statement has no per-mile charge line.",
                      exp, 0.0, "HIGH", None, [ref_stmt]))
    return out
