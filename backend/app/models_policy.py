# ───── Universal Engine + Per-Company Policy schema (Phase 1) ─────
# Per the spec: the audit MECHANISM is one shared codebase for every tenant;
# every number (a rate, a fixed-charge amount, an escrow target, a debt-recovery
# cap...) lives here, per tenant, never hardcoded. "company_*" in the spec ==
# "tenant" in this codebase — kept as tenant_id (String, FK -> tenants.id) to
# match the rest of the schema (models.py) rather than introducing a parallel
# "company" concept.
#
# driver_id / statement_id below are plain strings, NOT real foreign keys yet:
# drivers and statements currently live inside TenantData.payload (the JSON
# blob), not as their own tables. They reference the same ids the frontend
# already generates (e.g. "d_xxx", "ST-001"). Promoting drivers/statements to
# real relational tables is a later phase (Statement Parser Adapter / Universal
# Audit Engine), not part of this one.
from sqlalchemy import Column, Integer, String, Boolean, Float, DateTime, ForeignKey, Text, JSON, Date, LargeBinary, UniqueConstraint
from datetime import datetime
from app.database import Base


class CompanyDriverCategory(Base):
    """Rule 1/2/13: payment formula per driver category, versioned by effective date."""
    __tablename__ = "company_driver_categories"
    id                  = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id           = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    category_name       = Column(String, nullable=False)          # free text, e.g. "Company Driver", "Lease", "Owner-Operator"
    payment_method      = Column(String, nullable=False)          # per_mile | percentage | flat
    rate_value          = Column(Float, nullable=False)           # cents-per-mile, or percent (0-100), or flat cents
    effective_date_from = Column(Date, nullable=False)
    effective_date_to   = Column(Date, nullable=True)             # null = still in effect
    approved_by         = Column(Integer, ForeignKey("users.id"), nullable=True)
    note                = Column(Text, nullable=True)
    created_at          = Column(DateTime, default=datetime.utcnow)


class CompanyFixedCharge(Base):
    """Rule 3/7/9: recurring weekly charges, pro-rated on mid-period start/stop."""
    __tablename__ = "company_fixed_charges"
    id                  = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id           = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    charge_name         = Column(String, nullable=False)          # e.g. "Truck Lease", "Insurance", "IFTA", "Admin Fee"
    amount              = Column(Float, nullable=False)           # weekly amount, in cents
    applies_to_category = Column(String, nullable=True)           # matches CompanyDriverCategory.category_name, null = all
    proration_enabled   = Column(Boolean, default=True)
    effective_date_from = Column(Date, nullable=False)
    effective_date_to   = Column(Date, nullable=True)
    created_at          = Column(DateTime, default=datetime.utcnow)


class CompanyEscrowPolicy(Base):
    """Rule 8: escrow target + weekly deduction, one row per tenant."""
    __tablename__ = "company_escrow_policy"
    tenant_id              = Column(String, ForeignKey("tenants.id"), primary_key=True)
    target_amount          = Column(Float, nullable=False, default=0)   # cents
    weekly_deduction_amount = Column(Float, nullable=False, default=0)  # cents
    enabled                = Column(Boolean, default=False)
    updated_at             = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CompanyDebtRecoveryPolicy(Base):
    """Rule 5: caps on how fast an advance/debt may be recovered from a single statement."""
    __tablename__ = "company_debt_recovery_policy"
    tenant_id                  = Column(String, ForeignKey("tenants.id"), primary_key=True)
    max_single_week_recovery_pct = Column(Float, nullable=False, default=100)  # % of gross or net, per tenant config
    min_net_pay_floor          = Column(Float, nullable=False, default=0)      # cents
    installment_required_above = Column(Float, nullable=True)                 # cents; null = no installment rule
    updated_at                 = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CompanyMC(Base):
    """Rule 7: MC/unit list, grouped for reconciling a fixed charge split across several MC statements."""
    __tablename__ = "company_mc_list"
    id                  = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id           = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    mc_name             = Column(String, nullable=False)
    reconciliation_group = Column(String, nullable=True)   # charges across MCs with the same group get summed together
    created_at          = Column(DateTime, default=datetime.utcnow)


