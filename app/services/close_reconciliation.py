"""Daily Close: which collection dates are still not fully accounted for.

Recording a contribution does NOT mean the money is physically secured. A date
stays "pending" until the money recorded for it is accounted for, and a new day,
month or year never clears it.

For one collection date D (on/after go-live, before today in Africa/Kampala):

    expected   = ACTIVE contributions recorded on D            (same figure Daily Close shows)
    accounted  = cash counted + still in Mobile Money + paid straight into the bank + paid out
                 (all declared by the user on the Daily Close; nothing is pre-filled or assumed)
    variance   = accounted - expected

    RECONCILED  variance 0 and nothing changed since the user reconciled it
    ACCEPTED    an Admin accepted a variance, with a reason (void again if the day's entries change)
    NOT_CLOSED  no Daily Close saved for the date
    SHORT       accounted < expected (partly or not at all)
    OVER        accounted > expected
    CHANGED     the amounts match, but entries were added/changed after the user reconciled the day

Everything but RECONCILED/ACCEPTED is "pending" and counts toward the dashboard badge.

This is a CONTROL layer. It writes only the accounted-for notes on the day's
``CollectionSession`` (and an audit record). It never creates or changes a
contribution, deposit, disbursement, bank adjustment or any balance, and no
total elsewhere reads these notes. Historical book data is never involved
(pre-go-live dates are out of scope).
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import func

from app.extensions import db
from app.models import (
    AuditAction,
    BankDeposit,
    CollectionSession,
    ContributionTransaction,
    RECEIPT_METHODS,
    TransactionStatus,
)
from app.services import mukululo_cash as cash_use
from app.services.audit import log_audit
from app.services.daily_close import apply_snapshot, day_totals
from app.services.settings import get_go_live_date
from app.utils import parse_amount_ugx_allow_zero, today_local

NOT_STATED = "Not stated"
STATUS_LABELS = {
    "NOT_CLOSED": "Not closed yet",
    "SHORT": "Not fully accounted for",
    "OVER": "More counted than recorded",
    "CHANGED": "Entries changed after reconciling",
    "RECONCILED": "Fully accounted for",
    "ACCEPTED": "Difference accepted by Admin",
}
RESOLVED = ("RECONCILED", "ACCEPTED")
MIN_REASON = 5


class ReconcileError(ValueError):
    """A refusal with a message safe to show the user."""


@dataclass
class DayStatus:
    date: date
    entries: int
    total: int                       # expected: everything recorded for the day
    accounted: int
    status: str
    cash: int = 0
    mobile: int = 0
    banked: int = 0
    paid_out: int = 0
    has_close: bool = False
    changed: bool = False
    accepted_reason: str = ""
    methods: List[tuple] = field(default_factory=list)     # [(label, amount, count)]

    @property
    def outstanding(self) -> int:
        """Still to account for (never negative; see ``extra``)."""
        return max(0, self.total - self.accounted)

    @property
    def extra(self) -> int:
        return max(0, self.accounted - self.total)

    @property
    def label(self) -> str:
        if self.status == "SHORT" and self.accounted:
            return "Partly accounted for"
        return STATUS_LABELS[self.status]

    @property
    def pending(self) -> bool:
        return self.status not in RESOLVED


def assess(day: date, total: int, entries: int, close: Optional[CollectionSession], methods=None) -> DayStatus:
    """Pure status for one date from its recorded total and its Daily Close (if any)."""
    methods = methods or []
    if close is None or close.physical_cash_counted is None:
        return DayStatus(day, entries, total, 0, "NOT_CLOSED", methods=methods)
    cash = close.physical_cash_counted or 0
    mobile, banked, paid = close.mobile_money_held or 0, close.banked_direct or 0, close.paid_out or 0
    accounted = cash + mobile + banked + paid
    baseline = close.reconciled_expected if close.reconciled_expected is not None else close.grand_total
    changed = baseline != total
    variance = accounted - total
    if variance == 0:
        status = "CHANGED" if changed else "RECONCILED"
    elif (close.variance_accepted_amount is not None and close.variance_accepted_amount == variance and not changed):
        status = "ACCEPTED"
    else:
        status = "SHORT" if variance < 0 else "OVER"
    return DayStatus(day, entries, total, accounted, status, cash=cash, mobile=mobile, banked=banked, paid_out=paid,
                     has_close=True, changed=changed, accepted_reason=close.variance_accepted_reason or "",
                     methods=methods)


def _method_label(code):
    return RECEIPT_METHODS.get(code, NOT_STATED)


def _methods_by_day(rows):
    out = defaultdict(list)
    for d, code, amount, n in rows:
        out[d].append((_method_label(code), int(amount), int(n)))
    for d in out:
        out[d].sort(key=lambda m: (m[0] == NOT_STATED, m[0]))
    return out


def pending_days(today: Optional[date] = None) -> List[DayStatus]:
    """Every collection date that still needs reconciling, OLDEST first.

    Three bulk queries however many dates exist. Today (Kampala) is not
    included: its collections are still being taken."""
    today = today or today_local()
    go_live = get_go_live_date()
    base = [ContributionTransaction.status == TransactionStatus.ACTIVE,
            ContributionTransaction.date >= go_live, ContributionTransaction.date < today]
    day_rows = (db.session.query(ContributionTransaction.date, func.count(ContributionTransaction.id),
                                 func.coalesce(func.sum(ContributionTransaction.amount), 0))
                .filter(*base).group_by(ContributionTransaction.date).all())
    if not day_rows:
        return []
    method_rows = (db.session.query(ContributionTransaction.date, ContributionTransaction.payment_method,
                                    func.sum(ContributionTransaction.amount), func.count(ContributionTransaction.id))
                   .filter(*base).group_by(ContributionTransaction.date, ContributionTransaction.payment_method).all())
    methods = _methods_by_day(method_rows)
    closes = {c.date: c for c in CollectionSession.query.filter(CollectionSession.date >= go_live,
                                                                CollectionSession.date < today).all()}
    out = []
    for d, n, total in sorted(day_rows, key=lambda r: r[0]):
        if int(total) <= 0:
            continue
        st = assess(d, int(total), int(n), closes.get(d), methods.get(d, []))
        if st.pending:
            out.append(st)
    return out


def pending_count(today: Optional[date] = None) -> int:
    return len(pending_days(today))


def pending_summary(today: Optional[date] = None) -> dict:
    days = pending_days(today)
    return {"days": days, "count": len(days), "outstanding": sum(d.outstanding for d in days),
            "total": sum(d.total for d in days), "accounted": sum(d.accounted for d in days)}


def status_for(day: date) -> DayStatus:
    """The status of any single date (also dates that are today or future)."""
    t = day_totals(day)
    n = ContributionTransaction.query.filter(ContributionTransaction.date == day,
                                             ContributionTransaction.status == TransactionStatus.ACTIVE).count()
    rows = (db.session.query(ContributionTransaction.date, ContributionTransaction.payment_method,
                             func.sum(ContributionTransaction.amount), func.count(ContributionTransaction.id))
            .filter(ContributionTransaction.date == day, ContributionTransaction.status == TransactionStatus.ACTIVE)
            .group_by(ContributionTransaction.date, ContributionTransaction.payment_method).all())
    close = CollectionSession.query.filter_by(date=day).first()
    return assess(day, t["OVERALL"], n, close, _methods_by_day(rows).get(day, []))


def entries_for(day: date):
    """The day's ACTIVE entries, with contributor names, for the user to review."""
    return (ContributionTransaction.query.filter(ContributionTransaction.date == day,
                                                 ContributionTransaction.status == TransactionStatus.ACTIVE)
            .order_by(ContributionTransaction.created_at.asc(), ContributionTransaction.id.asc()).all())


