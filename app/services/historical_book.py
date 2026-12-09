"""Historical book detail - NON-POSTING attribution layer.

The old handwritten collection book is already represented, month by month,
in ``HistoricalOfficialMonthlyTotal`` (the locked official totals). The rows
handled here only explain WHO contributed portions of that money.

Safety design - read before changing anything:

  * Nothing in this module (or any model it uses) writes to, or is read by,
    ContributionTransaction, HistoricalOfficialMonthlyTotal, deposits, bank
    figures, Daily Close or either reconciliation. ``app.services.totals``
    and friends never import this module. The reconciliation here only
    READS official totals.
  * Identity is NEVER inferred. ``contributor_id`` is set only by an
    explicit Admin action (``match_entry`` / ``confirm_alias_suggestion``).
    Name comparison is exact on whitespace/case-normalised text - there is
    no fuzzy matching, no similarity scoring and no auto-created
    contributors anywhere in this file.
  * An Admin-confirmed alias is only ever offered as a *suggestion*; it
    attributes nothing until an Admin confirms it.
  * Money is integer UGX.
"""
import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import case, func

from app.extensions import db
from app.models import (
    AuditAction,
    BookBatchStatus,
    CollectionType,
    ContributionTransaction,
    Contributor,
    HistoricalBookAlias,
    HistoricalBookBatch,
    HistoricalBookEntry,
    HistoricalOfficialMonthlyTotal,
    TransactionStatus,
    utcnow,
)
from app.services.audit import log_audit
from app.services.settings import get_go_live_date
from app.utils import parse_amount_ugx

ENTITY_BATCH = "HistoricalBookBatch"
ENTITY_ENTRY = "HistoricalBookEntry"
ENTITY_ALIAS = "HistoricalBookAlias"

REQUIRED_COLUMNS = ("source_page", "collection_date", "collection_type", "book_name", "amount")
OPTIONAL_COLUMNS = ("source_row", "reported_date", "note", "raw_line", "raw_date", "review_note")
ALL_COLUMNS = REQUIRED_COLUMNS + OPTIONAL_COLUMNS
MAX_IMPORT_ROWS = 5000
MIN_DATE = date(2000, 1, 1)

TYPE_ORDER = (CollectionType.MUKULULO, CollectionType.FRIDAY, CollectionType.SUNDAY)


class HistoricalBookError(ValueError):
    """A business-rule refusal. The message is safe to show to the user."""


# ---------------------------------------------------------------------------
# Normalisation & fingerprints
# ---------------------------------------------------------------------------

def normalize_book_name(raw: str) -> str:
    """Whitespace-collapsed, upper-cased text. This is an EXACT lookup key,
    not a similarity measure: 'ABBAS K' and 'ABBAS KATO' stay different."""
    return " ".join((raw or "").split()).upper()