class CompanyDriverException(Base):
    """Rule 14: admin-approved exceptions to the standard category rate — never auto-flagged."""
    __tablename__ = "company_driver_exceptions"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id       = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id       = Column(String, nullable=False, index=True)   # id from the tenant's driver list (JSON blob)
    rate_value      = Column(Float, nullable=False)
    reason          = Column(Text, nullable=True)
    approved_by     = Column(Integer, ForeignKey("users.id"), nullable=True)
    effective_date  = Column(Date, nullable=False)
    created_at      = Column(DateTime, default=datetime.utcnow)


class AuditAlert(Base):
    """Every rule violation — never auto-explained, only ever closed by a human response (Rule 12).
    Field shape follows the Knowledge Base v2 §5 alert spec: tenant_id, period,
    rule_id (rule_code), driver_id, statement_id, charge/balance type is folded
    into title/description, expected/actual/delta, source_refs, and status."""
    __tablename__ = "audit_alerts"
    id                  = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id           = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    statement_id        = Column(String, nullable=False, index=True)
    driver_id           = Column(String, nullable=True, index=True)
    period              = Column(String, nullable=True)          # the statement's own period (e.g. "2026-11-16..2026-11-22"), for cross-period reporting without re-joining statements
    rule_code           = Column(String, nullable=False)        # e.g. "RULE_02_METHOD_MISMATCH"
    title               = Column(String, nullable=False)
    description         = Column(Text, nullable=True)
    expected_value      = Column(Float, nullable=True)
    actual_value        = Column(Float, nullable=True)
    delta               = Column(Float, nullable=True)           # actual - expected, precomputed so a report/sort never has to re-derive it
    severity            = Column(String, nullable=False, default="MEDIUM")   # CRITICAL | HIGH | MEDIUM | LOW
    # Knowledge Base §5.6: a finding's lifecycle is now a two-step, two-person
    # flow — OPEN -> PENDING_RESOLUTION (one person proposes + cites evidence)
    # -> RESOLVED (a DIFFERENT authorized person approves). A rejected
    # proposal returns to OPEN with its reason kept in AlertResolutionLog.
    # EXPLAINED is kept only as a lighter-weight, single-step annotation (a
    # note that doesn't close the finding) — it never bypasses the
    # maker-checker requirement for actually RESOLVING a finding.
    status              = Column(String, nullable=False, default="OPEN")     # OPEN | PENDING_RESOLUTION | APPROVED_AWAITING_PAYMENT | EXPLAINED | RESOLVED
    # Knowledge Base §5/§7: every finding must say exactly which uploaded
    # document/section it came from — a list of {"document": ..., "location": ...}.
    source_refs         = Column(JSON, nullable=True)
    accountant_response = Column(Text, nullable=True)
    resolved_by         = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at          = Column(DateTime, default=datetime.utcnow)
    resolved_at         = Column(DateTime, nullable=True)
    # ── §5.6 maker-checker proposal fields (set by propose-resolution,
    # cleared on approve/reject; the APPROVING user can never equal
    # proposed_by — enforced in the router, not just by convention) ──
    proposed_resolution   = Column(Text, nullable=True)
    proposed_by           = Column(Integer, ForeignKey("users.id"), nullable=True)
    proposed_at           = Column(DateTime, nullable=True)
    proposed_evidence_ids = Column(JSON, nullable=True)   # list[int] of EvidenceDocument.id, human-cited
    # ── §5.7 Audit Finding Priority: raising severity is free (any admin,
    # no reason needed, applied immediately); LOWERING it requires a reason
    # AND a second, different authorized person's approval — modeled the
    # same maker!=checker way as resolution, via these pending_* fields. ──
    pending_severity_downgrade_to     = Column(String, nullable=True)
    pending_severity_downgrade_reason = Column(Text, nullable=True)
    pending_severity_downgrade_by     = Column(Integer, ForeignKey("users.id"), nullable=True)
    pending_severity_downgrade_at     = Column(DateTime, nullable=True)
    # ── §5.13 APPROVED_AWAITING_PAYMENT: a resolution that was approved by the
    # checker but still needs the money to actually move. requires_payment is
    # set by the proposer; on approval the finding parks in
    # APPROVED_AWAITING_PAYMENT (approved_at drives aging/escalation) until a
    # human confirms real payment — never automatic. ──
    requires_payment      = Column(Boolean, nullable=False, default=False)
    approved_at           = Column(DateTime, nullable=True)
    payment_confirmed_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    payment_confirmed_at  = Column(DateTime, nullable=True)
    # AI-drafted plain-language explanation, generated strictly from this
    # alert's own expected/actual numbers + the relevant policy row — never a
    # second opinion on whether the alert is right, and never auto-resolves
    # it (Rule 12: only a human response ever closes an alert). Purely an
    # optional reading aid for the accountant reviewing the queue.
    ai_note             = Column(Text, nullable=True)
    ai_note_generated_at = Column(DateTime, nullable=True)


