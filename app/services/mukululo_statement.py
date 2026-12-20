"""Individual Mukululo contributor statements (AGM reporting).

A statement is built from exactly two sources, split STRUCTURALLY at the
go-live (cutover) date, and never anything else:

  PRE-GO-LIVE  (date <  go-live): ONLY Admin-confirmed, non-excluded
     historical BOOK entries of type MUKULULO. "Confirmed" means either the
     entry's batch is FINALIZED, or the Admin assigned it through the Mukululo
     migration (match_source MIGRATION). An assignment is therefore visible in
     the contributor's reports the moment it is made - finalizing the migration
     only verifies completeness and closes it. Ordinary
     ``ContributionTransaction`` rows dated before go-live (including
     historical back-entries) are NEVER read, so they cannot overlap or
     double-count with the book attribution of the locked official totals.
  ON/AFTER GO-LIVE (date >= go-live): ACTIVE Mukululo
     ``ContributionTransaction`` rows (voided ones never count).

Each source query carries its own side of the boundary, so no
contributor/date/amount de-duplication is needed or used. Friday and Sunday
never appear. Unmatched, excluded, or unconfirmed (draft, not migration-assigned)
book entries never appear.

Reading/printing a statement writes nothing. Targets are presentation only.
All lookups are bulk queries (no per-contributor queries).
"""
from collections import defaultdict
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


HISTORICAL_SOURCE = "Historical book"
LIVE_SOURCE = "Live entry"
MIGRATION_MATCH = "MIGRATION"   # == mukululo_migration.MATCH_SOURCE (kept here so reports never import the migration screen)
FINALIZED_KEY = "mukululo_migration_finalized_at"


def book_confirmed():
    """SQL condition: a historical book entry whose attribution is confirmed.

    Finalized batch, OR assigned by an Admin through the migration. Single
    definition used by the statements, the contributor page and the audit view."""
    return db.or_(HistoricalBookBatch.status == BookBatchStatus.FINALIZED,
                  HistoricalBookEntry.match_source == MIGRATION_MATCH)


def migration_open() -> bool:
    """The migration screen is switched on and not finalized: assignments can still be managed."""
    from flask import current_app
    from app.services.settings import get_setting
    return bool(current_app.config.get("MUKULULO_MIGRATION_ENABLED", True)) and not get_setting(FINALIZED_KEY)


def migration_incomplete() -> bool:
    """True while the one-time Mukululo book migration is in progress.

    Reports generated now may still be missing contributions that have not been
    assigned yet, so they are marked provisional. False once the migration is
    finalized, switched off, or was never used."""
    if not migration_open():
        return False
    from app.models import MukululoBookStaging
    return bool(db.session.query(HistoricalBookEntry.id)
                .filter(HistoricalBookEntry.collection_type == CollectionType.MUKULULO,
                        HistoricalBookEntry.excluded.is_(False),
                        HistoricalBookEntry.match_source == MIGRATION_MATCH).first()
                or db.session.query(MukululoBookStaging.id).first())


PROVISIONAL_NOTE = ("PROVISIONAL - the Mukululo book migration is not complete yet. Some historical book "
                    "contributions may not be attributed to contributors, so this report may be missing amounts.")
# Discreet wording used on printed/PDF reports instead of the on-screen warning box.
PRINT_NOTE = "Report based on recorded contributions to date; historical records may be incomplete."


@dataclass
class StatementLine:
    date: date
    amount: int
    entered_on: Optional[date]      # None -> shown as an em dash
    source: str                     # "Live entry" | "Historical book"
    reference: str = ""
    note: str = ""
    book_name: str = ""             # historical lines: the raw book spelling, exactly as recorded


