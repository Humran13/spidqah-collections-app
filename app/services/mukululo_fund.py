"""Mukululo fund ledger: Use / Disbursement and the available balance.

Three separate figures, never blurred:

  * GROSS COLLECTED  - what contributors actually gave (official monthly
    totals + live transactions). Never reduced by a disbursement.
  * USED / DISBURSED - ACTIVE ``MukululoDisbursement`` rows.
  * AVAILABLE        - gross collected minus used.

A disbursement never touches a contribution, a contributor/AGM total, a
HistoricalOfficialMonthlyTotal, the historical book layer, banking or any
reconciliation. It only claims, month by month, money that was really
collected (``MukululoDisbursementAllocation``).

Allocation rule (the only one): for a disbursement dated in month M, take
M's available Mukululo first, then walk BACKWARD month by month through
earlier months' availability, stopping when the amount is covered. Months
after M are never touched, and within M only money collected on or before
the disbursement date counts. If real availability is short, nothing is
saved (no negative balance, no promise against future money).

Everything here is integer UGX.
"""
import hashlib
import json
from calendar import month_name
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import extract, func, text

from app.extensions import db
from app.models import (
    AuditAction,
    CollectionType,
    ContributionTransaction,
    FundType,
    HistoricalOfficialMonthlyTotal,
    MukululoDisbursement,
    MukululoDisbursementAllocation,
    TransactionStatus,
)
from app.services.audit import log_audit
from app.services.settings import get_go_live_date
from app.services.totals import collected_fund_total_all_time, live_total, month_bounds


class DisbursementError(Exception):
    """A disbursement could not be recorded/changed (message is user-facing)."""


def _ugx(n: int) -> str:
    return f"UGX {n:,}"


def month_label(year: int, month: int) -> str:
    return f"{month_name[month]} {year}"


# ---------------------------------------------------------------------------
# Collected / allocated figures (bulk queries)
# ---------------------------------------------------------------------------

def collected_by_month() -> dict:
    """{(year, month): gross Mukululo collected} for every month with money.

    = locked historical official Mukululo total + ACTIVE live Mukululo
    transactions dated on/after go-live (same rule as app.services.totals).
    """
    go_live = get_go_live_date()
    out = defaultdict(int)
    for r in HistoricalOfficialMonthlyTotal.query.filter(HistoricalOfficialMonthlyTotal.mukululo_total > 0).all():
        out[(r.year, r.month)] += int(r.mukululo_total)
    rows = (db.session.query(extract("year", ContributionTransaction.date),
                             extract("month", ContributionTransaction.date),
                             func.coalesce(func.sum(ContributionTransaction.amount), 0))
            .filter(ContributionTransaction.status == TransactionStatus.ACTIVE,
                    ContributionTransaction.collection_type == CollectionType.MUKULULO,
                    ContributionTransaction.date >= go_live)
            .group_by(extract("year", ContributionTransaction.date), extract("month", ContributionTransaction.date))
            .all())
    for y, m, total in rows:
        out[(int(y), int(m))] += int(total or 0)
    return dict(out)


def allocated_by_month(exclude_disbursement_id: Optional[int] = None) -> dict:
    """{(year, month): UGX already claimed} by ACTIVE disbursements only
    (a voided disbursement's allocations are released)."""
    q = (db.session.query(MukululoDisbursementAllocation.source_year, MukululoDisbursementAllocation.source_month,
                          func.coalesce(func.sum(MukululoDisbursementAllocation.amount), 0))
         .join(MukululoDisbursement, MukululoDisbursement.id == MukululoDisbursementAllocation.disbursement_id)
         .filter(MukululoDisbursement.status == TransactionStatus.ACTIVE))
    if exclude_disbursement_id is not None:
        q = q.filter(MukululoDisbursement.id != exclude_disbursement_id)
    return {(int(y), int(m)): int(t) for y, m, t in q.group_by(
        MukululoDisbursementAllocation.source_year, MukululoDisbursementAllocation.source_month).all()}


def used_by_month() -> dict:
    """{(year, month): UGX disbursed} by the disbursement's OWN date (ACTIVE only)."""
    rows = (db.session.query(extract("year", MukululoDisbursement.use_date),
                             extract("month", MukululoDisbursement.use_date),
                             func.coalesce(func.sum(MukululoDisbursement.amount), 0))
            .filter(MukululoDisbursement.status == TransactionStatus.ACTIVE)
            .group_by(extract("year", MukululoDisbursement.use_date), extract("month", MukululoDisbursement.use_date))
            .all())
    return {(int(y), int(m)): int(t) for y, m, t in rows}