class AlertResolutionLog(Base):
    """§5.6/§5.7 append-only governance trail — every propose/approve/reject
    transition on a finding's resolution or severity, who did it, and why
    (for a reject or a downgrade). Rows here are never edited or deleted;
    this is what makes "maker != checker" auditable after the fact, not just
    enforced in the moment."""
    __tablename__ = "alert_resolution_log"
    id        = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    alert_id  = Column(Integer, ForeignKey("audit_alerts.id"), nullable=False, index=True)
    # PROPOSE | APPROVE | REJECT | SEVERITY_UPGRADE |
    # SEVERITY_DOWNGRADE_PROPOSE | SEVERITY_DOWNGRADE_APPROVE | SEVERITY_DOWNGRADE_REJECT
    action    = Column(String, nullable=False)
    actor_id  = Column(Integer, ForeignKey("users.id"), nullable=True)
    note      = Column(Text, nullable=True)
    at        = Column(DateTime, default=datetime.utcnow)


class EvidenceDocument(Base):
    """Knowledge Base §5.10 Evidence Registry — generic supporting documents
    (a lease contract, an email, a screenshot — NOT the parsed DataTruck
    statements themselves, which stay in StatementRawSection) that a human
    explicitly attaches to a finding or driver as proof.

    Content-addressed by SHA-256 computed server-side from the actual bytes
    (never trusts a client-supplied hash — that would let a malicious client
    claim a file is identical when it isn't, defeating the whole point of the
    integrity check). An identical re-upload (same hash, same tenant) is
    blocked outright. The original row is NEVER edited or deleted once
    created (§5.10: "asl hujjat hech qachon o'chirilmaydi/tahrirlanmaydi") —
    there is deliberately no UPDATE endpoint for this table anywhere in the
    API. A genuinely new version is always a brand-new row that points back
    at what it supersedes via supersedes_evidence_id, with review_required
    set so a human re-confirms every existing link to the old version still
    holds, rather than the system silently assuming it does."""
    __tablename__ = "evidence_documents"
    id                      = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id               = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    filename                = Column(String, nullable=False)
    content_type            = Column(String, nullable=True)
    size_bytes              = Column(Integer, nullable=False)
    sha256_hash             = Column(String(64), nullable=False, index=True)
    content                 = Column(LargeBinary, nullable=False)
    uploaded_by             = Column(Integer, ForeignKey("users.id"), nullable=True)
    uploaded_at             = Column(DateTime, default=datetime.utcnow)
    supersedes_evidence_id  = Column(Integer, ForeignKey("evidence_documents.id"), nullable=True)
    review_required         = Column(Boolean, default=False)   # true only on a row that supersedes an earlier one
    note                    = Column(Text, nullable=True)


