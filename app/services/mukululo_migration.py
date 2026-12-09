"""One-time MUKULULO book-name attribution workflow (temporary Admin screen).

What this does: lets an Admin say "these raw book spellings belong to this
EXISTING contributor". That sets ``HistoricalBookEntry.contributor_id`` on the
Mukululo book rows carrying exactly those spellings - the same attribution
field the strict-cutover statements already read once the batch is finalized.

What it never does:
  * change an amount, date, raw name, raw line, page/row/batch or any other
    source detail - only the attribution columns move;
  * touch ContributionTransaction, official totals, deposits, banking, Mukululo
    use, Daily Close or either reconciliation (nothing here imports them);
  * create, rename, merge or delete a contributor, or fuzzy-match anything:
    a spelling is a RAW name, compared exactly (case-sensitive, whitespace as
    transcribed), and only an Admin decision attributes it;
  * look at Friday / Sunday rows. Every query is pinned to
    ``collection_type == MUKULULO`` here in the service, not in the UI.

The permanent result lives in the normal data (entries + statements). This
module and its blueprint are the removable part: delete the blueprint
registration and the screen is gone, the attribution, audit trail and
contributor reports are unaffected.

Rows whose amount could not be read from the source workbook are NOT lost and
NOT invented: they wait in a temporary staging table ("Needs Amount") with every
source detail intact and no amount, counted in nothing. An Admin reads the amount
off the physical book and the row is then promoted into a normal historical
entry (and so joins the unmatched-name pool), or - if it cannot be recovered -
explicitly excluded with a reason. Finalization is blocked until none is left
unresolved. Every step is audited and stays visible in the history.

Audit: every attributed row gets a per-entry audit record (the existing
mechanism) and every spelling-level decision gets one ``MukululoBookAssignment``
record (assign / unassign / reassign, who, when, from -> to, rows, amount).
"""
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import case, func

from app.extensions import db
from app.models import (
    AppSetting,
    AuditAction,
    AuditLog,
    BookBatchStatus,
    CollectionType,
    Contributor,
    HistoricalBookBatch,
    HistoricalBookEntry,
    MukululoBookStaging,
    utcnow,
)
from app.services import historical_book as hb
from app.services.audit import log_audit
from app.services.settings import get_setting, set_setting
from app.utils import parse_amount_ugx

ENTITY = "MukululoBookAssignment"
ENTITY_STAGING = "MukululoBookStaging"
STAGING = MukululoBookStaging
SOURCE_PAGE = "Book 2026"
DEFAULT_BATCH_NAME = "Mukululo book migration"
MIN_REASON = 5
MATCH_SOURCE = "MIGRATION"
FINALIZED_KEY = "mukululo_migration_finalized_at"
FINALIZED_BY_KEY = "mukululo_migration_finalized_by"
MUK = CollectionType.MUKULULO
SORTS = ("name", "amount", "rows", "first", "last")


class MigrationError(ValueError):
    """A business-rule refusal. The message is safe to show."""


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def finalized_at():
    raw = get_setting(FINALIZED_KEY)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def is_finalized() -> bool:
    return finalized_at() is not None


def _require_open():
    if is_finalized():
        raise MigrationError("The Mukululo migration is finalized and read-only. "
                             "Nothing can be assigned, unassigned or reassigned from this screen.")


def scope():
    """Every Mukululo book entry that takes part (excluded rows never do)."""
    return HistoricalBookEntry.query.filter(HistoricalBookEntry.collection_type == MUK,
                                            HistoricalBookEntry.excluded.is_(False))


def _scope_cols(*cols):
    return db.session.query(*cols).filter(HistoricalBookEntry.collection_type == MUK,
                                          HistoricalBookEntry.excluded.is_(False))


# ---------------------------------------------------------------------------
# Contributors (always read live from the contributors table)
# ---------------------------------------------------------------------------

def live_contributors(q=""):
    """Current, usable contributors. Newly created ones appear immediately."""
    query = Contributor.query.filter(Contributor.merged_into_id.is_(None), Contributor.active.is_(True))
    q = (q or "").strip()
    if q:
        query = query.filter(db.or_(Contributor.name_normalized.like(f"%{Contributor.normalize(q)}%"),
                                    Contributor.phone.like(f"%{q}%")))
    return query.order_by(func.lower(Contributor.name), Contributor.id).all()