def method_label(code) -> str:
    return _method_label(code)


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def _parse(label, raw):
    try:
        value = parse_amount_ugx_allow_zero(raw)
    except ValueError as exc:
        raise ReconcileError(f"{label}: {exc}")
    if value < 0:
        raise ReconcileError(f"{label} cannot be negative.")
    return value


def _check_backing(close_id, banked, paid_out):
    """Amounts declared as banked / paid out must be backed by real records, and no record can be claimed twice
    (by two dates). Compared across ALL days, so the same deposit or payment can never account for two dates."""
    other = CollectionSession.query.filter(CollectionSession.id != close_id) if close_id else CollectionSession.query
    if banked:
        claimed = int(other.with_entities(func.coalesce(func.sum(CollectionSession.banked_direct), 0)).scalar() or 0)
        deposited = int(db.session.query(func.coalesce(func.sum(BankDeposit.amount), 0)).scalar() or 0)
        if claimed + banked > deposited:
            raise ReconcileError(
                f"Only UGX {max(0, deposited - claimed):,} of recorded bank deposits is not already counted against another "
                f"day. Record the deposit under Banking first, or enter a smaller amount.")
    if paid_out:
        claimed = int(other.with_entities(func.coalesce(func.sum(CollectionSession.paid_out), 0)).scalar() or 0)
        spent = cash_use.unbanked_used_total()
        if claimed + paid_out > spent:
            raise ReconcileError(
                f"Only UGX {max(0, spent - claimed):,} of recorded disbursements paid from cash is not already counted against "
                f"another day. Record the disbursement (Disburse) first, or enter a smaller amount.")


