# ───── Universal Audit Engine (Phase 3) ─────
#
# Aligned against "Jeff Accountant — Audit Engine Knowledge Base v2": a
# consolidated spec distilled from two weeks of the platform owner's own
# hands-on manual audits. That document is authoritative — §1.1's rule is
# followed throughout: the MECHANISM below is identical for every tenant;
# every NUMBER it checks against (a rate %, a fixed-charge amount, an escrow
# target, a debt-recovery cap...) comes from that tenant's own Policy rows,
# never hardcoded.
#
# §2.2 ("You are an Auditor, not a fortune-teller") governs every rule here:
# compare actual data strictly against the configured expectation; if they
# differ beyond tolerance, raise a structured alert with the exact expected
# value, the exact actual value, and the gap — and stop there. Never guess,
# infer, or suggest a justification for a deviation. Only a human response
# (via PATCH /api/policy/alerts/{id}) ever closes one (Rule 12).
#
# §2.3 governs section handling: Deductions/Other Pay = already applied this
# week; Balances = pending/outstanding, not yet applied. These are never
# conflated — a charge appearing in Balances is not "the same charge, just
# also recorded as owed", it is a structurally different kind of fact.
#
# NOTE: R2/R3/R4 now run from an imported weekly roster (app/roster.py). The note below is kept for R8/R9.
# Honesty note on scope — rules from the Knowledge Base NOT yet implemented,
# and why: R2 (per-mile CPM check) and R3 (lease/odometer cross-check) need a
# per-period odometer/mileage roster import this codebase doesn't have yet.
# R4 (fixed-charge proration on mid-week stop/start/swap) needs a driver
# roster with stop/start dates, cross-corroborated against the statement's
# own deduction-line date annotations — same missing import. R8 (fleet-ledger
# tag-batch reconciliation) needs a fleet/maintenance ledger import with
# fuzzy driver-name matching. R9 (mixed payment-method) is partially covered
# by R1 below (rate-consistency) but needs real per-driver category/rate data
# populated in CompanyDriverCategory to run for real. Building any of these
# against invented roster/ledger formats would be exactly the kind of
# unverified guess §2.2 forbids — they're next once that sample data exists.
import re
from datetime import datetime, timedelta
from sqlalchemy.orm import Session

from app import models, models_policy as mp

_CHARGE_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z /\-]{2,40}")
_SALARY_ADJ_KEYWORDS = ("salary adjustment", "advance recovery", "debt recovery", "prior week recovery", "loan")
_ESCROW_KEYWORDS = ("escrow",)


def _charge_name(line_text: str) -> str | None:
    """Best-effort 'what is this line about' key — the charge-type label a
    tenant's whitelist (R11) and any name-based matching is keyed on. Never a
    free substring search across the whole statement (§2.3)."""
    m = _CHARGE_NAME_RE.match((line_text or "").strip())
    if not m:
        return None
    return re.sub(r"\s+", " ", m.group(0)).strip().lower()


def _is_cash_advance(line_text: str) -> bool:
    return (line_text or "").strip().lower().startswith("cash advance")


def _load_sections(db: Session, tenant_id: str, statement_id: str) -> dict:
    rows = db.query(mp.StatementRawSection).filter(
        mp.StatementRawSection.tenant_id == tenant_id,
        mp.StatementRawSection.statement_id == statement_id,
    ).all()
    out = {"earnings": [], "deductions": [], "other_pay": [], "balances": [], "net_pay": None,
           "header": {}, "section_totals": {}}
    for r in rows:
        sj = r.structured_json or {}
        if r.section_type == "header":
            out["header"] = sj.get("header", {})
            out["section_totals"] = sj.get("sectionTotals", {})
            continue
        out[r.section_type] = sj.get("rows", [])
        if sj.get("netPay") is not None:
            out["net_pay"] = sj["netPay"]
    return out