def get_target_contributor(contributor_id):
    c = db.session.get(Contributor, contributor_id) if contributor_id else None
    if c is None:
        raise MigrationError("Choose a system contributor first.")
    if c.merged_into_id is not None or not c.active:
        raise MigrationError("That contributor is inactive or merged. Choose the current record.")
    return c


def attributed_by_contributor(contributor_ids):
    """{contributor_id: (rows, amount, names)} of Mukululo book rows attributed to each - one query."""
    if not contributor_ids:
        return {}
    rows = (_scope_cols(HistoricalBookEntry.contributor_id, func.count(HistoricalBookEntry.id),
                        func.coalesce(func.sum(HistoricalBookEntry.amount), 0),
                        func.count(func.distinct(HistoricalBookEntry.book_name)))
            .filter(HistoricalBookEntry.contributor_id.in_(list(contributor_ids)))
            .group_by(HistoricalBookEntry.contributor_id).all())
    return {cid: (n, int(a), names) for cid, n, a, names in rows}


# ---------------------------------------------------------------------------
# Raw names (aggregated in SQL - no per-name queries)
# ---------------------------------------------------------------------------

def name_groups(status="unmatched", q="", sort="name", desc=False):
    """One row per exact raw book spelling.

    status: unmatched (any row still unattributed) | matched (every row attributed) | all
    """
    unm = func.sum(case((HistoricalBookEntry.contributor_id.is_(None), 1), else_=0))
    unm_amt = func.sum(case((HistoricalBookEntry.contributor_id.is_(None), HistoricalBookEntry.amount), else_=0))
    locked = func.sum(case((HistoricalBookBatch.status == BookBatchStatus.FINALIZED, 1), else_=0))
    flagged = func.sum(case((HistoricalBookEntry.review_note.isnot(None), 1), else_=0))
    query = (_scope_cols(HistoricalBookEntry.book_name, func.count(HistoricalBookEntry.id),
                         func.coalesce(func.sum(HistoricalBookEntry.amount), 0),
                         func.min(HistoricalBookEntry.collection_date), func.max(HistoricalBookEntry.collection_date),
                         unm, unm_amt, locked, flagged)
             .join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
             .group_by(HistoricalBookEntry.book_name))
    q = (q or "").strip()
    if q:
        query = query.filter(HistoricalBookEntry.book_name_normalized.like(f"%{hb.normalize_book_name(q)}%"))
    out = []
    for name, n, amount, first, last, u, u_amt, lk, fl in query.all():
        u, u_amt = int(u or 0), int(u_amt or 0)
        if status == "unmatched" and u == 0:
            continue
        if status == "matched" and u > 0:
            continue
        out.append({"name": name, "rows": n, "amount": int(amount), "first": first, "last": last,
                    "unmatched_rows": u, "unmatched_amount": u_amt, "matched_rows": n - u,
                    "matched_amount": int(amount) - u_amt, "locked_rows": int(lk or 0), "flagged": int(fl or 0)})
    keys = {"name": lambda g: (g["name"].casefold(), g["name"]), "amount": lambda g: (g["amount"], g["name"].casefold()),
            "rows": lambda g: (g["rows"], g["name"].casefold()), "first": lambda g: (g["first"], g["name"].casefold()),
            "last": lambda g: (g["last"], g["name"].casefold())}
    out.sort(key=keys.get(sort, keys["name"]), reverse=bool(desc))
    return out


def holders_of(names):
    """{name: [(contributor_id, contributor_name, rows, amount), ...]} for attributed rows."""
    if not names:
        return {}
    rows = (_scope_cols(HistoricalBookEntry.book_name, HistoricalBookEntry.contributor_id, Contributor.name,
                        func.count(HistoricalBookEntry.id), func.sum(HistoricalBookEntry.amount))
            .join(Contributor, Contributor.id == HistoricalBookEntry.contributor_id)
            .filter(HistoricalBookEntry.book_name.in_(list(names)))
            .group_by(HistoricalBookEntry.book_name, HistoricalBookEntry.contributor_id, Contributor.name)
            .order_by(Contributor.name).all())
    out = {}
    for name, cid, cname, n, amount in rows:
        out.setdefault(name, []).append((cid, cname, n, int(amount)))
    return out