class EvidenceLink(Base):
    """A human-made, explicit link from one EvidenceDocument to one finding
    and/or driver — §5.10: "hech qachon avtomatik bog'lanmaydi". Many-to-many:
    one document can support several findings; one finding can cite several
    documents. Unlinking removes only the link row, never the document."""
    __tablename__ = "evidence_links"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    evidence_id = Column(Integer, ForeignKey("evidence_documents.id"), nullable=False, index=True)
    alert_id    = Column(Integer, ForeignKey("audit_alerts.id"), nullable=True, index=True)
    driver_id   = Column(String, nullable=True, index=True)
    linked_by   = Column(Integer, ForeignKey("users.id"), nullable=True)
    linked_at   = Column(DateTime, default=datetime.utcnow)
    note        = Column(Text, nullable=True)


class EvidenceAccessLog(Base):
    """§5.10: "har bir ko'rish/yuklab olish log qilinadi" — append-only
    record of who viewed or downloaded which evidence document, and when."""
    __tablename__ = "evidence_access_log"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    evidence_id = Column(Integer, ForeignKey("evidence_documents.id"), nullable=False, index=True)
    user_id     = Column(Integer, ForeignKey("users.id"), nullable=True)
    action      = Column(String, nullable=False)   # VIEW | DOWNLOAD
    at          = Column(DateTime, default=datetime.utcnow)


class CompanyChargeTypeWhitelist(Base):
    """R11: known Deduction/Other-Pay type labels per tenant. Anything that
    shows up in a statement and isn't here is a distinct finding needing
    accountant confirmation — never silently accepted. Confirming a new type
    adds it here, shrinking future noise automatically (per spec: a standing,
    recurring check, not a one-off pass)."""
    __tablename__ = "company_charge_type_whitelist"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id    = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    section_type = Column(String, nullable=False)   # deductions | other_pay | balances
    charge_label = Column(String, nullable=False)   # normalized charge name (see audit_engine._charge_name)
    approved_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at   = Column(DateTime, default=datetime.utcnow)


class StatementRawSection(Base):
    """Rule 4/11: a statement parsed into its own Earnings/Deductions/Other Pay/Balances sections —
    every audit check reads only from the section it concerns, never the whole raw statement text."""
    __tablename__ = "statement_raw_sections"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id       = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    statement_id    = Column(String, nullable=False, index=True)
    driver_id       = Column(String, nullable=True, index=True)  # plain string, not a real FK yet — drivers live in TenantData.payload (JSON blob), not their own table
    section_type    = Column(String, nullable=False)   # earnings | deductions | other_pay | balances
    raw_text        = Column(Text, nullable=True)
    structured_json = Column(JSON, nullable=True)
    created_at      = Column(DateTime, default=datetime.utcnow)


# ───── Phase 5 governance: balance history, driver registry, payments ─────

class DriverBalanceHistory(Base):
    """Knowledge Base §5.1 — append-only weekly record of every Balances-section
    value per driver and balance type. Rows are NEVER updated or deleted (no
    endpoint exists that could). A corrected re-upload of the same statement
    appends a new revision pointing at the row it supersedes. delta is vs the
    previous recorded value for the same driver+type from a DIFFERENT
    statement; the system only flags a change, it never invents a reason."""
    __tablename__ = "driver_balance_history"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id      = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id      = Column(String, nullable=False, index=True)
    statement_id   = Column(String, nullable=False, index=True)
    period         = Column(String, nullable=True)
    balance_type   = Column(String, nullable=False, index=True)   # normalized: escrow | loan | short term loan | ...
    amount         = Column(Float, nullable=False)
    previous_amount = Column(Float, nullable=True)
    delta          = Column(Float, nullable=True)                 # amount - previous_amount; null = no earlier value on file
    spans_gap      = Column(Boolean, nullable=False, default=False)  # True when weeks are missing between the two statements (§5.5)
    revision       = Column(Integer, nullable=False, default=1)
    supersedes_id  = Column(Integer, ForeignKey("driver_balance_history.id"), nullable=True)
    recorded_at    = Column(DateTime, default=datetime.utcnow)