def _digest(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def row_fingerprint(collection_date, collection_type, normalized_name, amount) -> str:
    """Source-independent fingerprint: same date/type/name/amount."""
    ctype = collection_type.value if hasattr(collection_type, "value") else collection_type
    return _digest("row", collection_date.isoformat(), ctype, normalized_name, int(amount))


def source_fingerprint(source_page, source_row, collection_date, collection_type,
                       normalized_name, amount, occurrence=0) -> str:
    """Source-aware fingerprint. The same page/row/content imported twice
    produces the same value, so re-importing is idempotent."""
    ctype = collection_type.value if hasattr(collection_type, "value") else collection_type
    return _digest("src", (source_page or "").strip().upper(), (source_row or "").strip().upper(),
                   collection_date.isoformat(), ctype, normalized_name, int(amount), int(occurrence))


# ---------------------------------------------------------------------------
# Parsing / validating a structured transcription file
# ---------------------------------------------------------------------------

def parse_upload(filename: str, data: bytes):
    """Return a list of raw dict rows from a CSV or JSON upload."""
    name = (filename or "").lower()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HistoricalBookError("The file must be UTF-8 text (CSV or JSON).")
    if not text.strip():
        raise HistoricalBookError("The file is empty.")

    if name.endswith(".json") or text.lstrip().startswith(("[", "{")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HistoricalBookError(f"Invalid JSON: {exc.msg} (line {exc.lineno}).")
        if isinstance(payload, dict):
            payload = payload.get("rows")
        if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
            raise HistoricalBookError('JSON must be a list of row objects, or {"rows": [...]}.')
        rows = [{str(k).strip().lower(): v for k, v in r.items()} for r in payload]
    else:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise HistoricalBookError("The CSV has no header row.")
        header = [(h or "").strip().lower() for h in reader.fieldnames]
        reader.fieldnames = header
        missing = [c for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise HistoricalBookError("Missing required column(s): " + ", ".join(missing) + ".")
        rows = []
        for r in reader:
            if r is None or all((v or "").strip() == "" for v in r.values() if not isinstance(v, list)):
                continue  # blank line
            rows.append({k: v for k, v in r.items() if k})
    if len(rows) > MAX_IMPORT_ROWS:
        raise HistoricalBookError(f"At most {MAX_IMPORT_ROWS} rows can be imported at a time.")
    if not rows:
        raise HistoricalBookError("The file has no data rows.")
    return rows


def _s(value):
    return "" if value is None else str(value).strip()


def _parse_iso(value, label):
    text = _s(value)
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{label} must be a real date written YYYY-MM-DD")


def validate_row(raw: dict, today: date = None):
    """Validate one raw row. Returns (clean_dict, None) or (None, [errors])."""
    today = today or date.today()
    errors = []
    clean = {}

    page = _s(raw.get("source_page"))
    if not page:
        errors.append("source_page is required")
    elif len(page) > 50:
        errors.append("source_page is too long (max 50)")
    clean["source_page"] = page

    row_ref = _s(raw.get("source_row"))
    if len(row_ref) > 50:
        errors.append("source_row is too long (max 50)")
    clean["source_row"] = row_ref or None

    try:
        cdate = _parse_iso(raw.get("collection_date"), "collection_date")
        if cdate < MIN_DATE:
            errors.append("collection_date is implausibly old")
        elif cdate > today:
            errors.append("collection_date is in the future")
        clean["collection_date"] = cdate
    except ValueError as exc:
        errors.append(str(exc))

    ctype_raw = _s(raw.get("collection_type")).upper()
    if ctype_raw in CollectionType.__members__:
        clean["collection_type"] = CollectionType[ctype_raw]
    else:
        errors.append("collection_type must be MUKULULO, FRIDAY or SUNDAY")

    book_name = " ".join(_s(raw.get("book_name")).split())
    if not book_name:
        errors.append("book_name is required")
    elif len(book_name) > 200:
        errors.append("book_name is too long (max 200)")
    clean["book_name"] = book_name

    amount_raw = raw.get("amount")
    try:
        if isinstance(amount_raw, float):
            if amount_raw != int(amount_raw):
                raise ValueError("Amounts must be whole UGX shillings, no cents")
            amount_raw = int(amount_raw)
        clean["amount"] = parse_amount_ugx(str(amount_raw) if amount_raw is not None else None)
    except ValueError as exc:
        errors.append(f"amount: {exc}")

    reported_raw = _s(raw.get("reported_date"))
    if reported_raw:
        try:
            rdate = _parse_iso(reported_raw, "reported_date")
            if rdate > today:
                errors.append("reported_date is in the future")
            clean["reported_date"] = rdate
        except ValueError as exc:
            errors.append(str(exc))
    else:
        clean["reported_date"] = None

    note = _s(raw.get("note"))
    if len(note) > 500:
        errors.append("note is too long (max 500)")
    clean["note"] = note or None

    for key, limit in (("raw_line", 500), ("raw_date", 60), ("review_note", 500)):
        text = _s(raw.get(key))
        if len(text) > limit:
            errors.append(f"{key} is too long (max {limit})")
        clean[key] = text or None

    if errors:
        return None, errors
    return clean, None


# ---------------------------------------------------------------------------
# Import planning (pure read - nothing is written until commit_import)
# ---------------------------------------------------------------------------

@dataclass
class PlannedRow:
    line: int
    clean: dict = None
    errors: list = field(default_factory=list)
    status: str = "NEW"          # NEW | SKIP_EXACT | ERROR
    source_fp: str = None
    row_fp: str = None
    possible_duplicate: bool = False
    cutover: bool = False
    note: str = ""


def plan_import(raw_rows, today: date = None):
    """Classify every row: NEW, SKIP_EXACT (same source record already
    present / repeated in the file) or ERROR. Possible duplicates (same
    content, different source) are flagged, never dropped."""
    go_live = get_go_live_date()
    planned = []
    occurrence = Counter()
    seen_source = set()
    seen_row_fp = Counter()

    for idx, raw in enumerate(raw_rows, start=1):
        clean, errors = validate_row(raw, today)
        if errors:
            planned.append(PlannedRow(line=idx, errors=errors, status="ERROR"))
            continue
        norm = normalize_book_name(clean["book_name"])
        base_key = (clean["source_page"].upper(), (clean["source_row"] or "").upper(),
                    clean["collection_date"], clean["collection_type"], norm, clean["amount"])
        if clean["source_row"]:
            occ = 0  # page + row identifies the record; a repeat IS the same record
        else:
            occ = occurrence[base_key]
            occurrence[base_key] += 1
        sfp = source_fingerprint(clean["source_page"], clean["source_row"], clean["collection_date"],
                                 clean["collection_type"], norm, clean["amount"], occ)
        rfp = row_fingerprint(clean["collection_date"], clean["collection_type"], norm, clean["amount"])
        pr = PlannedRow(line=idx, clean=clean, source_fp=sfp, row_fp=rfp,
                        cutover=clean["collection_date"] >= go_live)
        if sfp in seen_source:
            pr.status = "SKIP_EXACT"
            pr.note = "Same page/row repeated in this file"
        else:
            seen_source.add(sfp)
        planned.append(pr)

    # One query for existing source fingerprints, one for existing row fingerprints.
    new_rows = [p for p in planned if p.status == "NEW"]
    existing_sources = _existing(HistoricalBookEntry.source_fingerprint, [p.source_fp for p in new_rows])
    for p in new_rows:
        if p.source_fp in existing_sources:
            p.status = "SKIP_EXACT"
            p.note = "Already imported (same page/row)"
    still_new = [p for p in planned if p.status == "NEW"]
    existing_rows = _active_row_fp_counts([p.row_fp for p in still_new])
    for p in still_new:
        seen_row_fp[p.row_fp] += 1
    for p in still_new:
        if existing_rows.get(p.row_fp, 0) > 0 or seen_row_fp[p.row_fp] > 1:
            p.possible_duplicate = True
    return planned


def _existing(column, values):
    values = list(set(values))
    found = set()
    for i in range(0, len(values), 500):
        chunk = values[i:i + 500]
        found.update(v for (v,) in db.session.query(column).filter(column.in_(chunk)).all())
    return found


def _active_row_fp_counts(fingerprints):
    fingerprints = list(set(fingerprints))
    counts = {}
    for i in range(0, len(fingerprints), 500):
        chunk = fingerprints[i:i + 500]
        q = (db.session.query(HistoricalBookEntry.row_fingerprint, func.count(HistoricalBookEntry.id))
             .filter(HistoricalBookEntry.row_fingerprint.in_(chunk), HistoricalBookEntry.excluded.is_(False))
             .group_by(HistoricalBookEntry.row_fingerprint))
        counts.update(dict(q.all()))
    return counts


def summarize_plan(planned):
    return {
        "total": len(planned),
        "new": sum(1 for p in planned if p.status == "NEW"),
        "skipped": sum(1 for p in planned if p.status == "SKIP_EXACT"),
        "errors": sum(1 for p in planned if p.status == "ERROR"),
        "possible_duplicates": sum(1 for p in planned if p.status == "NEW" and p.possible_duplicate),
        "cutover": sum(1 for p in planned if p.status == "NEW" and p.cutover),
    }


# ---------------------------------------------------------------------------
# Batches & entries
# ---------------------------------------------------------------------------

def _require_draft(batch):
    if batch.status == BookBatchStatus.FINALIZED:
        raise HistoricalBookError("This batch is finalized. Reopen it (Admin) before changing it.")


def create_batch(name, description, user):
    name = (name or "").strip()
    if not name:
        raise HistoricalBookError("A batch name is required.")
    batch = HistoricalBookBatch(name=name[:150], description=(description or "").strip()[:500] or None,
                                status=BookBatchStatus.DRAFT, created_by_id=user.id)
    db.session.add(batch)
    db.session.flush()
    log_audit(ENTITY_BATCH, batch.id, AuditAction.CREATE, after={"name": batch.name}, user=user)
    return batch


def _new_entry(batch, clean, sfp, rfp, user):
    entry = HistoricalBookEntry(
        batch_id=batch.id,
        source_page=clean["source_page"], source_row=clean["source_row"],
        collection_date=clean["collection_date"], collection_type=clean["collection_type"],
        book_name=clean["book_name"], book_name_normalized=normalize_book_name(clean["book_name"]),
        amount=clean["amount"], reported_date=clean["reported_date"], note=clean["note"],
        raw_line=clean.get("raw_line"), raw_date=clean.get("raw_date"), review_note=clean.get("review_note"),
        source_fingerprint=sfp, row_fingerprint=rfp, created_by_id=user.id,
    )
    db.session.add(entry)
    return entry


def commit_import(batch, raw_rows, user, today: date = None):
    """Re-validate and insert NEW rows. Idempotent: rows already present are
    skipped. Creates ONLY HistoricalBookEntry rows - never a transaction."""
    _require_draft(batch)
    planned = plan_import(raw_rows, today)
    added = 0
    for p in planned:
        if p.status != "NEW":
            continue
        _new_entry(batch, p.clean, p.source_fp, p.row_fp, user)
        added += 1
    summary = summarize_plan(planned)
    summary["added"] = added
    log_audit(ENTITY_BATCH, batch.id, AuditAction.CREATE,
              after={"event": "IMPORT", "rows_added": added, "rows_skipped": summary["skipped"],
                     "rows_with_errors": summary["errors"]}, user=user)
    db.session.flush()
    return summary


def add_single_entry(batch, raw: dict, user, today: date = None):
    _require_draft(batch)
    clean, errors = validate_row(raw, today)
    if errors:
        raise HistoricalBookError("; ".join(errors))
    norm = normalize_book_name(clean["book_name"])
    sfp = source_fingerprint(clean["source_page"], clean["source_row"], clean["collection_date"],
                             clean["collection_type"], norm, clean["amount"], 0)
    if db.session.query(HistoricalBookEntry.id).filter_by(source_fingerprint=sfp).first():
        raise HistoricalBookError("That exact page/row record already exists - not added twice.")
    rfp = row_fingerprint(clean["collection_date"], clean["collection_type"], norm, clean["amount"])
    entry = _new_entry(batch, clean, sfp, rfp, user)
    db.session.flush()
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.CREATE, after=_snapshot(entry), user=user)
    return entry


def _snapshot(entry):
    return {
        "batch_id": entry.batch_id, "page": entry.source_page, "row": entry.source_row,
        "date": entry.collection_date, "type": entry.collection_type.value,
        "book_name": entry.book_name, "amount": entry.amount, "reported_date": entry.reported_date,
        "contributor_id": entry.contributor_id, "excluded": entry.excluded,
    }


def update_entry(entry, raw: dict, user, today: date = None):
    """Edit transcription fields (draft batches only). Changing the book
    name clears any identity match, since the match belonged to the old text."""
    _require_draft(entry.batch)
    clean, errors = validate_row(raw, today)
    if errors:
        raise HistoricalBookError("; ".join(errors))
    before = _snapshot(entry)
    norm = normalize_book_name(clean["book_name"])
    sfp = source_fingerprint(clean["source_page"], clean["source_row"], clean["collection_date"],
                             clean["collection_type"], norm, clean["amount"], 0)
    clash = db.session.query(HistoricalBookEntry.id).filter(
        HistoricalBookEntry.source_fingerprint == sfp, HistoricalBookEntry.id != entry.id).first()
    if clash:
        raise HistoricalBookError("Another entry already has exactly this page/row record.")
    name_changed = norm != entry.book_name_normalized
    entry.source_page, entry.source_row = clean["source_page"], clean["source_row"]
    entry.collection_date, entry.collection_type = clean["collection_date"], clean["collection_type"]
    entry.book_name, entry.book_name_normalized = clean["book_name"], norm
    entry.amount, entry.reported_date, entry.note = clean["amount"], clean["reported_date"], clean["note"]
    if "raw_line" in raw:
        entry.raw_line, entry.raw_date, entry.review_note = (clean.get("raw_line"), clean.get("raw_date"),
                                                              clean.get("review_note"))
    entry.source_fingerprint = sfp
    entry.row_fingerprint = row_fingerprint(clean["collection_date"], clean["collection_type"], norm, clean["amount"])
    entry.duplicate_reviewed = False
    if name_changed and entry.contributor_id is not None:
        _clear_match(entry)
    entry.updated_by_id, entry.updated_at = user.id, utcnow()
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.EDIT, before=before, after=_snapshot(entry), user=user)
    db.session.flush()
    return entry


def _clear_match(entry):
    entry.contributor_id = None
    entry.match_source = None
    entry.matched_by_id = None
    entry.matched_at = None


def set_excluded(entry, excluded: bool, reason, user):
    _require_draft(entry.batch)
    reason = (reason or "").strip()
    if excluded and len(reason) < 3:
        raise HistoricalBookError("Give a short reason for excluding this entry.")
    before = _snapshot(entry)
    entry.excluded = excluded
    entry.excluded_reason = reason[:500] if excluded else None
    entry.updated_by_id, entry.updated_at = user.id, utcnow()
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.VOID if excluded else AuditAction.EDIT,
              before=before, after=_snapshot(entry), reason=reason or None, user=user)