def _snapshot(row):
    return {"physical_cash_counted": row.physical_cash_counted, "mobile_money_held": row.mobile_money_held,
            "banked_direct": row.banked_direct, "paid_out": row.paid_out,
            "reconciled_expected": row.reconciled_expected,
            "variance_accepted_amount": row.variance_accepted_amount}


def save_reconciliation(day: date, user, cash_raw, mobile_raw=None, banked_raw=None, paid_out_raw=None, notes=None):
    """Save what the user has accounted for on ``day``. A blank/None extra field keeps its stored value; the
    cash count is always required. Returns (row, DayStatus). Creates no financial record."""
    cash = _parse("Cash counted", cash_raw)
    row = CollectionSession.query.filter_by(date=day).first()
    mobile = _parse("Mobile Money", mobile_raw) if mobile_raw is not None else (row.mobile_money_held if row else None)
    banked = _parse("Paid into the bank", banked_raw) if banked_raw is not None else (row.banked_direct if row else None)
    paid_out = _parse("Paid out", paid_out_raw) if paid_out_raw is not None else (row.paid_out if row else None)
    _check_backing(row.id if row else None, banked or 0, paid_out or 0)

    totals = day_totals(day)
    before = _snapshot(row) if row else None
    if row is None:
        row = CollectionSession(date=day, created_by_id=user.id)
        db.session.add(row)
    apply_snapshot(row, totals, cash)                      # the existing cash-only snapshot/difference, unchanged
    row.mobile_money_held, row.banked_direct, row.paid_out = mobile, banked, paid_out
    row.reconciled_expected = totals["OVERALL"]
    row.reconciled_at, row.reconciled_by_id = datetime.utcnow(), user.id
    row.variance_accepted_amount = row.variance_accepted_reason = None      # a new count voids an earlier acceptance
    if notes is not None:
        row.notes = (notes or "").strip() or None
    db.session.flush()
    log_audit("CollectionSession", row.id, AuditAction.EDIT if before else AuditAction.CREATE, before=before,
              after={**_snapshot(row), "collection_date": day.isoformat(), "expected": totals["OVERALL"]},
              reason="Daily close reconciliation saved", user=user)
    return row, status_for(day)


def accept_variance(day: date, user, reason: str):
    """Admin only (route-enforced): accept the current difference with a reason. It stays visible, is audited, and
    stops counting only until the day's entries or amounts change."""
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        raise ReconcileError(f"Give a reason (at least {MIN_REASON} characters) for accepting the difference.")
    row = CollectionSession.query.filter_by(date=day).first()
    st = status_for(day)
    if row is None or not st.has_close:
        raise ReconcileError("Save the daily close for this date first.")
    variance = st.accounted - st.total
    if variance == 0 and not st.changed:
        raise ReconcileError("Nothing to accept: this day is already fully accounted for.")
    before = _snapshot(row)
    row.variance_accepted_amount = variance
    row.variance_accepted_reason = reason[:300]
    row.reconciled_expected = st.total                       # re-baseline: later changes void the acceptance
    row.reconciled_at, row.reconciled_by_id = datetime.utcnow(), user.id
    db.session.flush()
    log_audit("CollectionSession", row.id, AuditAction.EDIT, before=before,
              after={**_snapshot(row), "collection_date": day.isoformat(), "accepted_variance": variance},
              reason=f"Difference accepted: {reason[:300]}", user=user)
    return row, status_for(day)