class DriverAlias(Base):
    """§5.2 — permanent, human-confirmed alias table. Statements spell a driver
    many ways (JOHN SMITH / SMITH, JOHN / John Smith LLC); an alias row is
    only ever created by an explicit human confirmation, never by the matcher."""
    __tablename__ = "driver_aliases"
    __table_args__ = (UniqueConstraint("tenant_id", "alias_normalized", name="uq_driver_alias_tenant_norm"),)
    id               = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id        = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id        = Column(String, nullable=False, index=True)
    alias_raw        = Column(String, nullable=False)
    alias_normalized = Column(String, nullable=False)
    confirmed_by     = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at       = Column(DateTime, default=datetime.utcnow)


class DriverRegistry(Base):
    """§5.3 Driver Master Registry. One row per driver_id per tenant.
    Status: ACTIVE | INACTIVE | PENDING. INACTIVE never deletes anything —
    history, balances and findings all stay."""
    __tablename__ = "driver_registry"
    __table_args__ = (UniqueConstraint("tenant_id", "driver_id", name="uq_driver_registry_tenant_driver"),)
    id                = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id         = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id         = Column(String, nullable=False, index=True)
    display_name      = Column(String, nullable=True)
    status            = Column(String, nullable=False, default="PENDING")
    created_at        = Column(DateTime, default=datetime.utcnow)
    status_changed_at = Column(DateTime, default=datetime.utcnow)


class DriverStatusLog(Base):
    """§5.3 — append-only log of every status transition (the same driver_id
    is reused on reactivation; every change is recorded here automatically)."""
    __tablename__ = "driver_status_log"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id   = Column(String, nullable=False, index=True)
    from_status = Column(String, nullable=True)
    to_status   = Column(String, nullable=False)
    changed_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    reason      = Column(Text, nullable=True)
    at          = Column(DateTime, default=datetime.utcnow)


class StatementPayment(Base):
    """§5.13 — PAID is a historical fact. Only PAID rows exist (no row =
    unpaid). Once written it is never changed, reverted or deleted; a re-audit
    of a PAID statement adds a separate ADJUSTMENT_REQUIRED finding instead."""
    __tablename__ = "statement_payments"
    __table_args__ = (UniqueConstraint("tenant_id", "statement_id", name="uq_statement_payment_tenant_stmt"),)
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    statement_id = Column(String, nullable=False, index=True)
    amount      = Column(Float, nullable=True)
    paid_at     = Column(DateTime, default=datetime.utcnow)
    recorded_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    note        = Column(Text, nullable=True)


class FindingPayment(Base):
    """§5.14 — append-only partial-payment ledger for one finding. Each row is
    a payment an accountant individually confirmed; cumulative totals are
    always derived from these rows, never stored as a mutable number."""
    __tablename__ = "finding_payments"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    alert_id    = Column(Integer, ForeignKey("audit_alerts.id"), nullable=False, index=True)
    amount      = Column(Float, nullable=False)
    recorded_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    recorded_at = Column(DateTime, default=datetime.utcnow)
    note        = Column(Text, nullable=True)


class SettlementDecision(Base):
    """§5.4 — a money-affecting decision about a driver's leftover balance
    (refund / write-off / adjustment). Two-person rule: the proposer can never
    be the approver. Rows are never edited or deleted — PENDING moves once to
    APPROVED or REJECTED (terminal); a changed mind is a NEW proposal."""
    __tablename__ = "settlement_decisions"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id     = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    driver_id     = Column(String, nullable=False, index=True)
    decision_type = Column(String, nullable=False)           # REFUND | WRITE_OFF | ADJUSTMENT
    balance_type  = Column(String, nullable=True)            # e.g. ESCROW, LOAN
    amount        = Column(Float, nullable=False)
    reason        = Column(Text, nullable=False)
    evidence_ids  = Column(JSON, nullable=True)
    status        = Column(String, nullable=False, default="PENDING", index=True)   # PENDING | APPROVED | REJECTED
    proposed_by   = Column(Integer, ForeignKey("users.id"), nullable=False)
    proposed_at   = Column(DateTime, default=datetime.utcnow)
    decided_by    = Column(Integer, ForeignKey("users.id"), nullable=True)
    decided_at    = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)