@dataclass
class ContributorStatement:
    contributor: Contributor
    start: date
    end: date
    lines: List[StatementLine] = field(default_factory=list)
    target: Optional[dict] = None
    provisional: bool = False       # generated while the book migration is still open

    @property
    def total(self) -> int:
        return sum(l.amount for l in self.lines)

    @property
    def count(self) -> int:
        return len(self.lines)

    # Subtotals by source. They always add up to ``total`` (every line is exactly one of the two).
    @property
    def historical_total(self) -> int:
        return sum(l.amount for l in self.lines if l.source == HISTORICAL_SOURCE)

    @property
    def live_total(self) -> int:
        return sum(l.amount for l in self.lines if l.source != HISTORICAL_SOURCE)

    @property
    def historical_count(self) -> int:
        return sum(1 for l in self.lines if l.source == HISTORICAL_SOURCE)

    @property
    def live_count(self) -> int:
        return self.count - self.historical_count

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

    # --- B. live transactions: ON/AFTER go-live only -----------------------
    # Pre-go-live ContributionTransaction rows (incl. historical back-entries)
    # are excluded here, structurally. The book layer explains that period.
    tq = (ContributionTransaction.query
          .filter(ContributionTransaction.status == TransactionStatus.ACTIVE,
                  ContributionTransaction.collection_type == CollectionType.MUKULULO,
                  ContributionTransaction.date >= go_live,
                  ContributionTransaction.date >= start, ContributionTransaction.date <= end))
    if wanted is not None:
        tq = tq.filter(ContributionTransaction.contributor_id.in_(list(wanted)))
    transactions = tq.all()

    # --- A. confirmed, matched historical book entries: PRE-go-live only ---
    bq = (HistoricalBookEntry.query.join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
          .filter(book_confirmed(),
                  HistoricalBookEntry.excluded.is_(False),
                  HistoricalBookEntry.contributor_id.isnot(None),
                  HistoricalBookEntry.collection_type == CollectionType.MUKULULO,
                  HistoricalBookEntry.collection_date >= start, HistoricalBookEntry.collection_date <= end,
                  HistoricalBookEntry.collection_date < go_live))
    if wanted is not None:
        bq = bq.filter(HistoricalBookEntry.contributor_id.in_(list(wanted)))
    book_entries = bq.all()

    lines = defaultdict(list)
    for t in transactions:
        entered = to_local(t.created_at)
        lines[t.contributor_id].append(StatementLine(
            date=t.date, amount=t.amount, entered_on=entered.date() if entered else None,
            source=LIVE_SOURCE,
            reference="", note=t.note or ""))
    for e in sorted(book_entries, key=lambda x: (x.collection_date, x.id)):
        page = e.source_page or ""
        ref = (f"Book p.{page}" if page[:1].isdigit() else page) + (f" r.{e.source_row}" if e.source_row else "")
        lines[e.contributor_id].append(StatementLine(
            date=e.collection_date, amount=e.amount, entered_on=e.reported_date,
            source=HISTORICAL_SOURCE, reference=ref, note=e.note or "", book_name=e.book_name))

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
    provisional = migration_incomplete()

    statements = []
    for c in contributors:
        st = ContributorStatement(contributor=c, start=start, end=end,
                                  lines=sorted(lines.get(c.id, []), key=lambda l: (l.date, l.entered_on or date.min)),
                                  provisional=provisional)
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
                                lines=[], target=None, provisional=migration_incomplete())


# --- Optional annual target (presentation only; zero accounting effect) ----

def book_names_for(contributor_id: int):
    """The exact raw book spellings attributed to a contributor (Mukululo only), with totals.

    Permanent audit/detail view - it reads only the entries, so it keeps working
    after the temporary migration screen is removed. ``pending`` counts rows that are
    attributed but not confirmed (not in statement totals) - a migration assignment is confirmed."""
    from sqlalchemy import case, func
    rows = (db.session.query(HistoricalBookEntry.book_name, func.count(HistoricalBookEntry.id),
                             func.sum(HistoricalBookEntry.amount), func.min(HistoricalBookEntry.collection_date),
                             func.max(HistoricalBookEntry.collection_date),
                             func.sum(case((book_confirmed(), 0), else_=1)))
            .join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
            .filter(HistoricalBookEntry.contributor_id == contributor_id, HistoricalBookEntry.excluded.is_(False),
                    HistoricalBookEntry.collection_type == CollectionType.MUKULULO)
            .group_by(HistoricalBookEntry.book_name).all())
    out = [{"name": n, "rows": c, "amount": int(a), "first": f, "last": l, "pending": int(p or 0)}
           for n, c, a, f, l, p in rows]
    out.sort(key=lambda r: (r["name"].casefold(), r["name"]))
    return out


def get_target(contributor_id: int, year: int):
    return ContributorAnnualMukululoTarget.query.filter_by(contributor_id=contributor_id, year=year).first()


def historical_entries(contributor_id: int, start: date = None, end: date = None):
    """The contributor's confirmed pre-go-live book entries, oldest first.

    Exactly the rows the statement counts (same ``book_confirmed`` rule and the
    same go-live boundary), so this page and every report always agree."""
    go_live = get_go_live_date()
    q = (HistoricalBookEntry.query.join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
         .filter(book_confirmed(), HistoricalBookEntry.excluded.is_(False),
                 HistoricalBookEntry.contributor_id == contributor_id,
                 HistoricalBookEntry.collection_type == CollectionType.MUKULULO,
                 HistoricalBookEntry.collection_date < go_live))
    if start:
        q = q.filter(HistoricalBookEntry.collection_date >= start)
    if end:
        q = q.filter(HistoricalBookEntry.collection_date <= end)
    return q.order_by(HistoricalBookEntry.collection_date, HistoricalBookEntry.id).all()