def _period_str(header: dict) -> str | None:
    ps, pe = header.get("period_start"), header.get("period_end")
    if ps and pe:
        return f"{ps}..{pe}"
    return ps or pe


def _avg_recent_net_pay(db: Session, tenant_id: str, driver_id: str, exclude_statement_id: str, n: int = 4) -> float | None:
    """R5's cap is against 'demonstrated weekly pay capacity', not gross —
    averages this driver's last n statements' own stated Net Pay header
    figure (excluding the statement currently being audited)."""
    if not driver_id:
        return None
    rows = db.query(mp.StatementRawSection).filter(
        mp.StatementRawSection.tenant_id == tenant_id,
        mp.StatementRawSection.driver_id == driver_id,
        mp.StatementRawSection.section_type == "header",
        mp.StatementRawSection.statement_id != exclude_statement_id,
    ).order_by(mp.StatementRawSection.created_at.desc()).limit(n).all()
    values = [(r.structured_json or {}).get("header", {}).get("net_pay") for r in rows]
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _mk_alert(db, tenant_id, statement_id, driver_id, rule_code, title, description,
              expected, actual, severity, period=None, source_refs=None):
    delta = None
    if expected is not None and actual is not None:
        delta = round(actual - expected, 2)
    alert = mp.AuditAlert(
        tenant_id=tenant_id, statement_id=statement_id, driver_id=driver_id,
        rule_code=rule_code, title=title, description=description,
        expected_value=expected, actual_value=actual, delta=delta, severity=severity, status="OPEN",
        period=period, source_refs=source_refs or [],
    )
    db.add(alert)
    return alert