class OffboardingAlert(Base):
    """§5.11 — raised for the company admins when a user who still has pending
    maker work (findings awaiting review, settlement decisions) is suspended.
    The pending work is NOT auto-approved or auto-rejected and proposed_by is
    never rewritten; this row only makes sure a human notices."""
    __tablename__ = "offboarding_alerts"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id       = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id         = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    user_name       = Column(String, nullable=True)
    pending_findings    = Column(Integer, default=0)
    pending_settlements = Column(Integer, default=0)
    created_by      = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at      = Column(DateTime, default=datetime.utcnow)
    status          = Column(String, nullable=False, default="OPEN")   # OPEN | ACKNOWLEDGED
    acknowledged_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    acknowledged_at = Column(DateTime, nullable=True)


class AllocationReversal(Base):
    """§5.9 — a wrongly recorded payment allocation is NEVER edited or deleted.
    Instead a separate, reasoned reversal is proposed and needs a second person's
    approval (maker != checker). When approved, the payment stops counting toward
    the finding's total and the overpayment pool is re-synced in the SAME transaction.
    The original FindingPayment row stays untouched forever."""
    __tablename__ = "allocation_reversals"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id     = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    payment_id    = Column(Integer, ForeignKey("finding_payments.id"), nullable=False, index=True)
    alert_id      = Column(Integer, ForeignKey("audit_alerts.id"), nullable=False, index=True)
    amount        = Column(Float, nullable=False)             # snapshot of the payment at proposal time
    reason        = Column(Text, nullable=False)
    status        = Column(String, nullable=False, default="PENDING", index=True)   # PENDING | APPROVED | REJECTED
    proposed_by   = Column(Integer, ForeignKey("users.id"), nullable=False)
    proposed_at   = Column(DateTime, default=datetime.utcnow)
    decided_by    = Column(Integer, ForeignKey("users.id"), nullable=True)
    decided_at    = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)


class EvidenceAllocation(Base):
    """§5.8 split matching — one real payment document may cover several findings.
    A human states the payment's total once (declared_total, fixed for that document)
    and explicitly allocates parts of it; the server guarantees the allocations never
    add up to more than that total. Rows are never edited or deleted: a wrong
    allocation is voided through a maker-checker step (status ACTIVE -> VOID_PENDING
    -> VOID), mirroring §5.9."""
    __tablename__ = "evidence_allocations"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id      = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    evidence_id    = Column(Integer, ForeignKey("evidence_documents.id"), nullable=False, index=True)
    alert_id       = Column(Integer, ForeignKey("audit_alerts.id"), nullable=False, index=True)
    amount         = Column(Float, nullable=False)
    declared_total = Column(Float, nullable=False)
    note           = Column(Text, nullable=True)
    status         = Column(String, nullable=False, default="ACTIVE", index=True)   # ACTIVE | VOID_PENDING | VOID
    created_by     = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at     = Column(DateTime, default=datetime.utcnow)
    void_reason    = Column(Text, nullable=True)
    void_proposed_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    void_decided_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    void_decided_at  = Column(DateTime, nullable=True)
    void_note        = Column(Text, nullable=True)


class RosterWeek(Base):
    """One imported weekly payroll roster sheet ("Payroll Summary": driver, unit, rate
    "$cents/$weekly", START/STOP notes, odometer start/end). Append-only: importing a
    corrected sheet for the same carrier + week creates the next revision; the audit
    uses the latest revision, older ones stay on file."""
    __tablename__ = "roster_weeks"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id     = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    carrier       = Column(String, nullable=False)
    week_start    = Column(Date, nullable=False, index=True)
    week_end      = Column(Date, nullable=False)
    revision      = Column(Integer, nullable=False, default=1)
    sheet_name    = Column(String, nullable=True)
    source_sha256 = Column(String(64), nullable=False, index=True)
    imported_by   = Column(Integer, ForeignKey("users.id"), nullable=True)
    imported_at   = Column(DateTime, default=datetime.utcnow)
    warnings      = Column(JSON, nullable=True)