def name_lines(name):
    """Every contribution under one exact raw spelling (for the expandable detail)."""
    return (scope().filter(HistoricalBookEntry.book_name == name)
            .order_by(HistoricalBookEntry.collection_date, HistoricalBookEntry.id).all())


def assigned_groups(contributor_id=None):
    """Attributed (spelling, contributor) pairs with their totals - what can be undone / moved."""
    query = (_scope_cols(HistoricalBookEntry.book_name, HistoricalBookEntry.contributor_id, Contributor.name,
                         func.count(HistoricalBookEntry.id), func.sum(HistoricalBookEntry.amount),
                         func.min(HistoricalBookEntry.collection_date), func.max(HistoricalBookEntry.collection_date),
                         func.max(HistoricalBookEntry.matched_at),
                         func.sum(case((HistoricalBookBatch.status == BookBatchStatus.FINALIZED, 1), else_=0)))
             .join(Contributor, Contributor.id == HistoricalBookEntry.contributor_id)
             .join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
             .group_by(HistoricalBookEntry.book_name, HistoricalBookEntry.contributor_id, Contributor.name))
    if contributor_id:
        query = query.filter(HistoricalBookEntry.contributor_id == contributor_id)
    rows = query.all()
    out = [{"name": n, "contributor_id": cid, "contributor": cn, "rows": c, "amount": int(a), "first": f, "last": l,
            "matched_at": m, "locked_rows": int(lk or 0)} for n, cid, cn, c, a, f, l, m, lk in rows]
    out.sort(key=lambda g: (g["contributor"].casefold(), g["name"].casefold()))
    return out


# ---------------------------------------------------------------------------
# Needs Amount: Mukululo rows whose amount could not be read (staging only)
# ---------------------------------------------------------------------------

def staging_counts():
    """Counts only - a staging row carries no money and is in no total."""
    by = dict(db.session.query(STAGING.status, func.count(STAGING.id)).group_by(STAGING.status).all())
    needs = STAGING.NEEDS_AMOUNT
    unresolved_names = (db.session.query(func.count(func.distinct(STAGING.book_name)))
                        .filter(STAGING.status == needs).scalar() or 0)
    waiting = {n for (n,) in db.session.query(STAGING.book_name).filter(STAGING.status == needs).distinct()}
    present = ({n for (n,) in db.session.query(HistoricalBookEntry.book_name)
                .filter(HistoricalBookEntry.collection_type == MUK, HistoricalBookEntry.book_name.in_(waiting)).distinct()}
               if waiting else set())
    only_here = len(waiting - present)
    return {"unresolved_rows": by.get(needs, 0), "unresolved_names": unresolved_names,
            "unresolved_names_only": only_here,
            "resolved_rows": by.get(STAGING.RESOLVED, 0), "excluded_unresolved_rows": by.get(STAGING.EXCLUDED, 0)}


def staging_rows(status=None):
    query = STAGING.query
    if status in (STAGING.NEEDS_AMOUNT, STAGING.RESOLVED, STAGING.EXCLUDED):
        query = query.filter(STAGING.status == status)
    return query.order_by(STAGING.collection_date, STAGING.id).all()


def get_staging(row_id):
    row = db.session.get(STAGING, row_id) if row_id else None
    if row is None:
        raise MigrationError("That unresolved row was not found.")
    return row


def stage_rows(rows, user, batch=None, source_page=SOURCE_PAGE):
    """Park Mukululo lines that have no readable amount. Idempotent per source line.

    ``rows`` are dicts with source_line, collection_date (date), book_name and
    optional raw_date / raw_line / review_note. Nothing is invented and nothing
    is counted: no amount is stored. Returns {"staged", "existing", "present"}.
    """
    out = {"staged": 0, "existing": 0, "present": 0}
    for r in rows:
        line = str(r["source_line"]).strip()
        if STAGING.query.filter_by(source_page=source_page, source_row=line).first():
            out["existing"] += 1
            continue
        if (HistoricalBookEntry.query.filter_by(source_page=source_page, source_row=line,
                                                collection_type=MUK).first()):
            out["present"] += 1          # already stored (e.g. entered by hand) - nothing to resolve
            continue
        row = STAGING(source_page=source_page, source_row=line, collection_date=r["collection_date"],
                      raw_date=(r.get("raw_date") or None) and r["raw_date"][:60],
                      book_name=" ".join(str(r["book_name"]).split())[:200],
                      raw_line=(r.get("raw_line") or None) and r["raw_line"][:500],
                      review_note=(r.get("review_note") or None) and r["review_note"][:500],
                      batch_id=batch.id if batch is not None else None, status=STAGING.NEEDS_AMOUNT,
                      created_by_id=user.id)
        db.session.add(row)
        db.session.flush()
        log_audit(ENTITY_STAGING, row.id, AuditAction.CREATE,
                  after={"event": "STAGED_NO_AMOUNT", "source_line": row.source_row, "book_name": row.book_name,
                         "date": row.collection_date, "rows": 1, "amount": 0}, user=user)
        out["staged"] += 1
    return out