def mark_duplicate_reviewed(entry, user):
    """Admin decision: 'this is a genuinely separate contribution - keep it'."""
    _require_draft(entry.batch)
    before = _snapshot(entry)
    entry.duplicate_reviewed = True
    entry.updated_by_id, entry.updated_at = user.id, utcnow()
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.EDIT, before=before,
              after={**_snapshot(entry), "event": "DUPLICATE_REVIEWED_KEEP"}, user=user)


# ---------------------------------------------------------------------------
# Manual matching (Admin only - enforced in the route layer too)
# ---------------------------------------------------------------------------

def _check_matchable(entry, contributor):
    _require_draft(entry.batch)
    if entry.excluded:
        raise HistoricalBookError("Excluded entries cannot be matched. Include the entry first.")
    if contributor is None:
        raise HistoricalBookError("Choose an existing contributor.")
    if contributor.merged_into_id is not None or not contributor.active:
        raise HistoricalBookError("That contributor is inactive or merged. Choose the current record.")


def _apply_match(entry, contributor, user, source):
    before = {"contributor_id": entry.contributor_id, "match_source": entry.match_source}
    entry.contributor_id = contributor.id
    entry.match_source = source
    entry.matched_by_id = user.id
    entry.matched_at = utcnow()
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.EDIT, before=before,
              after={"event": "MATCH", "book_name": entry.book_name, "contributor_id": contributor.id,
                     "contributor": contributor.name, "match_source": source},
              user=user)