class RosterRow(Base):
    __tablename__ = "roster_rows"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id    = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    roster_id    = Column(Integer, ForeignKey("roster_weeks.id"), nullable=False, index=True)
    row_no       = Column(Integer, nullable=False)
    driver_name  = Column(String, nullable=False)
    driver_key   = Column(String, nullable=False, index=True)    # governance.normalize_name(driver_name)
    unit         = Column(String, nullable=True)
    unit_key     = Column(String, nullable=True)
    team_solo    = Column(String, nullable=True)
    rate_raw     = Column(String, nullable=True)
    cpm          = Column(Float, nullable=True)                  # dollars per mile, e.g. 0.11
    weekly_payment = Column(Float, nullable=True)                # weekly truck payment, e.g. 900
    note_raw     = Column(Text, nullable=True)
    note_kind    = Column(String, nullable=True)                 # START | STOP | PCODE | TEXT
    note_date    = Column(Date, nullable=True)
    odo_start    = Column(Integer, nullable=True)
    odo_end      = Column(Integer, nullable=True)
    result_miles = Column(Integer, nullable=True)
    per_mile_charge = Column(Float, nullable=True)


class FleetBatch(Base):
    """One imported weekly fleet-charges ledger sheet ("DT # 57 || 1123-11292026"). Append-only: a corrected
    sheet for the same week becomes the next revision; the audit uses the newest revision."""
    __tablename__ = "fleet_batches"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id     = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    week_start    = Column(Date, nullable=False, index=True)
    week_end      = Column(Date, nullable=False)
    dt_number     = Column(Integer, nullable=True)       # the "DT # n" in the sheet name
    revision      = Column(Integer, nullable=False, default=1)
    sheet_name    = Column(String, nullable=True)
    source_sha256 = Column(String(64), nullable=False, index=True)
    imported_by   = Column(Integer, ForeignKey("users.id"), nullable=True)
    imported_at   = Column(DateTime, default=datetime.utcnow)
    warnings      = Column(JSON, nullable=True)


class FleetRow(Base):
    __tablename__ = "fleet_rows"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    batch_id    = Column(Integer, ForeignKey("fleet_batches.id"), nullable=False, index=True)
    row_no      = Column(Integer, nullable=False)
    wo_raw      = Column(String, nullable=True)
    party_name  = Column(String, nullable=False)          # "RESPONSIBLE PARTY" as written
    party_key   = Column(String, nullable=False, index=True)
    charge      = Column(Float, nullable=True)
    refund      = Column(Float, nullable=True)
    post_date   = Column(Date, nullable=True)
    pay_method  = Column(String, nullable=True)
    applied_raw = Column(String, nullable=True)
    applied_kind = Column(String, nullable=False, default="NONE")   # BATCH | NEXT | NONE | OTHER
    applied_dt  = Column(Integer, nullable=True)
    note_raw    = Column(String, nullable=True)


class FleetPartyNote(Base):
    """§2.2 ('auditor, not a fortune-teller'): a fleet-ledger 'RESPONSIBLE PARTY' that never matches any
    driver (an office/claims handler, a broker, a shared placeholder name) is never silently guessed at or
    silently left unmatched forever — an admin records ONCE what it actually is, and every later week
    recognizes the same party automatically instead of asking again."""
    __tablename__ = "fleet_party_notes"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id   = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    party_key   = Column(String, nullable=False, index=True)
    party_name  = Column(String, nullable=False)
    note        = Column(String, nullable=False)
    created_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at  = Column(DateTime, default=datetime.utcnow)