def run_audit_for_statement(db: Session, tenant_id: str, statement_id: str, driver_id: str | None,
                             gross: float | None = None) -> list[mp.AuditAlert]:
    """Runs every implemented rule against one statement's already-parsed
    sections and this tenant's Policy rows. Returns the newly created
    AuditAlert rows (AI notes are NOT generated here — see
    generate_ai_notes_for_alerts, called separately so a slow/failed AI call
    never blocks the audit run itself)."""
    sections = _load_sections(db, tenant_id, statement_id)
    header = sections.get("header") or {}
    period = _period_str(header)
    new_alerts: list[mp.AuditAlert] = []

    def ref(section_type: str) -> list:
        return [{"document": statement_id, "location": section_type}]

    # Clear this statement's previous OPEN alerts before re-running — a
    # re-audit (e.g. after a corrected re-import) should reflect the current
    # data, not pile up stale duplicates. EXPLAINED/RESOLVED alerts (a human
    # already looked at them) are left untouched on purpose.
    db.query(mp.AuditAlert).filter(
        mp.AuditAlert.tenant_id == tenant_id,
        mp.AuditAlert.statement_id == statement_id,
        mp.AuditAlert.status == "OPEN",
    ).delete()

    # ── R5 — Lump-sum debt recovery vs. installment rule. Cap is against the
    # driver's demonstrated weekly pay capacity (average of recent statements'
    # own Net Pay), not gross — a lump-sum debt line that would be fine for a
    # high-earning week is not fine for a driver who's been averaging a third
    # of that. Falls back to a flat installment threshold when no history
    # exists yet (new driver / first statement on file). ──
    recovery_policy = db.query(mp.CompanyDebtRecoveryPolicy).filter(mp.CompanyDebtRecoveryPolicy.tenant_id == tenant_id).first()
    if recovery_policy:
        recovery_lines = [l for l in sections["deductions"] if l.get("text") and any(kw in l["text"].lower() for kw in _SALARY_ADJ_KEYWORDS)]
        recovered_total = sum((l.get("amount") or 0) for l in recovery_lines)
        if recovery_lines and recovered_total > 0.01:
            avg_net_pay = _avg_recent_net_pay(db, tenant_id, driver_id, statement_id) if driver_id else None
            cap = None
            if avg_net_pay and recovery_policy.max_single_week_recovery_pct:
                cap = avg_net_pay * (recovery_policy.max_single_week_recovery_pct / 100.0)
            elif gross and recovery_policy.max_single_week_recovery_pct:
                cap = gross * (recovery_policy.max_single_week_recovery_pct / 100.0)   # fallback: no pay history yet
            if cap is not None and recovered_total > cap + 0.01:
                basis = "this driver's recent average net pay" if avg_net_pay else "this statement's gross (no pay history yet)"
                new_alerts.append(_mk_alert(
                    db, tenant_id, statement_id, driver_id,
                    "R5_DEBT_RECOVERY_CAP",
                    "Debt/advance recovered beyond the weekly cap — should be split into installments",
                    f"This statement recovers {recovered_total:.2f} in salary-adjustment/debt-recovery lines in a single "
                    f"week, more than the configured cap of {recovery_policy.max_single_week_recovery_pct}% of {basis} "
                    f"({cap:.2f}). Per policy, this should be split across multiple future statements instead of one lump sum.",
                    cap, recovered_total, "HIGH", period, ref("deductions"),
                ))
            if recovery_policy.installment_required_above and recovered_total > recovery_policy.installment_required_above + 0.01:
                new_alerts.append(_mk_alert(
                    db, tenant_id, statement_id, driver_id,
                    "R5_DEBT_RECOVERY_INSTALLMENT_REQUIRED",
                    "Debt/advance recovery exceeds the flat installment threshold",
                    f"{recovered_total:.2f} was recovered in one statement, above the configured "
                    f"{recovery_policy.installment_required_above:.2f} threshold above which an installment plan is required.",
                    recovery_policy.installment_required_above, recovered_total, "HIGH", period, ref("deductions"),
                ))
            net_pay = sections.get("net_pay") or header.get("net_pay")
            if net_pay is not None and recovery_policy.min_net_pay_floor and net_pay < recovery_policy.min_net_pay_floor:
                new_alerts.append(_mk_alert(
                    db, tenant_id, statement_id, driver_id,
                    "R5_NET_PAY_FLOOR",
                    "Net pay fell below the configured floor after debt recovery",
                    f"Net pay on this statement is {net_pay:.2f}, below the configured minimum floor of "
                    f"{recovery_policy.min_net_pay_floor:.2f}, with {recovered_total:.2f} recovered this week.",
                    recovery_policy.min_net_pay_floor, net_pay, "CRITICAL", period, ref("header"),
                ))

    # ── R6 — Escrow target and weekly top-up, capped at the policy's
    # target_amount: once escrow reaches target, deductions correctly stop
    # (confirmed against real statements), and the net-pay floor waives the
    # week's deduction without being a violation. ──
    escrow_policy = db.query(mp.CompanyEscrowPolicy).filter(mp.CompanyEscrowPolicy.tenant_id == tenant_id, mp.CompanyEscrowPolicy.enabled == True).first()  # noqa: E712
    if escrow_policy and driver_id:
        escrow_lines = [l for l in sections["balances"] if l.get("text") and any(kw in l["text"].lower() for kw in _ESCROW_KEYWORDS)]
        if escrow_lines and escrow_lines[0].get("amount") is not None:
            current_escrow = escrow_lines[0]["amount"]
            prior = db.query(mp.StatementRawSection).filter(
                mp.StatementRawSection.tenant_id == tenant_id,
                mp.StatementRawSection.driver_id == driver_id,
                mp.StatementRawSection.section_type == "balances",
                mp.StatementRawSection.statement_id != statement_id,
            ).order_by(mp.StatementRawSection.created_at.desc()).first()
            if prior:
                prior_rows = (prior.structured_json or {}).get("rows", [])
                prior_escrow = next((r["amount"] for r in prior_rows if r.get("text") and "escrow" in r["text"].lower() and r.get("amount") is not None), None)
                net_pay = sections.get("net_pay") or header.get("net_pay")
                waived = net_pay is not None and recovery_policy and recovery_policy.min_net_pay_floor and net_pay < recovery_policy.min_net_pay_floor
                if prior_escrow is not None and not waived:
                    if escrow_policy.target_amount and prior_escrow >= escrow_policy.target_amount - 0.01:
                        expected = prior_escrow  # already at target — no further deduction expected
                    else:
                        expected = prior_escrow + escrow_policy.weekly_deduction_amount
                        if escrow_policy.target_amount:
                            expected = min(expected, escrow_policy.target_amount)
                    if abs(current_escrow - expected) > max(1.0, expected * 0.02):
                        new_alerts.append(_mk_alert(
                            db, tenant_id, statement_id, driver_id,
                            "R6_ESCROW_TREND",
                            "Escrow balance didn't move as configured",
                            f"Escrow was {prior_escrow:.2f} last period; with a configured weekly deduction of "
                            f"{escrow_policy.weekly_deduction_amount:.2f} (target {escrow_policy.target_amount:.2f}) "
                            f"it should be about {expected:.2f} now, but this statement shows {current_escrow:.2f}.",
                            expected, current_escrow, "MEDIUM", period, ref("balances"),
                        ))

    # ── R7 — Full arithmetic reconciliation. Two independent checks: ──
    # (a) The master identity: Earnings − Deductions + Advances + Reimbursements
    #     + Other Pay = Net Pay, using the statement's OWN stated header
    #     figures. Verified against real statements: some source systems
    #     (confirmed: DataTruck.io) reclassify Cash Advance lines — itemized
    #     under Deductions for visibility, but rolled into the header's
    #     "Advances" bucket instead of "Deductions" — so this identity is
    #     checked against the header's own numbers directly, never
    #     re-derived by re-summing Deductions (that re-derivation is a
    #     separate check below, and deliberately excludes Cash Advance rows
    #     for the same reason).
    if all(k in header for k in ("earnings", "deductions", "net_pay")):
        expected_net = (header.get("earnings", 0) - header.get("deductions", 0) + header.get("advances", 0)
                        + header.get("reimbursements", 0) + header.get("other_pay", 0))
        actual_net = header["net_pay"]
        if abs(expected_net - actual_net) > 0.02:
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id,
                "R7_NET_PAY_IDENTITY",
                "Earnings − Deductions + Advances + Reimbursements + Other Pay ≠ Net Pay",
                f"Computed from this statement's own header figures: {header.get('earnings',0):.2f} − "
                f"{header.get('deductions',0):.2f} + {header.get('advances',0):.2f} + "
                f"{header.get('reimbursements',0):.2f} + {header.get('other_pay',0):.2f} = {expected_net:.2f}, "
                f"but the statement states Net Pay: {actual_net:.2f}.",
                expected_net, actual_net, "CRITICAL", period, ref("header"),
            ))

    # (b) Deductions line items (excluding Cash Advance) should sum to the
    #     statement's own stated Deductions header figure.
    header_deductions = header.get("deductions")
    if header_deductions is not None:
        ded_sum_excl_ca = sum(
            (l.get("amount") or 0) for l in sections["deductions"]
            if l.get("amount") is not None and not _is_cash_advance(l.get("text", ""))
        )
        if abs(ded_sum_excl_ca - header_deductions) > 0.02:
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id,
                "R7_DEDUCTIONS_HEADER_MISMATCH",
                "Deductions line items don't add up to the statement's own stated total",
                f"Summing this statement's Deductions line items (excluding Cash Advance rows, which the "
                f"carrier excludes from this header figure) gives {ded_sum_excl_ca:.2f}, but the statement "
                f"states Deductions: {header_deductions:.2f}. A line may have been missed, misfiled, or the "
                f"source statement itself doesn't add up.",
                header_deductions, ded_sum_excl_ca, "HIGH", period, ref("deductions"),
            ))

    # (c) Fuel/Toll deduction line vs that statement's own Fuel/Toll
    #     Transactions sub-ledger total — two independently-presented figures
    #     for the same thing, compared without ever cross-searching free text.
    section_totals = sections.get("section_totals") or {}
    for label, log_key in (("fuel", "fuel_log"), ("toll", "toll_log")):
        subledger_total = section_totals.get(log_key)
        if subledger_total is None:
            continue
        ded_line_total = sum(
            (l.get("amount") or 0) for l in sections["deductions"]
            if l.get("text") and l["text"].strip().lower().startswith(label) and l.get("amount") is not None
        )
        if ded_line_total > 0 and abs(ded_line_total - subledger_total) > 0.02:
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id,
                f"R7_{label.upper()}_SUBLEDGER_MISMATCH",
                f"{label.title()} deduction doesn't match its own {label} transaction sub-ledger",
                f"The Deductions section charges {ded_line_total:.2f} for {label}, but this statement's own "
                f"{label.title()} Transactions table totals {subledger_total:.2f}.",
                subledger_total, ded_line_total, "MEDIUM", period, ref(log_key),
            ))

    # ── R10 — Non-escrow balance monitoring. Every Balances line that is NOT
    # the recurring Escrow line gets rolled up per driver (informational, no
    # alert by itself) — EXCEPT a negative amount under what should be a
    # positive balance type, which is itself worth a flag (possible sign
    # error). ──
    non_escrow_balances = [l for l in sections["balances"]
                            if l.get("text") and not any(kw in l["text"].lower() for kw in _ESCROW_KEYWORDS)]
    for l in non_escrow_balances:
        if l.get("amount") is not None and l["amount"] < -0.01:
            name = _charge_name(l["text"]) or l["text"]
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id,
                "R10_NEGATIVE_BALANCE_SIGN",
                f"Negative amount under balance type '{name}' — possible sign error",
                f"'{l['text']}' shows a negative balance ({l['amount']:.2f}) under a type that is normally "
                f"positive (an amount owed TO the driver). Worth a look before treating it as correct.",
                0, l["amount"], "LOW", period, ref("balances"),
            ))

    # ── R11 — New/unrecognized charge-type detection. Standing, recurring
    # check: a per-tenant whitelist (set up by the Company Admin, or grown
    # automatically as types are confirmed) names every known Deduction/Other
    # Pay label. Anything else needs accountant confirmation before it's
    # silently trusted. ──
    whitelist_rows = db.query(mp.CompanyChargeTypeWhitelist).filter(mp.CompanyChargeTypeWhitelist.tenant_id == tenant_id).all()
    if whitelist_rows:   # only runs once a tenant has actually set one up — an empty whitelist would flag everything, which isn't useful
        whitelist = {(w.section_type, w.charge_label) for w in whitelist_rows}
        for section_type in ("deductions", "other_pay"):
            seen = set()
            for l in sections[section_type]:
                name = _charge_name(l.get("text", ""))
                if not name or name in seen:
                    continue
                seen.add(name)
                if (section_type, name) not in whitelist:
                    new_alerts.append(_mk_alert(
                        db, tenant_id, statement_id, driver_id,
                        "R11_UNRECOGNIZED_CHARGE_TYPE",
                        f"Unrecognized charge type: '{name}'",
                        f"'{l['text']}' uses a charge-type label not yet on this company's approved list for "
                        f"{section_type.replace('_',' ')}. Confirm what it is, whether the amount is standard, "
                        f"and whether there's a backing document — then it can be added to the whitelist.",
                        None, l.get("amount"), "LOW", period, ref(section_type),
                    ))

    # ── R12 — Unexplained balance change (§5.1/§5.5). Escrow is judged by R6
    # (against its configured weekly deduction + target), so it's excluded
    # here to avoid double-flagging. Every other balance type that moved
    # since the last statement on file is flagged — the system never invents
    # a reason; a human has to respond. Loan-type INCREASES are the highest
    # priority (§5.5: a rising loan always needs confirmation, there's no
    # "expected" increase). ──
    if driver_id:
        moved = db.query(mp.DriverBalanceHistory).filter(
            mp.DriverBalanceHistory.tenant_id == tenant_id,
            mp.DriverBalanceHistory.driver_id == driver_id,
            mp.DriverBalanceHistory.statement_id == statement_id,
            mp.DriverBalanceHistory.delta.isnot(None),
            mp.DriverBalanceHistory.balance_type != "escrow",
        ).order_by(mp.DriverBalanceHistory.id.asc()).all()
        latest_by_type = {}
        for h in moved:
            latest_by_type[h.balance_type] = h   # latest revision wins
        for btype, h in latest_by_type.items():
            if abs(h.delta) <= 0.005:
                continue
            is_loan = "loan" in btype
            sev = "HIGH" if (is_loan and h.delta > 0) else ("MEDIUM" if h.delta > 0 else "LOW")
            gap_note = (" Note: there are missing weeks between this statement and the previous one on file, "
                        "so this change may span more than one week — no weekly figure was estimated."
                        if h.spans_gap else "")
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id,
                "R12_UNEXPLAINED_BALANCE_CHANGE",
                f"Balance '{btype}' changed by {h.delta:+.2f} — needs an explanation",
                f"The '{btype}' balance went from {h.previous_amount:.2f} to {h.amount:.2f} "
                f"({h.delta:+.2f}) since the previous statement on file. No explanation has been recorded.{gap_note}",
                h.previous_amount, h.amount, sev, period, ref("balances"),
            ))

    # ── R2 / R3 / R4 — roster-based checks (per-mile rate, lease miles vs odometer, truck payment
    # and its STOP/START/swap proration). Only runs when a roster for this statement's week has been
    # imported; without one these checks simply could not run (never reported as "all clear"). ──
    from app import roster as _roster
    new_alerts.extend(_roster.roster_findings(db, tenant_id, statement_id, driver_id, header,
                                              sections.get("deductions") or [], _mk_alert))

    # ── R8 — fleet-ledger ↔ statement: every ledger row tagged for this batch must be a Deductions (charge) /
    # Other Pay (refund) line, never only inside Balances. Runs only when a ledger for this week was imported. ──
    from app import fleet as _fleet
    new_alerts.extend(_fleet.fleet_findings(db, tenant_id, statement_id, driver_id, header, sections, _mk_alert))

    # Don't re-raise a finding a human has already moved past: if an identical
    # finding (same rule, driver, title and amount) already exists in any
    # non-OPEN state for this statement (PENDING_RESOLUTION, APPROVED_AWAITING_PAYMENT,
    # EXPLAINED, RESOLVED), the new twin is dropped — otherwise every re-audit
    # would silently undo the maker-checker work already done on it.
    kept = []
    for a in new_alerts:
        twin = db.query(mp.AuditAlert).filter(
            mp.AuditAlert.tenant_id == tenant_id, mp.AuditAlert.statement_id == statement_id,
            mp.AuditAlert.rule_code == a.rule_code, mp.AuditAlert.driver_id == a.driver_id,
            mp.AuditAlert.title == a.title, mp.AuditAlert.status != "OPEN",
        ).all()
        if any(((t.actual_value is None and a.actual_value is None) or
                (t.actual_value is not None and a.actual_value is not None and abs(t.actual_value - a.actual_value) < 0.005))
               for t in twin):
            db.expunge(a)
        else:
            kept.append(a)
    new_alerts = kept

    # §5.13: a statement already marked PAID stays PAID — its original payment
    # record is never touched. If the re-check still finds problems, a
    # separate ADJUSTMENT_REQUIRED finding is added next to it.
    paid = db.query(mp.StatementPayment).filter(
        mp.StatementPayment.tenant_id == tenant_id, mp.StatementPayment.statement_id == statement_id).first()
    if paid and new_alerts:
        already = db.query(mp.AuditAlert).filter(
            mp.AuditAlert.tenant_id == tenant_id, mp.AuditAlert.statement_id == statement_id,
            mp.AuditAlert.rule_code == "ADJUSTMENT_REQUIRED", mp.AuditAlert.status != "OPEN").first()
        if not already:
            new_alerts.append(_mk_alert(
                db, tenant_id, statement_id, driver_id, "ADJUSTMENT_REQUIRED",
                "Statement was already PAID — re-check found issues that need an adjustment decision",
                f"This statement was marked PAID on {paid.paid_at:%Y-%m-%d}. That payment record is unchanged. "
                f"The re-check raised {len(new_alerts)} finding(s); each needs a separate adjustment decision "
                f"(an adjustment is not the same thing as the original payment having been wrong).",
                None, None, "HIGH", period, [{"document": statement_id, "location": "payment"}],
            ))

    db.commit()
    for a in new_alerts:
        db.refresh(a)
    return new_alerts


