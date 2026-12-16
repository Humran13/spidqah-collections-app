"""Daily Close: which collection dates are still not fully accounted for.

Recording a contribution does NOT mean the money is physically secured. A date
stays "pending" until the money recorded for it is accounted for, and a new day,
month or year never clears it.

For one collection date D (on/after go-live, before today in Africa/Kampala):

    expected   = ACTIVE contributions recorded on D            (same figure Daily Close shows)
    accounted  = cash counted in the safe
                 + held in an AUTHORISED organisation Mobile Money account
                 + paid straight into the bank              (backed by a recorded deposit)
                 + paid out by an authorised disbursement   (backed by a recorded disbursement)
                 (all declared by the user on the Daily Close; nothing is pre-filled or assumed)
    variance   = accounted - expected

    Money still in a PERSONAL Mobile Money wallet is written down (``personal``) but is NOT accounted for: it is
    not secured, so it stays outstanding until it reaches the safe, the bank or an authorised organisation account.

    RECONCILED  variance 0 and nothing changed since the user reconciled it
    ACCEPTED    an Admin accepted a variance, with a reason. The difference is NOT cleared: it stays on record,
                is shown as "accepted", and is void again if the day's entries change
    NOT_CLOSED  no Daily Close saved for the date
    SHORT       accounted < expected (partly or not at all)
    OVER        accounted > expected
    CHANGED     the amounts match, but entries were added/changed/replaced after the user reconciled the day

"Changed" means ANY material change to the day's active entries since it was reconciled: an amount, a
contributor, a payment method, a category, an entry added, voided or replaced - even when the total is the same.

Everything but RECONCILED/ACCEPTED is "pending" and counts toward the dashboard badge.

This is a CONTROL layer. It writes only the accounted-for notes on the day's
``CollectionSession`` (and an audit record). It never creates or changes a
contribution, deposit, disbursement, bank adjustment or any balance, and no
total elsewhere reads these notes. Historical book data is never involved
(pre-go-live dates are out of scope).
"""
import hashlib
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
from app.services.settings import get_go_live_date, get_setting
from app.utils import parse_amount_ugx_allow_zero, today_local

NOT_STATED = "Not stated"
ORG_MM_ACCOUNTS_KEY = "org_mobile_money_accounts"      # AppSetting: one authorised account name per line
MAX_ACCOUNTS = 10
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


# ---------------------------------------------------------------------------
# Authorised organisation Mobile Money accounts (Admin-managed, stored in AppSetting)
# ---------------------------------------------------------------------------

def parse_accounts(text) -> List[str]:
    """One account name per line, trimmed, de-duplicated (case-insensitive), at most ``MAX_ACCOUNTS``."""
    seen, out = set(), []
    for line in (text or "").replace("\r", "\n").split("\n"):
        name = " ".join(line.split())[:120]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out[:MAX_ACCOUNTS]


def authorised_mobile_accounts() -> List[str]:
    return parse_accounts(get_setting(ORG_MM_ACCOUNTS_KEY, ""))


@dataclass
class DayStatus:
    date: date
    entries: int
    total: int                       # expected: everything recorded for the day
    accounted: int
    status: str
    cash: int = 0
    mobile: int = 0                  # held in an authorised ORGANISATION Mobile Money account (counted)
    banked: int = 0
    paid_out: int = 0
    personal: int = 0                # still in a PERSONAL wallet: NOT counted
    org_account: str = ""
    has_close: bool = False
    changed: bool = False
    acceptance_voided: bool = False  # an Admin had accepted a difference, but the entries or amounts changed since
    accepted_reason: str = ""
    accepted_by: str = ""
    accepted_at: Optional[datetime] = None
    accepted_amount: Optional[int] = None
    methods: List[tuple] = field(default_factory=list)     # [(label, amount, count)]
    types: dict = field(default_factory=dict)               # {"MUKULULO": n, "FRIDAY": n, "SUNDAY": n}

    @property
    def outstanding(self) -> int:
        """Still to account for (never negative; see ``extra``). An ACCEPTED difference is still outstanding on
        record - it just no longer raises the alarm."""
        return max(0, self.total - self.accounted)

    @property
    def extra(self) -> int:
        return max(0, self.accounted - self.total)

    @property
    def difference(self) -> int:
        """Signed: accounted - expected (negative = short)."""
        return self.accounted - self.total

    @property
    def label(self) -> str:
        if self.status == "SHORT" and self.accounted:
            return "Partly accounted for"
        return STATUS_LABELS[self.status]

    @property
    def pending(self) -> bool:
        return self.status not in RESOLVED

    @property
    def accepted(self) -> bool:
        return self.status == "ACCEPTED"