def _require_needs_amount(row):
    _require_open()
    if row.status != STAGING.NEEDS_AMOUNT:
        label = {STAGING.RESOLVED: "already resolved", STAGING.EXCLUDED: "excluded"}.get(row.status, row.status)
        raise MigrationError(f"Source line {row.source_row} is {label}.")


def resolve_amount(row_id, amount_text, user, confirm):
    """An Admin read the amount off the physical book: promote the row into the
    normal historical architecture. The exact raw name and every source detail
    carry over; the row is NOT matched to anyone and no contributor is created."""
    row = get_staging(row_id)
    _require_needs_amount(row)
    if not confirm:
        raise MigrationError("Tick the confirmation box: the amount must be the one written in the physical book.")
    try:
        amount = parse_amount_ugx(amount_text)
    except ValueError as exc:
        raise MigrationError(f"Amount (UGX): {exc}.")
    batch = db.session.get(HistoricalBookBatch, row.batch_id) if row.batch_id else None
    if batch is None:
        batch = HistoricalBookBatch.query.filter_by(name=DEFAULT_BATCH_NAME).first()
    if batch is None:
        batch = hb.create_batch(DEFAULT_BATCH_NAME, "Mukululo rows from the reviewed book workbook", user)
    raw = {"source_page": row.source_page, "source_row": row.source_row, "collection_date": row.collection_date.isoformat(),
           "collection_type": "MUKULULO", "book_name": row.book_name, "amount": amount, "raw_line": row.raw_line,
           "raw_date": row.raw_date, "review_note": row.review_note}
    try:
        entry = hb.add_single_entry(batch, raw, user)
    except hb.HistoricalBookError as exc:
        raise MigrationError(str(exc))
    row.status = STAGING.RESOLVED
    row.amount = amount
    row.entry_id = entry.id
    row.batch_id = batch.id
    row.resolved_by_id = user.id
    row.resolved_at = utcnow()
    log_audit(ENTITY_STAGING, row.id, AuditAction.EDIT,
              before={"status": STAGING.NEEDS_AMOUNT, "amount": None},
              after={"event": "RESOLVE_AMOUNT", "source_line": row.source_row, "book_name": row.book_name,
                     "date": row.collection_date, "rows": 1, "amount": amount, "entry_id": entry.id}, user=user)
    db.session.flush()
    return row


def exclude_unresolved(row_id, reason, user, confirm):
    """The row cannot be recovered from the physical book. Never silent: a reason,
    a confirmation and an audit record are required, and the row stays visible."""
    row = get_staging(row_id)
    _require_needs_amount(row)
    reason = " ".join((reason or "").split())
    if len(reason) < MIN_REASON:
        raise MigrationError("Give a reason (at least a few words) for excluding an unresolved row.")
    if len(reason) > 500:
        raise MigrationError("The reason is too long (max 500 characters).")
    if not confirm:
        raise MigrationError("Tick the confirmation box to exclude this row.")
    row.status = STAGING.EXCLUDED
    row.exclusion_reason = reason
    row.excluded_by_id = user.id
    row.excluded_at = utcnow()
    log_audit(ENTITY_STAGING, row.id, AuditAction.EDIT, before={"status": STAGING.NEEDS_AMOUNT},
              after={"event": "EXCLUDE_UNRESOLVED", "source_line": row.source_row, "book_name": row.book_name,
                     "date": row.collection_date, "rows": 1, "amount": 0}, reason=reason, user=user)
    db.session.flush()
    return row


