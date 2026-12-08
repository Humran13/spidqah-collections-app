"""Individual Mukululo contributor statements (AGM reporting).

A statement is built from exactly two sources and never anything else:

  A. FINALIZED, Admin-matched, non-excluded historical BOOK entries of type
     MUKULULO dated before the go-live date (attribution detail of money
     already in the locked official totals); and
  B. ACTIVE Mukululo ``ContributionTransaction`` rows (voided ones never
     count). These are the live entries on/after go-live, plus any
     historical back-entry transactions dated earlier.

Friday and Sunday never appear. Unmatched, unfinalized or excluded book
entries never appear. A book line that exactly mirrors an existing
back-entry transaction (same contributor, date and amount) is counted once.

Reading/printing a statement writes nothing. Targets are presentation only.
All lookups are bulk queries (no per-contributor queries).
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional

from app.extensions import db
from app.models import (
    BookBatchStatus,
    CollectionType,
    ContributionTransaction,
    Contributor,
    ContributorAnnualMukululoTarget,
    HistoricalBookBatch,
    HistoricalBookEntry,
    TransactionStatus,
)
from app.services.report_filters import parse_iso_date
from app.services.settings import get_go_live_date
from app.utils import to_local


@dataclass
class StatementLine:
    date: date
    amount: int
    entered_on: Optional[date]      # None -> shown as an em dash
    source: str                     # "Live entry" | "Historical entry" | "Historical book"
    reference: str = ""
    note: str = ""


@dataclass
class ContributorStatement:
    contributor: Contributor
    start: date
    end: date
    lines: List[StatementLine] = field(default_factory=list)
    target: Optional[dict] = None

    @property
    def total(self) -> int:
        return sum(l.amount for l in self.lines)

    @property
    def count(self) -> int:
        return len(self.lines)

    @property
    def first_date(self):
        return self.lines[0].date if self.lines else None

    @property
    def latest_date(self):
        return self.lines[-1].date if self.lines else None


def statement_period(args, today: Optional[date] = None):
    """Resolve the reporting period from request args.

    Precedence: exact_date > from/to (either may be given) > year > the
    current calendar year. Returns (start, end, filter_args)."""
    today = today or date.today()
    exact = parse_iso_date(args.get("exact_date"))
    if exact:
        return exact, exact, {"exact_date": exact.isoformat()}
    d_from, d_to = parse_iso_date(args.get("date_from")), parse_iso_date(args.get("date_to"))
    if d_from or d_to:
        start = d_from or date(d_to.year, 1, 1)
        end = d_to or today
        if end < start:
            start, end = end, start
        return start, end, {"date_from": start.isoformat(), "date_to": end.isoformat()}
    try:
        year = int(args.get("year"))
    except (TypeError, ValueError):
        year = today.year
    if not 2000 <= year <= 2100:
        year = today.year
    return date(year, 1, 1), date(year, 12, 31), {"year": year}


def period_label(start: date, end: date) -> str:
    if start == end:
        return start.strftime("%d %b %Y")
    return f"{start.strftime('%d %b %Y')} - {end.strftime('%d %b %Y')}"


def build_statements(start: date, end: date, contributor_ids=None, include_zero=False):
    """Return a list of ContributorStatement sorted alphabetically.

    ``contributor_ids=None`` means every contributor with Mukululo activity
    in the period (plus all active contributors when ``include_zero``).
    """
    go_live = get_go_live_date()
    wanted = set(contributor_ids) if contributor_ids is not None else None

    # --- B. live / back-entry transactions ---------------------------------
    tq = (ContributionTransaction.query
          .filter(ContributionTransaction.status == TransactionStatus.ACTIVE,
                  ContributionTransaction.collection_type == CollectionType.MUKULULO,
                  ContributionTransaction.date >= start, ContributionTransaction.date <= end))
    if wanted is not None:
        tq = tq.filter(ContributionTransaction.contributor_id.in_(list(wanted)))
    transactions = tq.all()

    # --- A. finalized, matched historical book entries ---------------------
    bq = (HistoricalBookEntry.query.join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
          .filter(HistoricalBookBatch.status == BookBatchStatus.FINALIZED,
                  HistoricalBookEntry.excluded.is_(False),
                  HistoricalBookEntry.contributor_id.isnot(None),
                  HistoricalBookEntry.collection_type == CollectionType.MUKULULO,
                  HistoricalBookEntry.collection_date >= start, HistoricalBookEntry.collection_date <= end,
                  HistoricalBookEntry.collection_date < go_live))
    if wanted is not None:
        bq = bq.filter(HistoricalBookEntry.contributor_id.in_(list(wanted)))
    book_entries = bq.all()

    # Pre-go-live transactions mirror-check for the book entries of the same period.
    mirror = Counter()
    for t in transactions:
        if t.date < go_live:
            mirror[(t.contributor_id, t.date, t.amount)] += 1

    lines = defaultdict(list)
    for t in transactions:
        entered = to_local(t.created_at)
        lines[t.contributor_id].append(StatementLine(
            date=t.date, amount=t.amount, entered_on=entered.date() if entered else None,
            source="Historical entry" if t.date < go_live else "Live entry",
            reference="", note=t.note or ""))
    for e in sorted(book_entries, key=lambda x: (x.collection_date, x.id)):
        key = (e.contributor_id, e.collection_date, e.amount)
        if mirror[key] > 0:           # already represented by a back-entry transaction
            mirror[key] -= 1
            continue
        ref = f"Book p.{e.source_page}" + (f" r.{e.source_row}" if e.source_row else "")
        lines[e.contributor_id].append(StatementLine(
            date=e.collection_date, amount=e.amount, entered_on=e.reported_date,
            source="Historical book", reference=ref, note=e.note or ""))

    ids = set(lines)
    cq = Contributor.query.filter(Contributor.merged_into_id.is_(None))
    if include_zero:
        if wanted is None:
            cq = cq.filter(db.or_(Contributor.active.is_(True), Contributor.id.in_(list(ids) or [0])))
        else:
            cq = cq.filter(Contributor.id.in_(list(wanted)))
    else:
        if not ids:
            return []
        cq = cq.filter(Contributor.id.in_(list(ids)))
    contributors = cq.all()
    contributors.sort(key=lambda c: (c.name.casefold(), c.id))

    targets = _targets_for(start, end, [c.id for c in contributors])

    statements = []
    for c in contributors:
        st = ContributorStatement(contributor=c, start=start, end=end,
                                  lines=sorted(lines.get(c.id, []), key=lambda l: (l.date, l.entered_on or date.min)))
        tgt = targets.get(c.id)
        if tgt is not None:
            st.target = _target_view(tgt, st.total)
        statements.append(st)
    return statements


def _targets_for(start: date, end: date, contributor_ids):
    """Targets only apply when the period sits inside one calendar year."""
    if start.year != end.year or not contributor_ids:
        return {}
    rows = ContributorAnnualMukululoTarget.query.filter(
        ContributorAnnualMukululoTarget.year == start.year,
        ContributorAnnualMukululoTarget.contributor_id.in_(contributor_ids)).all()
    return {r.contributor_id: r for r in rows}


def _target_view(target, contributed: int) -> dict:
    remaining = max(0, target.amount - contributed)
    return {
        "year": target.year, "amount": target.amount, "note": target.note,
        "contributed": contributed, "remaining": remaining,
        "percent": int(round(contributed * 100 / target.amount)) if target.amount else 0,
    }


def build_statement_for(contributor: Contributor, start: date, end: date):
    result = build_statements(start, end, contributor_ids=[contributor.id], include_zero=True)
    if result:
        return result[0]
    # Inactive contributor with no activity: still render an (empty) statement.
    return ContributorStatement(contributor=contributor, start=start, end=end,
                                lines=[], target=None)


# --- Optional annual target (presentation only; zero accounting effect) ----

def get_target(contributor_id: int, year: int):
    return ContributorAnnualMukululoTarget.query.filter_by(contributor_id=contributor_id, year=year).first()