def assess(day: date, total: int, entries: int, close: Optional[CollectionSession], methods=None,
           fingerprint: Optional[str] = None, types=None) -> DayStatus:
    """Pure status for one date from its recorded total and its Daily Close (if any). ``fingerprint`` is the
    day's current entries fingerprint (None = not computed, so only the total can show a change)."""
    methods, types = methods or [], types or {}
    if close is None or close.physical_cash_counted is None:
        return DayStatus(day, entries, total, 0, "NOT_CLOSED", methods=methods, types=types)
    cash, org = close.physical_cash_counted or 0, close.mobile_money_org or 0
    banked, paid = close.banked_direct or 0, close.paid_out or 0
    personal = close.mobile_money_held or 0
    accounted = cash + org + banked + paid                    # a personal wallet is deliberately NOT here
    baseline = close.reconciled_expected if close.reconciled_expected is not None else close.grand_total
    changed = baseline != total
    if not changed and close.reconciled_fingerprint and fingerprint is not None:
        changed = fingerprint != close.reconciled_fingerprint     # same total, but who/how/which record differs
    variance = accounted - total
    accepted = close.variance_accepted_amount is not None
    if variance == 0:
        status = "CHANGED" if changed else "RECONCILED"
    elif accepted and close.variance_accepted_amount == variance and not changed:
        status = "ACCEPTED"
    else:
        status = "SHORT" if variance < 0 else "OVER"
    by = close.variance_accepted_by.display_name if (accepted and close.variance_accepted_by) else ""
    return DayStatus(day, entries, total, accounted, status, cash=cash, mobile=org, banked=banked, paid_out=paid,
                     personal=personal, org_account=close.mobile_money_org_account or "", has_close=True,
                     changed=changed, acceptance_voided=accepted and status != "ACCEPTED",
                     accepted_reason=close.variance_accepted_reason or "", accepted_by=by,
                     accepted_at=close.variance_accepted_at, accepted_amount=close.variance_accepted_amount,
                     methods=methods, types=types)


def _method_label(code):
    return RECEIPT_METHODS.get(code, NOT_STATED)


def _figures(where):
    """{date: {"total","entries","types","methods"}} for the ACTIVE entries matching ``where``, in ONE query."""
    rows = (db.session.query(ContributionTransaction.date, ContributionTransaction.collection_type,
                             ContributionTransaction.payment_method, func.sum(ContributionTransaction.amount),
                             func.count(ContributionTransaction.id))
            .filter(ContributionTransaction.status == TransactionStatus.ACTIVE, *where)
            .group_by(ContributionTransaction.date, ContributionTransaction.collection_type,
                      ContributionTransaction.payment_method).all())
    out = {}
    for d, ctype, code, amount, n in rows:
        f = out.setdefault(d, {"total": 0, "entries": 0, "types": defaultdict(int), "_m": defaultdict(lambda: [0, 0])})
        f["total"] += int(amount)
        f["entries"] += int(n)
        f["types"][getattr(ctype, "value", ctype)] += int(amount)
        m = f["_m"][_method_label(code)]
        m[0] += int(amount)
        m[1] += int(n)
    for f in out.values():
        f["methods"] = sorted(((label, a, n) for label, (a, n) in f.pop("_m").items()),
                              key=lambda m: (m[0] == NOT_STATED, m[0]))
        f["types"] = dict(f["types"])
    return out