def restore_unresolved(row_id, user):
    """Take an excluded unresolved row back to Needs Amount (audited)."""
    row = get_staging(row_id)
    _require_open()
    if row.status != STAGING.EXCLUDED:
        raise MigrationError(f"Source line {row.source_row} is not excluded.")
    before_reason = row.exclusion_reason
    row.status = STAGING.NEEDS_AMOUNT
    row.exclusion_reason = row.excluded_by_id = row.excluded_at = None
    log_audit(ENTITY_STAGING, row.id, AuditAction.EDIT, before={"status": STAGING.EXCLUDED, "reason": before_reason},
              after={"event": "RESTORE_UNRESOLVED", "source_line": row.source_row, "book_name": row.book_name,
                     "date": row.collection_date, "rows": 1, "amount": 0}, user=user)
    db.session.flush()
    return row


# ---------------------------------------------------------------------------
# Progress and verification (all aggregate queries)
# ---------------------------------------------------------------------------

def progress():
    unm = func.sum(case((HistoricalBookEntry.contributor_id.is_(None), 1), else_=0))
    unm_amt = func.sum(case((HistoricalBookEntry.contributor_id.is_(None), HistoricalBookEntry.amount), else_=0))
    n, amount, u, u_amt = _scope_cols(func.count(HistoricalBookEntry.id),
                                      func.coalesce(func.sum(HistoricalBookEntry.amount), 0), unm, unm_amt).one()
    u, u_amt = int(u or 0), int(u_amt or 0)
    names_total = _scope_cols(func.count(func.distinct(HistoricalBookEntry.book_name))).scalar() or 0
    names_unmatched = (_scope_cols(func.count(func.distinct(HistoricalBookEntry.book_name)))
                       .filter(HistoricalBookEntry.contributor_id.is_(None)).scalar() or 0)
    excluded = (db.session.query(func.count(HistoricalBookEntry.id), func.coalesce(func.sum(HistoricalBookEntry.amount), 0))
                .filter(HistoricalBookEntry.collection_type == MUK, HistoricalBookEntry.excluded.is_(True)).one())
    st = staging_counts()
    return {
        **st,
        "names_total": names_total, "names_unmatched": names_unmatched, "names_matched": names_total - names_unmatched,
        "rows_total": n, "rows_matched": n - u, "rows_unmatched": u,
        "amount_total": int(amount), "amount_attributed": int(amount) - u_amt, "amount_unmatched": u_amt,
        "excluded_rows": excluded[0], "excluded_amount": int(excluded[1]),
    }


def verification():
    """Everything the final screen shows, plus what blocks finalization."""
    p = progress()
    batch_ids = [b for (b,) in _scope_cols(HistoricalBookEntry.batch_id).distinct().all()]
    batches = HistoricalBookBatch.query.filter(HistoricalBookBatch.id.in_(batch_ids)).all() if batch_ids else []
    blockers, notes = [], []
    if p["rows_total"] == 0:
        blockers.append("There are no Mukululo book entries to migrate. Import the book data first.")
    if p["unresolved_rows"]:
        lines = ", ".join(r.source_row for r in staging_rows(STAGING.NEEDS_AMOUNT)[:12])
        blockers.append(f"{p['unresolved_rows']} Mukululo row(s) still need an amount (source line {lines}"
                        f"{', ...' if p['unresolved_rows'] > 12 else ''}). Enter the amount from the physical book, or "
                        "exclude the row with a reason if it cannot be recovered. Names that appear only on these rows "
                        "have not reached the matching list yet.")
    if p["names_unmatched"]:
        blockers.append(f"{p['names_unmatched']} raw name(s) ({p['rows_unmatched']} row(s), UGX {p['amount_unmatched']:,}) "
                        "are still unmatched. Assign them to a contributor, or exclude the row in Historical Records "
                        "with a reason if it must not be attributed.")
    for b in batches:
        if b.status == BookBatchStatus.FINALIZED:
            continue
        chk = hb.finalize_check(b)
        for msg in chk["blockers"]:
            blockers.append(f'Batch "{b.name}": {msg}')
    mixed = []
    for b in batches:
        if b.status == BookBatchStatus.DRAFT:
            other = (HistoricalBookEntry.query.filter(HistoricalBookEntry.batch_id == b.id,
                                                      HistoricalBookEntry.collection_type != MUK).count())
            if other:
                mixed.append(b.name)
    if mixed:
        blockers.append("Batch(es) " + ", ".join(f'"{m}"' for m in mixed) +
                        " also hold Friday/Sunday lines, so they cannot be finalized from the Mukululo migration. "
                        "Finalize them in Historical Records.")
    if p["excluded_rows"]:
        notes.append(f"{p['excluded_rows']} excluded Mukululo row(s), UGX {p['excluded_amount']:,}, are kept in the "
                     "book detail but never attributed to anyone (reason recorded on each).")
    official = [r for r in hb.reconcile(include_draft=True) if r["type"] == MUK]
    official_total = sum(r["official"] for r in official)
    official_attributed = sum(r["attributed"] for r in official)
    if official_total != official_attributed:
        notes.append(f"Official Mukululo totals (UGX {official_total:,}) exceed the book detail attributed to "
                     f"contributors (UGX {official_attributed:,}) by UGX {official_total - official_attributed:,}. "
                     "That remainder stays unattributed - it is never assigned to anyone and no total changes.")
    all_book_rows = db.session.query(func.count(HistoricalBookEntry.id)).filter(HistoricalBookEntry.collection_type == MUK).scalar() or 0
    return {**p, "difference": p["amount_total"] - p["amount_attributed"], "blockers": blockers, "notes": notes,
            "official_total": official_total, "official_attributed": official_attributed,
            "official_remainder": official_total - official_attributed,
            "source_rows": all_book_rows + p["unresolved_rows"] + p["excluded_unresolved_rows"],
            "unresolved": staging_rows(STAGING.NEEDS_AMOUNT), "excluded_unresolved": staging_rows(STAGING.EXCLUDED),
            "batches": batches, "can_finalize": not blockers and not is_finalized(), "finalized_at": finalized_at()}