def match_entry(entry, contributor, user, remember=True, apply_same=False):
    """Admin explicitly attributes this book line to an existing contributor.

    ``remember`` stores/updates the exact-name alias (an Admin-confirmed
    suggestion for future identical labels). ``apply_same`` also matches the
    other still-unmatched entries in this batch carrying exactly the same
    normalised book name - again only because the Admin asked for it.
    Returns the number of entries matched.
    """
    _check_matchable(entry, contributor)
    _apply_match(entry, contributor, user, "MANUAL")
    count = 1
    if apply_same:
        others = HistoricalBookEntry.query.filter(
            HistoricalBookEntry.batch_id == entry.batch_id,
            HistoricalBookEntry.book_name_normalized == entry.book_name_normalized,
            HistoricalBookEntry.id != entry.id,
            HistoricalBookEntry.contributor_id.is_(None),
            HistoricalBookEntry.excluded.is_(False),
        ).all()
        for other in others:
            _apply_match(other, contributor, user, "MANUAL")
            count += 1
    if remember:
        remember_alias(entry.book_name, contributor, user)
    db.session.flush()
    return count


def unmatch_entry(entry, user):
    _require_draft(entry.batch)
    before = {"contributor_id": entry.contributor_id, "match_source": entry.match_source}
    if entry.contributor_id is None:
        return
    _clear_match(entry)
    log_audit(ENTITY_ENTRY, entry.id, AuditAction.EDIT, before=before,
              after={"event": "UNMATCH", "book_name": entry.book_name, "contributor_id": None}, user=user)