def _fingerprint_of(rows) -> str:
    payload = "|".join(f"{i}:{c}:{a}:{getattr(t, 'value', t)}:{m or ''}" for i, c, a, t, m in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _entry_rows(where):
    return (db.session.query(ContributionTransaction.date, ContributionTransaction.id,
                             ContributionTransaction.contributor_id, ContributionTransaction.amount,
                             ContributionTransaction.collection_type, ContributionTransaction.payment_method)
            .filter(ContributionTransaction.status == TransactionStatus.ACTIVE, *where)
            .order_by(ContributionTransaction.date, ContributionTransaction.id).all())


def fingerprint_for(day: date) -> str:
    """A hash of the day's ACTIVE entries: which record, which contributor, how much, which category, how paid.
    Any material change - including a replaced entry or a different contributor with the same amount - changes it."""
    return _fingerprint_of([r[1:] for r in _entry_rows([ContributionTransaction.date == day])])


def _fingerprints(dates) -> dict:
    """{date: fingerprint} for ``dates`` (one query)."""
    dates = list(dates)
    if not dates:
        return {}
    grouped = defaultdict(list)
    for r in _entry_rows([ContributionTransaction.date.in_(dates)]):
        grouped[r[0]].append(r[1:])
    return {d: _fingerprint_of(grouped.get(d, [])) for d in dates}


def assess_closes(closes) -> List[DayStatus]:
    """The full status of existing Daily Closes (bulk: a fixed number of queries however many closes)."""
    closes = list(closes)
    if not closes:
        return []
    dates = [c.date for c in closes]
    figures = _figures([ContributionTransaction.date.in_(dates)])
    fps = _fingerprints([c.date for c in closes if c.reconciled_fingerprint])
    out = []
    for c in closes:
        f = figures.get(c.date) or {"total": 0, "entries": 0, "methods": [], "types": {}}
        out.append(assess(c.date, f["total"], f["entries"], c, f["methods"], fps.get(c.date), f["types"]))
    return out


def pending_days(today: Optional[date] = None) -> List[DayStatus]:
    """Every collection date that still needs reconciling, OLDEST first.

    A fixed number of bulk queries however many dates exist. Today (Kampala) is not
    included: its collections are still being taken (see ``today_status``)."""
    today = today or today_local()
    go_live = get_go_live_date()
    base = [ContributionTransaction.date >= go_live, ContributionTransaction.date < today]
    figures = _figures(base)
    if not figures:
        return []
    closes = {c.date: c for c in CollectionSession.query.filter(CollectionSession.date >= go_live,
                                                                CollectionSession.date < today).all()}
    fps = _fingerprints([d for d, c in closes.items() if c.reconciled_fingerprint and d in figures])
    out = []
    for d in sorted(figures):
        f = figures[d]
        if f["total"] <= 0:
            continue
        st = assess(d, f["total"], f["entries"], closes.get(d), f["methods"], fps.get(d), f["types"])
        if st.pending:
            out.append(st)
    return out


def pending_count(today: Optional[date] = None) -> int:
    return len(pending_days(today))


def pending_summary(today: Optional[date] = None) -> dict:
    days = pending_days(today)
    return {"days": days, "count": len(days), "outstanding": sum(d.outstanding for d in days),
            "total": sum(d.total for d in days), "accounted": sum(d.accounted for d in days),
            "personal": sum(d.personal for d in days)}


def status_for(day: date) -> DayStatus:
    """The status of any single date (also dates that are today or future)."""
    f = _figures([ContributionTransaction.date == day]).get(day) or {"total": 0, "entries": 0, "methods": [], "types": {}}
    close = CollectionSession.query.filter_by(date=day).first()
    fp = fingerprint_for(day) if close is not None and close.reconciled_fingerprint else None
    return assess(day, f["total"], f["entries"], close, f["methods"], fp, f["types"])


def today_status(today: Optional[date] = None) -> DayStatus:
    """Today's collections (Africa/Kampala), shown on their own: today is not overdue, so it never feeds the badge."""
    return status_for(today or today_local())


def accepted_days() -> List[DayStatus]:
    """Dates whose difference an Admin accepted and that still stand (oldest first). The difference is not cleared."""
    closes = (CollectionSession.query.filter(CollectionSession.variance_accepted_amount.isnot(None),
                                             CollectionSession.date >= get_go_live_date())
              .order_by(CollectionSession.date.asc()).all())
    return [s for s in assess_closes(closes) if s.accepted]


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


def _check_org_account(amount, account):
    """Money counts as secured in Mobile Money only when it is in an account the organisation has authorised."""
    if not amount:
        return None
    accounts = authorised_mobile_accounts()
    if not accounts:
        raise ReconcileError(
            "No organisation Mobile Money account is registered, so Mobile Money cannot be counted as accounted for. "
            "An Admin can add one under Settings. Money in a personal wallet goes in the personal wallet box instead.")
    match = next((a for a in accounts if a.lower() == (account or "").strip().lower()), None)
    if match is None:
        raise ReconcileError("Choose which of the organisation's Mobile Money accounts holds this money.")
    return match


def _snapshot(row):
    return {"physical_cash_counted": row.physical_cash_counted, "mobile_money_org": row.mobile_money_org,
            "mobile_money_org_account": row.mobile_money_org_account, "mobile_money_personal": row.mobile_money_held,
            "banked_direct": row.banked_direct, "paid_out": row.paid_out,
            "reconciled_expected": row.reconciled_expected, "reconciled_fingerprint": row.reconciled_fingerprint,
            "variance_accepted_amount": row.variance_accepted_amount,
            "variance_accepted_reason": row.variance_accepted_reason,
            "variance_accepted_by_id": row.variance_accepted_by_id,
            "variance_accepted_at": row.variance_accepted_at.isoformat() if row.variance_accepted_at else None}


def save_reconciliation(day: date, user, cash_raw, mobile_raw=None, banked_raw=None, paid_out_raw=None, notes=None,
                        *, org_mobile_raw=None, org_account=None):
    """Save what the user has accounted for on ``day``. A blank/None extra field keeps its stored value; the
    cash count is always required. ``mobile_raw`` is money still in a PERSONAL wallet (recorded, not counted);
    ``org_mobile_raw`` + ``org_account`` is money in an authorised organisation account (counted).
    Returns (row, DayStatus). Creates no financial record."""
    cash = _parse("Cash counted", cash_raw)
    row = CollectionSession.query.filter_by(date=day).first()
    personal = _parse("Personal wallet", mobile_raw) if mobile_raw is not None else (row.mobile_money_held if row else None)
    org = (_parse("Organisation Mobile Money", org_mobile_raw) if org_mobile_raw is not None
           else (row.mobile_money_org if row else None))
    banked = _parse("Paid into the bank", banked_raw) if banked_raw is not None else (row.banked_direct if row else None)
    paid_out = _parse("Paid out", paid_out_raw) if paid_out_raw is not None else (row.paid_out if row else None)
    account = _check_org_account(org or 0, org_account if org_account is not None else (row.mobile_money_org_account if row else None))
    _check_backing(row.id if row else None, banked or 0, paid_out or 0)

    totals = day_totals(day)
    before = _snapshot(row) if row else None
    if row is None:
        row = CollectionSession(date=day, created_by_id=user.id)
        db.session.add(row)
    apply_snapshot(row, totals, cash)                      # the existing cash-only snapshot/difference, unchanged
    row.mobile_money_held, row.mobile_money_org, row.mobile_money_org_account = personal, org, account
    row.banked_direct, row.paid_out = banked, paid_out
    row.reconciled_expected = totals["OVERALL"]
    row.reconciled_fingerprint = fingerprint_for(day)
    row.reconciled_at, row.reconciled_by_id = datetime.utcnow(), user.id
    # A new count voids an earlier acceptance. What was accepted (amount, reason, who, when) is kept in the audit
    # record's "before" snapshot below, so the history is never lost.
    row.variance_accepted_amount = row.variance_accepted_reason = None
    row.variance_accepted_by_id = row.variance_accepted_at = None
    if notes is not None:
        row.notes = (notes or "").strip() or None
    db.session.flush()
    log_audit("CollectionSession", row.id, AuditAction.EDIT if before else AuditAction.CREATE, before=before,
              after={**_snapshot(row), "collection_date": day.isoformat(), "expected": totals["OVERALL"]},
              reason="Daily close reconciliation saved", user=user)
    return row, status_for(day)


def accept_variance(day: date, user, reason: str):
    """Admin only (route-enforced): accept the current difference with a reason. The difference is NOT cleared - it
    stays on record, is shown as "accepted" (never as balanced), is audited, and stops raising the alarm only until
    the day's entries or amounts change."""
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        raise ReconcileError(f"Give a reason (at least {MIN_REASON} characters) for accepting the difference.")
    row = CollectionSession.query.filter_by(date=day).first()
    st = status_for(day)
    if row is None or not st.has_close:
        raise ReconcileError("Save the daily close for this date first.")
    variance = st.accounted - st.total
    if variance == 0:
        raise ReconcileError("There is no difference to accept. If the entries changed, check them and save the daily "
                             "close again." if st.changed else "Nothing to accept: this day is already fully accounted for.")
    before = _snapshot(row)
    row.variance_accepted_amount = variance
    row.variance_accepted_reason = reason[:300]
    row.variance_accepted_by_id, row.variance_accepted_at = user.id, datetime.utcnow()
    row.reconciled_expected = st.total                       # re-baseline: later changes void the acceptance
    row.reconciled_fingerprint = fingerprint_for(day)
    db.session.flush()
    log_audit("CollectionSession", row.id, AuditAction.EDIT, before=before,
              after={**_snapshot(row), "collection_date": day.isoformat(), "accepted_variance": variance},
              reason=f"Difference accepted: {reason[:300]}", user=user)
    return row, status_for(day)