def finalize(user, confirm, note=None):
    """Admin-only (route-enforced). Finalizes the DRAFT batches that hold the
    Mukululo entries and marks the migration complete/read-only. Deletes and
    changes no financial data."""
    if is_finalized():
        raise MigrationError("The migration is already finalized.")
    if not confirm:
        raise MigrationError("Tick the confirmation box to finalize the migration.")
    v = verification()
    if v["blockers"]:
        raise MigrationError("Cannot finalize yet: " + " ".join(v["blockers"]))
    for b in v["batches"]:
        if b.status == BookBatchStatus.DRAFT:
            hb.finalize_batch(b, user, acknowledged=True, note=note or "Mukululo book migration finalized")
    set_setting(FINALIZED_KEY, utcnow().isoformat(), user_id=user.id)
    set_setting(FINALIZED_BY_KEY, str(user.id), user_id=user.id)
    log_audit(ENTITY, None, AuditAction.LOCK,
              after={"event": "FINALIZE", "names": v["names_total"], "rows": v["rows_total"],
                     "amount": v["amount_total"], "attributed": v["amount_attributed"],
                     "excluded_rows": v["excluded_rows"], "unresolved_rows": v["unresolved_rows"],
                     "excluded_unresolved_rows": v["excluded_unresolved_rows"], "note": (note or "")[:300]}, user=user)
    return v


# ---------------------------------------------------------------------------
# Assignment / unassignment / reassignment
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    action: str                                   # assign | unassign | reassign
    target: object = None                         # Contributor (assign / reassign)
    source: object = None                         # Contributor (unassign / reassign)
    items: list = field(default_factory=list)     # [{name, rows, amount, first, last}]
    skipped: list = field(default_factory=list)   # [(name, reason)]
    entry_ids: list = field(default_factory=list)

    @property
    def rows(self):
        return sum(i["rows"] for i in self.items)

    @property
    def amount(self):
        return sum(i["amount"] for i in self.items)

    @property
    def names(self):
        return [i["name"] for i in self.items]

    def signature(self):
        return f"{self.rows}:{self.amount}"


def _clean_names(names):
    seen, out = set(), []
    for n in names or []:
        n = " ".join((n or "").split())
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _summarise(name, entries):
    return {"name": name, "rows": len(entries), "amount": sum(e.amount for e in entries),
            "first": min(e.collection_date for e in entries), "last": max(e.collection_date for e in entries)}


def _locked(entries):
    return [e for e in entries if e.batch.status == BookBatchStatus.FINALIZED]