def remember_alias(book_name, contributor, user):
    norm = normalize_book_name(book_name)
    alias = HistoricalBookAlias.query.filter_by(book_name_normalized=norm).first()
    if alias is None:
        alias = HistoricalBookAlias(book_name_normalized=norm, display_name=" ".join(book_name.split()),
                                    contributor_id=contributor.id, created_by_id=user.id)
        db.session.add(alias)
        db.session.flush()
        log_audit(ENTITY_ALIAS, alias.id, AuditAction.CREATE,
                  after={"book_name": alias.display_name, "contributor_id": contributor.id,
                         "contributor": contributor.name}, user=user)
    elif alias.contributor_id != contributor.id:
        before = {"contributor_id": alias.contributor_id}
        alias.contributor_id = contributor.id
        alias.updated_by_id, alias.updated_at = user.id, utcnow()
        log_audit(ENTITY_ALIAS, alias.id, AuditAction.EDIT, before=before,
                  after={"book_name": alias.display_name, "contributor_id": contributor.id,
                         "contributor": contributor.name}, user=user)
    return alias


def alias_suggestions(entries):
    """{entry_id: HistoricalBookAlias} for unmatched entries whose EXACT
    normalised name has an Admin-confirmed alias. Suggestion only."""
    names = {e.book_name_normalized for e in entries if e.contributor_id is None and not e.excluded}
    if not names:
        return {}
    aliases = {a.book_name_normalized: a for a in HistoricalBookAlias.query.filter(
        HistoricalBookAlias.book_name_normalized.in_(list(names))).all()}
    return {e.id: aliases[e.book_name_normalized] for e in entries
            if e.contributor_id is None and not e.excluded and e.book_name_normalized in aliases}