def gross_collected() -> int:
    return collected_fund_total_all_time(FundType.MUKULULO)


def total_used() -> int:
    t = (db.session.query(func.coalesce(func.sum(MukululoDisbursement.amount), 0))
         .filter(MukululoDisbursement.status == TransactionStatus.ACTIVE).scalar())
    return int(t or 0)


def available_balance() -> int:
    """Gross Mukululo collected minus valid disbursements (all time)."""
    return gross_collected() - total_used()


def summary() -> dict:
    gross, used = gross_collected(), total_used()
    return {"gross": gross, "used": used, "available": gross - used}


def over_allocated_months() -> list:
    """Months where active allocations exceed what is now collected (only
    possible if collections were later corrected). Surfaced, never hidden."""
    collected, allocated = collected_by_month(), allocated_by_month()
    return sorted(((y, m, allocated[(y, m)], collected.get((y, m), 0))
                   for (y, m) in allocated if allocated[(y, m)] > collected.get((y, m), 0)))


# ---------------------------------------------------------------------------
# Allocation plan (preview == save: same function)
# ---------------------------------------------------------------------------

@dataclass
class PlanLine:
    year: int
    month: int
    amount: int
    month_available: int       # available in that month BEFORE this disbursement

    @property
    def label(self):
        return month_label(self.year, self.month)


@dataclass
class AllocationPlan:
    use_date: date
    amount: int
    lines: List[PlanLine] = field(default_factory=list)
    available: int = 0         # genuinely available to a disbursement on use_date
    overall_available: int = 0

    @property
    def allocated(self):
        return sum(l.amount for l in self.lines)

    @property
    def ok(self):
        return self.amount > 0 and self.allocated == self.amount

    @property
    def remaining_after(self):
        return self.overall_available - self.amount if self.ok else self.overall_available

    @property
    def signature(self) -> str:
        blob = json.dumps([self.use_date.isoformat(), self.amount,
                           [(l.year, l.month, l.amount) for l in self.lines]])
        return hashlib.sha256(blob.encode()).hexdigest()[:24]


def validate_use_date(use_date: date, today: Optional[date] = None):
    today = today or date.today()
    if use_date > today:
        raise DisbursementError("The date cannot be in the future. Only money already collected can be used.")


def plan_allocation(use_date: date, amount: int) -> AllocationPlan:
    """Month-by-month funding for a disbursement of ``amount`` on ``use_date``.

    Current month first (only money collected on/before ``use_date``), then
    earlier months backward. Months after the disbursement month are never
    considered. ``plan.ok`` is False when real availability is short; the
    plan then holds the partial lines for explanation only and must not be saved.
    """
    collected = collected_by_month()
    allocated = allocated_by_month()
    key_now = (use_date.year, use_date.month)

    # Within the disbursement month only money collected by the disbursement date counts.
    start, _ = month_bounds(*key_now)
    hist = HistoricalOfficialMonthlyTotal.query.filter_by(year=use_date.year, month=use_date.month).first()
    cap_now = (int(hist.mukululo_total) if hist else 0) + live_total(
        CollectionType.MUKULULO, start=start, end=use_date, go_live_date=get_go_live_date())

    avail = {}
    for key, total in collected.items():
        if key <= key_now:
            avail[key] = max(0, total - allocated.get(key, 0))
    avail[key_now] = max(0, cap_now - allocated.get(key_now, 0))

    plan = AllocationPlan(use_date=use_date, amount=amount,
                          available=sum(avail.values()), overall_available=available_balance())
    need = amount
    for key in sorted(avail, reverse=True):              # newest month first, then backward
        if need <= 0:
            break
        take = min(avail[key], need)
        if take > 0:
            plan.lines.append(PlanLine(key[0], key[1], take, avail[key]))
            need -= take
    return plan


def insufficient_message(plan: AllocationPlan) -> str:
    return f"Available Mukululo is {_ugx(plan.available)}. You cannot disburse {_ugx(plan.amount)}."


# ---------------------------------------------------------------------------
# Create / edit / void
# ---------------------------------------------------------------------------

def _lock_fund_ledger():
    """Serialise concurrent disbursements on PostgreSQL (no-op elsewhere)."""
    if db.session.get_bind().dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(730201)"))


def _clean(value, limit):
    value = (value or "").strip()
    return value[:limit] or None