def non_escrow_balance_rollup(db: Session, tenant_id: str, statement_ids: list[str] | None = None) -> list[dict]:
    """R10's actual deliverable per the Knowledge Base §7.5: a plain,
    un-pivoted roll-up — driver, total non-escrow balance — nothing
    cross-tabbed, nothing over-engineered. statement_ids optionally scopes
    this to a specific batch; omitted means every statement currently on
    file for the tenant (caller should scope deliberately per §7.6 — default
    to the current period unless a wider comparison was explicitly asked
    for)."""
    q = db.query(mp.StatementRawSection).filter(
        mp.StatementRawSection.tenant_id == tenant_id,
        mp.StatementRawSection.section_type == "balances",
    )
    if statement_ids:
        q = q.filter(mp.StatementRawSection.statement_id.in_(statement_ids))
    totals: dict[str, float] = {}
    for r in q.all():
        rows = (r.structured_json or {}).get("rows", [])
        total = sum(
            (row.get("amount") or 0) for row in rows
            if row.get("text") and not any(kw in row["text"].lower() for kw in _ESCROW_KEYWORDS)
        )
        key = r.driver_id or r.statement_id
        totals[key] = totals.get(key, 0) + total
    return [{"driverId": k, "totalNonEscrowBalance": round(v, 2)} for k, v in totals.items() if abs(v) > 0.01]