def confirm_alias_suggestion(entry, user):
    alias = HistoricalBookAlias.query.filter_by(book_name_normalized=entry.book_name_normalized).first()
    if alias is None:
        raise HistoricalBookError("There is no remembered match for this exact name.")
    _check_matchable(entry, alias.contributor)
    _apply_match(entry, alias.contributor, user, "ALIAS")
    db.session.flush()


def confirm_all_alias_suggestions(batch, user):
    """Admin confirms every remembered exact-name suggestion in the batch.
    Skips entries whose remembered contributor is no longer usable."""
    _require_draft(batch)
    entries = HistoricalBookEntry.query.filter_by(batch_id=batch.id, contributor_id=None, excluded=False).all()
    done = 0
    for entry in entries:
        sug = alias_suggestions([entry]).get(entry.id)
        if sug is None:
            continue
        c = sug.contributor
        if c is None or c.merged_into_id is not None or not c.active:
            continue
        _apply_match(entry, c, user, "ALIAS")
        done += 1
    db.session.flush()
    return done


def update_alias(alias, new_contributor, user, repoint=True):
    """Admin re-points an alias. With ``repoint`` the not-yet-finalized
    entries that were attributed through this alias follow it; finalized
    batches and individually hand-matched rows are never touched."""
    if new_contributor is None or new_contributor.merged_into_id is not None or not new_contributor.active:
        raise HistoricalBookError("Choose an active, current contributor.")
    old_id = alias.contributor_id
    before = {"contributor_id": old_id}
    alias.contributor_id = new_contributor.id
    alias.updated_by_id, alias.updated_at = user.id, utcnow()
    moved = 0
    if repoint and old_id != new_contributor.id:
        entries = (HistoricalBookEntry.query.join(HistoricalBookBatch)
                   .filter(HistoricalBookEntry.book_name_normalized == alias.book_name_normalized,
                           HistoricalBookEntry.contributor_id == old_id,
                           HistoricalBookEntry.match_source == "ALIAS",
                           HistoricalBookBatch.status == BookBatchStatus.DRAFT).all())
        for entry in entries:
            _apply_match(entry, new_contributor, user, "ALIAS")
            moved += 1
    log_audit(ENTITY_ALIAS, alias.id, AuditAction.EDIT, before=before,
              after={"book_name": alias.display_name, "contributor_id": new_contributor.id,
                     "contributor": new_contributor.name, "draft_entries_repointed": moved}, user=user)
    return moved


def delete_alias(alias, user):
    """Forget a remembered name. Existing attributions on entries are kept
    (they are separate, audited decisions) - this only stops future suggestions."""
    log_audit(ENTITY_ALIAS, alias.id, AuditAction.VOID,
              before={"book_name": alias.display_name, "contributor_id": alias.contributor_id}, user=user)
    db.session.delete(alias)


# ---------------------------------------------------------------------------
# Per-entry review flags
# ---------------------------------------------------------------------------

def entry_flags(entries):
    """{entry_id: set(flags)} - flags: CUTOVER, POSSIBLE_DUPLICATE, OVERLAPS_BACKENTRY.
    OVERLAPS_BACKENTRY is informational only: statements never read pre-go-live
    transactions, so it cannot double-count and does not block finalizing.
    Computed from a constant number of queries."""
    entries = list(entries)
    flags = {e.id: set() for e in entries}
    if not entries:
        return flags
    go_live = get_go_live_date()

    for e in entries:
        if e.collection_date >= go_live and not e.excluded:
            flags[e.id].add("CUTOVER")

    fps = {e.row_fingerprint for e in entries if not e.excluded and not e.duplicate_reviewed}
    counts = _active_row_fp_counts(fps) if fps else {}
    for e in entries:
        if not e.excluded and not e.duplicate_reviewed and counts.get(e.row_fingerprint, 0) > 1:
            flags[e.id].add("POSSIBLE_DUPLICATE")

    matched = [e for e in entries if e.contributor_id and not e.excluded and e.collection_type == CollectionType.MUKULULO]
    if matched:
        key_set = _backentry_keys({e.contributor_id for e in matched},
                                  min(e.collection_date for e in matched), max(e.collection_date for e in matched))
        for e in matched:
            if key_set.get((e.contributor_id, e.collection_date, e.amount), 0) > 0:
                flags[e.id].add("OVERLAPS_BACKENTRY")
    return flags


