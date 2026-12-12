"""Mukululo fund ledger: Use / Disbursement and the available balance.

Three separate figures, never blurred:

  * GROSS COLLECTED  - what contributors actually gave (official monthly
    totals + live transactions). Never reduced by a disbursement.
  * USED / DISBURSED - ACTIVE ``MukululoDisbursement`` rows.
  * AVAILABLE        - gross collected minus used.

A disbursement never touches a contribution, a contributor/AGM total, a
HistoricalOfficialMonthlyTotal or the historical book layer. It claims, month
by month, money that was really collected (``MukululoDisbursementAllocation``)
- that is the FUND ALLOCATION: which collection months economically fund it.

Separately, every use records its PAYMENT SOURCE (``MukululoDisbursementSource``):
where the physical money came from. The two are independent.

  * UNBANKED_CASH     cash awaiting banking is reduced (and so can never be
                      deposited again); gross collected is not.
  * BANKED_FUNDS      a normal BankAdjustment (DECREASE) is posted to the
                      chosen bank account, so its estimated balance and the
                      Bank Reconciliation stay correct. Cash awaiting banking
                      is untouched.
  * PREBANK_RECORDED  the payment is already a HistoricalCashMovement: the
                      fund recognises the use, cash awaiting banking is NOT
                      reduced a second time, and the movement is untouched.

A void reverses both effects (the fund allocation and the cash/bank side).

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
    AdjustmentDirection,
    AuditAction,
    BankAccount,
    BankAdjustment,
    CollectionType,
    ContributionTransaction,
    FundType,
    HistoricalCashMovement,
    HistoricalOfficialMonthlyTotal,
    MukululoDisbursement,
    MukululoDisbursementAllocation,
    MukululoDisbursementSource,
    MukululoSourceType,
    PAYMENT_METHODS,
    TransactionStatus,
)
from app.services import mukululo_cash as cash
from app.services.audit import log_audit
from app.services.banking import awaiting_banking, deposited_fund_total_all_time, estimated_balance
from app.services.pooled_cash import overall_awaiting_banking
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
# Payment source (where the physical money came from) - independent of allocation
# ---------------------------------------------------------------------------

PAID_FROM_CHOICES = ("UNBANKED", "BANKED", "SPLIT", "RECORDED")

_TYPE_LABEL = {
    MukululoSourceType.UNBANKED_CASH: "Unbanked cash",
    MukululoSourceType.BANKED_FUNDS: "Banked funds",
    MukululoSourceType.PREBANK_RECORDED: "Historical pre-bank cash",
}
_TYPE_EFFECT = {
    MukululoSourceType.UNBANKED_CASH: "Cash awaiting banking goes down by this amount.",
    MukululoSourceType.BANKED_FUNDS: "A bank adjustment (decrease) is posted to the account. Cash awaiting banking is unchanged.",
    MukululoSourceType.PREBANK_RECORDED: "Already deducted through the historical pre-bank cash movement. Cash awaiting banking is not reduced again.",
}


@dataclass
class SourceSpec:
    source_type: MukululoSourceType
    amount: int
    bank_account_id: Optional[int] = None
    cash_movement_id: Optional[int] = None


@dataclass
class SourceLine:
    spec: SourceSpec
    label: str
    detail: str
    effect: str


@dataclass
class SourcePlan:
    lines: List[SourceLine] = field(default_factory=list)
    unbanked_available: int = 0
    banked_available: int = 0
    cash_awaiting_before: int = 0
    cash_awaiting_after: int = 0
    warnings: List[str] = field(default_factory=list)

    @property
    def total(self):
        return sum(l.spec.amount for l in self.lines)


def specs_from_choice(paid_from, amount, unbanked_part=None, bank_account_id=None, cash_movement_id=None):
    """Turn the form's "Paid from" choice into source specs. Never guesses: a
    missing choice, account, movement or split is an error."""
    paid_from = (paid_from or "").strip().upper()
    if paid_from == "UNBANKED":
        return [SourceSpec(MukululoSourceType.UNBANKED_CASH, amount)]
    if paid_from == "BANKED":
        if not bank_account_id:
            raise DisbursementError("Choose the bank account the money was paid from.")
        return [SourceSpec(MukululoSourceType.BANKED_FUNDS, amount, bank_account_id=bank_account_id)]
    if paid_from == "SPLIT":
        if not bank_account_id:
            raise DisbursementError("Choose the bank account for the banked part.")
        if not isinstance(unbanked_part, int) or not 0 < unbanked_part < amount:
            raise DisbursementError("For a split, enter how much came from unbanked cash (more than 0 and less than the total).")
        return [SourceSpec(MukululoSourceType.UNBANKED_CASH, unbanked_part),
                SourceSpec(MukululoSourceType.BANKED_FUNDS, amount - unbanked_part, bank_account_id=bank_account_id)]
    if paid_from == "RECORDED":
        if not cash_movement_id:
            raise DisbursementError("Choose the historical pre-bank cash movement this payment is already recorded in.")
        return [SourceSpec(MukululoSourceType.PREBANK_RECORDED, amount, cash_movement_id=cash_movement_id)]
    raise DisbursementError("Choose where the money was paid from (Paid from).")


def unbanked_cash_available(use_date: date) -> int:
    """Mukululo cash that exists unbanked and can be spent on ``use_date``.

    The strictest of: Mukululo collected-minus-deposited-minus-used cash (as of
    the date and now), and the pooled overall awaiting-banking figure (as of
    the date and now), which also removes historical pre-bank outflow so
    Friday/Sunday cash can never be treated as Mukululo."""
    return max(0, min(
        awaiting_banking(FundType.MUKULULO, upto=use_date),
        awaiting_banking(FundType.MUKULULO),
        overall_awaiting_banking(upto=use_date),
        overall_awaiting_banking(),
    ))


def banked_mukululo_available(use_date: date) -> int:
    """Mukululo money that has been banked (deposits owned by Mukululo) and
    not yet paid out of a bank account by a banked use."""
    return max(0, min(
        deposited_fund_total_all_time(FundType.MUKULULO, upto=use_date) - cash.banked_used_total(upto=use_date),
        deposited_fund_total_all_time(FundType.MUKULULO) - cash.banked_used_total(),
    ))


def account_balance_available(account: BankAccount, use_date: date) -> int:
    return max(0, min(estimated_balance(account, upto=use_date), estimated_balance(account)))


def unlinked_movements():
    """ACTIVE historical pre-bank cash movements with some amount not yet
    claimed by a Mukululo use: [(movement, remaining)]."""
    out = []
    for mv in (HistoricalCashMovement.query.filter(HistoricalCashMovement.status == TransactionStatus.ACTIVE)
               .order_by(HistoricalCashMovement.movement_date.asc(), HistoricalCashMovement.id.asc()).all()):
        remaining = mv.amount - cash.linked_to_movement(mv.id)
        if remaining > 0:
            out.append((mv, remaining))
    return out


def payment_overview(use_date: Optional[date] = None) -> dict:
    """Figures the Add Use form shows next to "Paid from"."""
    use_date = use_date or date.today()
    accounts = BankAccount.query.filter_by(active=True).order_by(BankAccount.name.asc()).all()
    return {
        "available": available_balance(),
        "unbanked": unbanked_cash_available(use_date),
        "banked": banked_mukululo_available(use_date),
        "accounts": [(a, account_balance_available(a, use_date)) for a in accounts],
        "movements": unlinked_movements(),
    }


def _mv_text(mv, remaining=None):
    bits = [mv.movement_date.strftime("%d %b %Y"), _ugx(remaining if remaining is not None else mv.amount)]
    if mv.description:
        bits.append(mv.description)
    return ", ".join(bits)


def plan_sources(use_date: date, amount: int, specs, confirm_distinct: bool = False,
                 exclude_disbursement_id: Optional[int] = None) -> SourcePlan:
    """Validate the payment source(s) against real cash/bank figures.

    Raises DisbursementError with a clear message; never adjusts anything."""
    if not specs:
        raise DisbursementError("Choose where the money was paid from (Paid from).")
    types = [x.source_type for x in specs]
    if len(set(types)) != len(types):
        raise DisbursementError("Each payment source can appear only once per use. Record a second use for another account.")
    if any((not isinstance(x.amount, int)) or x.amount <= 0 for x in specs):
        raise DisbursementError("Each payment source amount must be a whole number of UGX greater than zero.")
    if sum(x.amount for x in specs) != amount:
        raise DisbursementError("The payment sources must add up to exactly the amount of the use.")
    if MukululoSourceType.PREBANK_RECORDED in types and len(specs) > 1:
        raise DisbursementError("A payment already recorded as a historical pre-bank cash movement cannot be mixed with other sources.")

    plan = SourcePlan(unbanked_available=unbanked_cash_available(use_date),
                      banked_available=banked_mukululo_available(use_date),
                      cash_awaiting_before=overall_awaiting_banking())
    cash_out = 0
    for spec in specs:
        t = spec.source_type
        if t == MukululoSourceType.UNBANKED_CASH:
            if spec.amount > plan.unbanked_available:
                raise DisbursementError(
                    f"Unbanked Mukululo cash available is {_ugx(plan.unbanked_available)}. "
                    f"You cannot pay {_ugx(spec.amount)} from unbanked cash.")
            # Guard against paying the SAME real payment twice: once as a
            # historical pre-bank movement and again as unbanked cash.
            suspects = [(mv, rem) for mv, rem in unlinked_movements()
                        if rem == spec.amount or mv.movement_date == use_date]
            if suspects and not confirm_distinct:
                raise DisbursementError(
                    "A historical pre-bank cash movement on record may be this same payment: "
                    + "; ".join(_mv_text(mv, rem) for mv, rem in suspects[:3])
                    + ". If it is, choose 'Already recorded as historical pre-bank cash' so the cash is not deducted twice. "
                      "If this is a different payment, tick the confirmation and preview again.")
            cash_out += spec.amount
            detail = "Cash collected and not yet banked"
        elif t == MukululoSourceType.BANKED_FUNDS:
            account = db.session.get(BankAccount, spec.bank_account_id) if spec.bank_account_id else None
            if account is None or not account.active:
                raise DisbursementError("Choose an active bank account for the banked funds.")
            if spec.amount > plan.banked_available:
                raise DisbursementError(
                    f"Banked Mukululo available is {_ugx(plan.banked_available)}. "
                    f"You cannot pay {_ugx(spec.amount)} from banked funds. Record the deposit first, "
                    f"or pay the rest from unbanked cash.")
            balance = account_balance_available(account, use_date)
            if spec.amount > balance:
                raise DisbursementError(
                    f"{account.name} has an estimated balance of {_ugx(balance)}. "
                    f"You cannot pay {_ugx(spec.amount)} from it.")
            detail = f"{account.name} (balance {_ugx(balance)})"
        else:
            mv = db.session.get(HistoricalCashMovement, spec.cash_movement_id) if spec.cash_movement_id else None
            if mv is None or mv.status != TransactionStatus.ACTIVE:
                raise DisbursementError("That historical pre-bank cash movement is not available.")
            remaining = mv.amount - cash.linked_to_movement(mv.id)
            if spec.amount > remaining:
                raise DisbursementError(
                    f"Only {_ugx(remaining)} of that historical pre-bank cash movement is not already linked to a Mukululo use. "
                    f"The same payment cannot be deducted twice.")
            detail = _mv_text(mv)
        plan.lines.append(SourceLine(spec, _TYPE_LABEL[t], detail, _TYPE_EFFECT[t]))
    plan.cash_awaiting_after = plan.cash_awaiting_before - cash_out
    return plan


def combined_signature(plan: AllocationPlan, sources: SourcePlan) -> str:
    """One signature for what the user previewed: the month allocation AND the
    payment source (with the availability it was checked against)."""
    blob = json.dumps([plan.signature, sources.unbanked_available, sources.banked_available,
                       [(x.spec.source_type.value, x.spec.amount, x.spec.bank_account_id, x.spec.cash_movement_id)
                        for x in sources.lines]])
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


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


def _post_bank_adjustment(account_id, on_date, amount, direction, reason, user, row):
    adj = BankAdjustment(bank_account_id=account_id, date=on_date, amount=amount, direction=direction,
                         reason=reason[:500], created_by_id=user.id)
    db.session.add(adj)
    db.session.flush()
    log_audit("BankAdjustment", adj.id, AuditAction.CREATE, user=user, after={
        "bank_account_id": account_id, "amount": amount, "direction": direction.value,
        "mukululo_disbursement_id": row.id,
    }, reason=reason[:500])
    return adj


def clean_payment_method(value, required=False):
    value = (value or "").strip().upper()
    if not value:
        if required:
            raise DisbursementError("Choose the payment method.")
        return None
    if value not in PAYMENT_METHODS:
        raise DisbursementError("Choose a valid payment method.")
    return value


def create_disbursement(use_date, amount, purpose, user, recipient=None, reference=None, note=None,
                        expected_signature=None, today=None, sources=None, confirm_distinct=False,
                        payment_method=None):
    """Validate, re-plan against CURRENT balances and save. The preview the
    user confirmed is honoured only if it still equals the fresh plan
    (month allocation AND payment source)."""
    purpose = _clean(purpose, 200)
    if not purpose:
        raise DisbursementError("Purpose is required.")
    if not isinstance(amount, int) or amount <= 0:
        raise DisbursementError("Amount must be a whole number of UGX greater than zero.")
    validate_use_date(use_date, today)
    payment_method = clean_payment_method(payment_method)
    _lock_fund_ledger()

    plan = plan_allocation(use_date, amount)
    if not plan.ok:
        raise DisbursementError(insufficient_message(plan))
    source_plan = plan_sources(use_date, amount, sources, confirm_distinct=confirm_distinct)
    if expected_signature is not None and expected_signature != combined_signature(plan, source_plan):
        raise DisbursementError("Balances changed since the preview. Review the new allocation and confirm again.")

    row = MukululoDisbursement(use_date=use_date, amount=amount, purpose=purpose,
                               recipient=_clean(recipient, 200), reference=_clean(reference, 200),
                               note=_clean(note, 500), payment_method=payment_method,
                               status=TransactionStatus.ACTIVE, created_by_id=user.id)
    db.session.add(row)
    db.session.flush()
    for line in plan.lines:
        db.session.add(MukululoDisbursementAllocation(disbursement_id=row.id, source_year=line.year,
                                                      source_month=line.month, amount=line.amount))
    # Hard stop: allocations must equal the disbursement and no month may go negative.
    assert sum(l.amount for l in plan.lines) == amount

    audit_sources = []
    for line in source_plan.lines:
        spec = line.spec
        adj = None
        if spec.source_type == MukululoSourceType.BANKED_FUNDS:
            adj = _post_bank_adjustment(spec.bank_account_id, use_date, spec.amount, AdjustmentDirection.DECREASE,
                                        f"Mukululo use #{row.id}: {purpose}", user, row)
        db.session.add(MukululoDisbursementSource(
            disbursement_id=row.id, source_type=spec.source_type, amount=spec.amount,
            bank_account_id=spec.bank_account_id if adj else None,
            bank_adjustment_id=adj.id if adj else None, cash_movement_id=spec.cash_movement_id))
        audit_sources.append({"source": spec.source_type.value, "amount": spec.amount,
                              "bank_account_id": spec.bank_account_id, "bank_adjustment_id": adj.id if adj else None,
                              "cash_movement_id": spec.cash_movement_id})
    db.session.flush()
    log_audit("MukululoDisbursement", row.id, AuditAction.CREATE, user=user, after={
        "use_date": use_date, "amount": amount, "purpose": row.purpose, "recipient": row.recipient,
        "reference": row.reference,
        "payment_method": payment_method,
        "allocations": [{"month": f"{l.year}-{l.month:02d}", "amount": l.amount} for l in plan.lines],
        "payment_sources": audit_sources,
        "available_before": plan.overall_available, "available_after": plan.overall_available - amount,
        "cash_awaiting_banking_before": source_plan.cash_awaiting_before,
        "cash_awaiting_banking_after": overall_awaiting_banking(),
    }, reason="Mukululo use recorded; allocation and payment source generated")
    return row


def update_details(row: MukululoDisbursement, user, purpose, recipient, reference, note):
    """Only descriptive fields can change. Date, amount, allocations and
    payment sources are fixed: to change them, void and re-enter."""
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


def void_disbursement(row: MukululoDisbursement, user, reason, today=None):
    """Reverse a use: keep the row, record who/when/why, release the month
    allocations AND reverse the cash/bank side.

      unbanked cash    -> cash awaiting banking is restored (an inactive use is
                          no longer counted)
      banked funds     -> an INCREASE bank adjustment reverses the decrease
      pre-bank link    -> released; the historical movement was never altered
    """
    reason = _clean(reason, 500)
    if not reason:
        raise DisbursementError("A reason is required to void a use.")
    if not row.is_active:
        raise DisbursementError("This use is already voided.")
    _lock_fund_ledger()
    today = today or date.today()
    cash_before = overall_awaiting_banking()
    before = {"status": row.status.value, "amount": row.amount,
              "allocations": [{"month": f"{a.source_year}-{a.source_month:02d}", "amount": a.amount}
                              for a in row.allocations],
              "payment_sources": [{"source": x.source_type.value, "amount": x.amount,
                                   "bank_adjustment_id": x.bank_adjustment_id, "cash_movement_id": x.cash_movement_id}
                                  for x in row.sources]}
    row.status = TransactionStatus.VOID
    row.voided_by_id, row.voided_at, row.void_reason = user.id, datetime.utcnow(), reason

    reversed_banks = []
    for src in row.sources:
        if src.source_type == MukululoSourceType.BANKED_FUNDS and src.reversal_adjustment_id is None:
            on = max(today, src.bank_adjustment.date) if src.bank_adjustment else today
            adj = _post_bank_adjustment(src.bank_account_id, on, src.amount, AdjustmentDirection.INCREASE,
                                        f"Reversal: Mukululo use #{row.id} voided - {reason}", user, row)
            src.reversal_adjustment_id = adj.id
            reversed_banks.append({"bank_account_id": src.bank_account_id, "amount": src.amount,
                                   "reversal_adjustment_id": adj.id})
    db.session.flush()
    log_audit("MukululoDisbursement", row.id, AuditAction.VOID, before=before,
              after={"status": "VOID", "allocations_released": row.amount,
                     "cash_restored_to_awaiting_banking": row.source_amount(MukululoSourceType.UNBANKED_CASH),
                     "bank_reversals": reversed_banks,
                     "cash_awaiting_banking_before": cash_before,
                     "cash_awaiting_banking_after": overall_awaiting_banking()},
              reason=reason, user=user)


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