def generate_ai_notes_for_alerts(db: Session, alerts: list[mp.AuditAlert]) -> None:
    """Drafts a short, plain-language note per alert — strictly from that
    alert's own expected/actual numbers and title/description, nothing else.
    Per §2.2, this is a reading aid only: it never proposes a justification
    for the deviation and never resolves the alert. Best-effort: a failed/
    unconfigured AI call just leaves ai_note empty, it never blocks or fails
    the audit run."""
    if not alerts:
        return
    from app.routers.ai import complete
    system = (
        "You are an assistant drafting a short internal note for an accountant reviewing a flagged "
        "trucking-payroll discrepancy. Use ONLY the expected/actual numbers and description given to you. "
        "Never invent a cause, never state a conclusion as fact, never suggest the deviation might be "
        "justified — only describe the gap and what the accountant should check. 2-3 sentences, plain "
        "language, no preamble."
    )
    for alert in alerts:
        user_msg = (
            f"Rule: {alert.rule_code}\nTitle: {alert.title}\nDescription: {alert.description}\n"
            f"Expected: {alert.expected_value}\nActual: {alert.actual_value}\nDelta: {alert.delta}\n"
            f"Severity: {alert.severity}"
        )
        try:
            res = complete(system, user_msg, max_tokens=180, temperature=0.3)
            alert.ai_note = res["answer"]
            alert.ai_note_generated_at = datetime.utcnow()
        except Exception:
            continue  # leave ai_note empty — never block the audit run on this
    db.commit()