def _backentry_keys(contributor_ids, start, end):
    """Counter of (contributor_id, date, amount) for ACTIVE Mukululo
    transactions dated before go-live (i.e. earlier historical back-entry)."""
    go_live = get_go_live_date()
    rows = (db.session.query(ContributionTransaction.contributor_id, ContributionTransaction.date,
                             ContributionTransaction.amount)
            .filter(ContributionTransaction.status == TransactionStatus.ACTIVE,
                    ContributionTransaction.collection_type == CollectionType.MUKULULO,
                    ContributionTransaction.contributor_id.in_(list(contributor_ids)),
                    ContributionTransaction.date >= start, ContributionTransaction.date <= end,
                    ContributionTransaction.date < go_live).all())
    return Counter((cid, d, a) for cid, d, a in rows)


# ---------------------------------------------------------------------------
# Reconciliation (read-only against official totals)
# ---------------------------------------------------------------------------

_OFFICIAL_ATTR = {
    CollectionType.MUKULULO: "mukululo_total",
    CollectionType.FRIDAY: "friday_total",
    CollectionType.SUNDAY: "sunday_total",
}


def reconcile(year=None, batch=None, include_draft=False):
    """Month x collection-type comparison of the OFFICIAL historical total
    with the book detail attributed to named contributors.

    Official totals are only read. ``attributed`` counts matched,
    non-excluded entries of FINALIZED batches (plus, when ``include_draft``
    is set or ``batch`` is given, that batch / all drafts - a preview of what
    finalizing would give). Whatever is not attributed simply stays
    "unattributed"; it is never assigned to anyone.
    """
    go_live = get_go_live_date()
    q = (db.session.query(HistoricalBookEntry.id, HistoricalBookEntry.collection_date,
                          HistoricalBookEntry.collection_type, HistoricalBookEntry.amount,
                          HistoricalBookEntry.contributor_id, HistoricalBookEntry.row_fingerprint,
                          HistoricalBookEntry.duplicate_reviewed, HistoricalBookEntry.batch_id,
                          HistoricalBookBatch.status)
         .join(HistoricalBookBatch, HistoricalBookBatch.id == HistoricalBookEntry.batch_id)
         .filter(HistoricalBookEntry.excluded.is_(False)))
    if year:
        q = q.filter(HistoricalBookEntry.collection_date >= date(year, 1, 1),
                     HistoricalBookEntry.collection_date <= date(year, 12, 31))
    entries = q.all()

    # Duplicates may span years/batches - count against the whole table for the fingerprints in view.
    fp_counts = _active_row_fp_counts({e.row_fingerprint for e in entries}) if entries else {}

    buckets = defaultdict(lambda: {"matched_n": 0, "unmatched_n": 0, "attributed": 0, "pending": 0,
                                   "unmatched_amount": 0, "dups": 0, "cutover": 0, "entries": 0})
    for e in entries:
        key = (e.collection_date.year, e.collection_date.month, e.collection_type)
        b = buckets[key]
        in_scope_batch = batch is not None and e.batch_id == batch.id
        finalized = e.status == BookBatchStatus.FINALIZED
        b["entries"] += 1
        if e.contributor_id is None:
            b["unmatched_n"] += 1
            b["unmatched_amount"] += e.amount
        else:
            b["matched_n"] += 1
            if finalized:
                b["attributed"] += e.amount
            elif in_scope_batch or include_draft:
                b["attributed"] += e.amount
            else:
                b["pending"] += e.amount
        if not e.duplicate_reviewed and fp_counts.get(e.row_fingerprint, 0) > 1:
            b["dups"] += 1
        if e.collection_date >= go_live:
            b["cutover"] += 1

    official_q = HistoricalOfficialMonthlyTotal.query
    if year:
        official_q = official_q.filter_by(year=year)
    official = {(r.year, r.month): r for r in official_q.all()}

    keys = set(buckets)
    for (y, m), row in official.items():
        for ct in TYPE_ORDER:
            if getattr(row, _OFFICIAL_ATTR[ct]) > 0:
                keys.add((y, m, ct))

    rows = []
    for (y, m, ct) in sorted(keys, key=lambda k: (k[0], k[1], TYPE_ORDER.index(k[2]))):
        b = buckets.get((y, m, ct))
        off_row = official.get((y, m))
        official_total = getattr(off_row, _OFFICIAL_ATTR[ct]) if off_row else 0
        if b is None:
            b = {"matched_n": 0, "unmatched_n": 0, "attributed": 0, "pending": 0,
                 "unmatched_amount": 0, "dups": 0, "cutover": 0, "entries": 0}
        difference = official_total - b["attributed"]
        if b["entries"] == 0:
            status = "NO DETAIL"
        elif b["unmatched_n"] or b["dups"] or b["cutover"] or difference < 0:
            status = "REVIEW"
        elif difference == 0:
            status = "RECONCILED"
        else:
            status = "PARTIAL"
        rows.append({
            "year": y, "month": m, "type": ct, "official": official_total,
            "attributed": b["attributed"], "pending": b["pending"], "difference": difference,
            "matched_n": b["matched_n"], "unmatched_n": b["unmatched_n"],
            "unmatched_amount": b["unmatched_amount"], "dups": b["dups"], "cutover": b["cutover"],
            "entries": b["entries"], "status": status, "has_official_row": off_row is not None,
        })
    return rows