def plan_assign(names, contributor_id):
    """Preview/validate assigning raw spellings to one existing contributor. Pure read."""
    _require_open()
    target = get_target_contributor(contributor_id)
    names = _clean_names(names)
    if not names:
        raise MigrationError("Select at least one book name.")
    plan = Plan("assign", target=target)
    for name in names:
        entries = scope().filter(HistoricalBookEntry.book_name == name).all()
        if not entries:
            raise MigrationError(f'"{name}" is not a Mukululo book name.')
        todo = [e for e in entries if e.contributor_id is None]
        if not todo:
            plan.skipped.append((name, "already assigned"))
            continue
        if _locked(todo):
            raise MigrationError(f'"{name}" is in a finalized batch. Reopen the batch in Historical Records first.')
        plan.items.append(_summarise(name, todo))
        plan.entry_ids.extend(e.id for e in todo)
    if not plan.items:
        raise MigrationError("Every selected name is already assigned.")
    return plan


def plan_change(action, name, from_id, to_id=None):
    """Preview/validate unassigning or reassigning one (spelling, contributor) group."""
    _require_open()
    name = " ".join((name or "").split())
    source = db.session.get(Contributor, from_id) if from_id else None
    if source is None:
        raise MigrationError("Choose the current contributor.")
    entries = (scope().filter(HistoricalBookEntry.book_name == name, HistoricalBookEntry.contributor_id == source.id).all())
    if not entries:
        raise MigrationError(f'"{name}" is not currently assigned to {source.name}.')
    if _locked(entries):
        raise MigrationError("These rows are in a finalized batch. Reopen the batch in Historical Records first.")
    plan = Plan(action, source=source, items=[_summarise(name, entries)], entry_ids=[e.id for e in entries])
    if action == "reassign":
        plan.target = get_target_contributor(to_id)
        if plan.target.id == source.id:
            raise MigrationError("That is already the current contributor.")
    elif action != "unassign":
        raise MigrationError("Unknown action.")
    return plan


def _attribute(entry, contributor, user, event):
    """Move ONLY the attribution columns; every source field is left alone."""
    before = {"contributor_id": entry.contributor_id, "match_source": entry.match_source}
    if contributor is None:
        hb._clear_match(entry)
    else:
        entry.contributor_id = contributor.id
        entry.match_source = MATCH_SOURCE
        entry.matched_by_id = user.id
        entry.matched_at = utcnow()
    log_audit(hb.ENTITY_ENTRY, entry.id, AuditAction.EDIT, before=before,
              after={"event": event, "book_name": entry.book_name,
                     "contributor_id": contributor.id if contributor else None,
                     "contributor": contributor.name if contributor else None, "match_source": entry.match_source},
              user=user)


def apply(plan, user, expected=None):
    """Commit a previewed plan. ``expected`` is the preview's rows:amount signature -
    if the data moved since the preview the change is refused, never silently altered."""
    _require_open()
    if plan.action == "assign":
        fresh = plan_assign(plan.names, plan.target.id)
    else:
        fresh = plan_change(plan.action, plan.names[0], plan.source.id, plan.target.id if plan.target else None)
    if expected is not None and fresh.signature() != expected:
        raise MigrationError("The book data changed since the preview. Review the new summary and confirm again.")
    ids = set(fresh.entry_ids)
    entries = HistoricalBookEntry.query.filter(HistoricalBookEntry.id.in_(ids)).all()
    event = {"assign": "MIGRATION_ASSIGN", "unassign": "MIGRATION_UNASSIGN", "reassign": "MIGRATION_REASSIGN"}[fresh.action]
    new = fresh.target if fresh.action in ("assign", "reassign") else None
    for e in entries:
        _attribute(e, new, user, event)
    for item in fresh.items:
        log_audit(ENTITY, new.id if new else fresh.source.id,
                  AuditAction.EDIT,
                  before={"contributor_id": fresh.source.id, "contributor": fresh.source.name} if fresh.source else None,
                  after={"event": event.replace("MIGRATION_", ""), "book_name": item["name"], "rows": item["rows"],
                         "amount": item["amount"],
                         "contributor_id": new.id if new else None, "contributor": new.name if new else None},
                  user=user)
    db.session.flush()
    return fresh


def history(limit=200):
    """Spelling-level decisions, newest first."""
    return (AuditLog.query.filter(AuditLog.entity_type.in_([ENTITY, ENTITY_STAGING])).order_by(AuditLog.timestamp.desc(), AuditLog.id.desc())
            .limit(limit).all())