def create_disbursement(use_date, amount, purpose, user, recipient=None, reference=None, note=None,
                        expected_signature=None, today=None):
    """Validate, re-plan against CURRENT balances and save. The preview the
    user confirmed is honoured only if it still equals the fresh plan."""
    purpose = _clean(purpose, 200)
    if not purpose:
        raise DisbursementError("Purpose is required.")
    if not isinstance(amount, int) or amount <= 0:
        raise DisbursementError("Amount must be a whole number of UGX greater than zero.")
    validate_use_date(use_date, today)
    _lock_fund_ledger()

    plan = plan_allocation(use_date, amount)
    if not plan.ok:
        raise DisbursementError(insufficient_message(plan))
    if expected_signature is not None and expected_signature != plan.signature:
        raise DisbursementError("Balances changed since the preview. Review the new allocation and confirm again.")

    row = MukululoDisbursement(use_date=use_date, amount=amount, purpose=purpose,
                               recipient=_clean(recipient, 200), reference=_clean(reference, 200),
                               note=_clean(note, 500), status=TransactionStatus.ACTIVE, created_by_id=user.id)
    db.session.add(row)
    db.session.flush()
    for line in plan.lines:
        db.session.add(MukululoDisbursementAllocation(disbursement_id=row.id, source_year=line.year,
                                                      source_month=line.month, amount=line.amount))
    # Hard stop: allocations must equal the disbursement and no month may go negative.
    assert sum(l.amount for l in plan.lines) == amount
    db.session.flush()
    log_audit("MukululoDisbursement", row.id, AuditAction.CREATE, user=user, after={
        "use_date": use_date, "amount": amount, "purpose": row.purpose, "recipient": row.recipient,
        "reference": row.reference,
        "allocations": [{"month": f"{l.year}-{l.month:02d}", "amount": l.amount} for l in plan.lines],
        "available_before": plan.overall_available, "available_after": plan.overall_available - amount,
    }, reason="Mukululo use recorded; allocation generated")
    return row


def update_details(row: MukululoDisbursement, user, purpose, recipient, reference, note):
    """Only descriptive fields can change. Date, amount and allocations are
    fixed: to change them, void and re-enter."""
    if not row.is_active:
        raise DisbursementError("A voided use cannot be edited.")
    purpose = _clean(purpose, 200)
    if not purpose:
        raise DisbursementError("Purpose is required.")
    before = {"purpose": row.purpose, "recipient": row.recipient, "reference": row.reference, "note": row.note}
    row.purpose, row.recipient = purpose, _clean(recipient, 200)
    row.reference, row.note = _clean(reference, 200), _clean(note, 500)
    row.updated_by_id, row.updated_at = user.id, datetime.utcnow()
    after = {"purpose": row.purpose, "recipient": row.recipient, "reference": row.reference, "note": row.note}
    if before != after:
        log_audit("MukululoDisbursement", row.id, AuditAction.EDIT, before=before, after=after, user=user)


def void_disbursement(row: MukululoDisbursement, user, reason):
    """Reverse a use: keep the row, record who/when/why, release allocations."""
    reason = _clean(reason, 500)
    if not reason:
        raise DisbursementError("A reason is required to void a use.")
    if not row.is_active:
        raise DisbursementError("This use is already voided.")
    _lock_fund_ledger()
    before = {"status": row.status.value, "amount": row.amount,
              "allocations": [{"month": f"{a.source_year}-{a.source_month:02d}", "amount": a.amount}
                              for a in row.allocations]}
    row.status = TransactionStatus.VOID
    row.voided_by_id, row.voided_at, row.void_reason = user.id, datetime.utcnow(), reason
    log_audit("MukululoDisbursement", row.id, AuditAction.VOID, before=before,
              after={"status": "VOID", "allocations_released": row.amount}, reason=reason, user=user)


# ---------------------------------------------------------------------------
# Monthly fund report
# ---------------------------------------------------------------------------

def monthly_report(year: int):
    """Twelve rows: opening available, collected, used (by disbursement
    date), closing available - plus how much of each month's collections
    was claimed by uses (``funded``), which can come from later-dated uses."""
    collected, used, allocated = collected_by_month(), used_by_month(), allocated_by_month()
    cum = 0
    for (y, m), v in collected.items():
        if y < year:
            cum += v
    for (y, m), v in used.items():
        if y < year:
            cum -= v
    rows = []
    for m in range(1, 13):
        c, u = collected.get((year, m), 0), used.get((year, m), 0)
        opening = cum
        cum = opening + c - u
        rows.append({"month": m, "month_name": month_name[m], "opening": opening, "collected": c,
                     "used": u, "closing": cum, "funded": allocated.get((year, m), 0),
                     "unclaimed": c - allocated.get((year, m), 0)})
    return rows