# ---------------------------------------------------------------------------
# Finalize / reopen
# ---------------------------------------------------------------------------

def finalize_check(batch):
    """What stands between this batch and finalization.

    ``blockers`` must be resolved. ``needs_ack`` means a non-zero
    unattributed difference (or unmatched lines) remains - the Admin must
    acknowledge it, and it is left untouched either way.
    """
    entries = HistoricalBookEntry.query.filter_by(batch_id=batch.id, excluded=False).all()
    flags = entry_flags(entries)
    blockers = []
    n_cut = sum(1 for e in entries if "CUTOVER" in flags[e.id])
    n_dup = sum(1 for e in entries if "POSSIBLE_DUPLICATE" in flags[e.id])
    if not entries:
        blockers.append("The batch has no active entries.")
    if n_cut:
        blockers.append(f"{n_cut} entr{'y is' if n_cut == 1 else 'ies are'} dated on/after the go-live date - "
                        "correct the date or exclude it.")
    if n_dup:
        blockers.append(f"{n_dup} possible duplicate{'s' if n_dup != 1 else ''} not yet reviewed - "
                        "exclude it or mark it as a separate contribution.")
    unmatched = sum(1 for e in entries if e.contributor_id is None)

    touched = {(e.collection_date.year, e.collection_date.month, e.collection_type) for e in entries}
    recon = [r for r in reconcile(batch=batch) if (r["year"], r["month"], r["type"]) in touched]
    nonzero = [r for r in recon if r["difference"] != 0]
    return {
        "entries": len(entries), "unmatched": unmatched, "blockers": blockers,
        "reconciliation": recon, "nonzero_rows": len(nonzero),
        "needs_ack": bool(unmatched or nonzero),
    }


def finalize_batch(batch, user, acknowledged=False, note=None):
    _require_draft(batch)
    check = finalize_check(batch)
    if check["blockers"]:
        raise HistoricalBookError("Cannot finalize yet: " + " ".join(check["blockers"]))
    if check["needs_ack"] and not acknowledged:
        raise HistoricalBookError("Acknowledge the unattributed difference to finalize. "
                                  "The official totals are not changed.")
    batch.status = BookBatchStatus.FINALIZED
    batch.finalized_by_id = user.id
    batch.finalized_at = utcnow()
    batch.finalize_note = (note or "").strip()[:500] or None
    log_audit(ENTITY_BATCH, batch.id, AuditAction.LOCK,
              after={"entries": check["entries"], "unmatched": check["unmatched"],
                     "acknowledged_difference": bool(check["needs_ack"]), "note": batch.finalize_note},
              user=user)
    return check


def reopen_batch(batch, reason, user):
    reason = (reason or "").strip()
    if batch.status != BookBatchStatus.FINALIZED:
        raise HistoricalBookError("The batch is not finalized.")
    if len(reason) < 5:
        raise HistoricalBookError("Give a reason for reopening this finalized batch.")
    batch.status = BookBatchStatus.DRAFT
    log_audit(ENTITY_BATCH, batch.id, AuditAction.UNLOCK,
              before={"status": "FINALIZED"}, after={"status": "DRAFT"}, reason=reason[:500], user=user)


def batch_counts(batch_ids):
    """{batch_id: {entries, matched, unmatched, amount}} in one query."""
    if not batch_ids:
        return {}
    rows = (db.session.query(HistoricalBookEntry.batch_id, func.count(HistoricalBookEntry.id),
                             func.sum(case((HistoricalBookEntry.contributor_id.isnot(None), 1), else_=0)),
                             func.coalesce(func.sum(HistoricalBookEntry.amount), 0))
            .filter(HistoricalBookEntry.batch_id.in_(list(batch_ids)), HistoricalBookEntry.excluded.is_(False))
            .group_by(HistoricalBookEntry.batch_id).all())
    out = {bid: {"entries": 0, "matched": 0, "unmatched": 0, "amount": 0} for bid in batch_ids}
    for bid, n, matched, amount in rows:
        out[bid] = {"entries": n, "matched": int(matched or 0), "unmatched": n - int(matched or 0),
                    "amount": int(amount or 0)}
    return out
