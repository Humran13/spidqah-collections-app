"""Historical Records -> Book Import (non-posting attribution detail).

Nothing here creates or changes a ContributionTransaction or any accounting
figure. See app/services/historical_book.py for the guarantees.

Permissions (enforced here, not just hidden in templates):
  * Admin       - everything, including identity matching, aliases,
                  duplicate decisions, exclusion, finalize and reopen.
  * Data Entry  - create batches, import/transcribe, edit entries of draft
                  batches. Cannot match identities or finalize.
  * Viewer      - read-only Reconciliation screen only.
  * Collector   - no access.
"""
import json
from datetime import date

from flask import (Blueprint, Response, abort, flash, jsonify, redirect, render_template, request,
                   url_for)
from flask_login import current_user, login_required

from app.extensions import db
from app.models import (
    AuditLog,
    BookBatchStatus,
    CollectionType,
    Contributor,
    HistoricalBookAlias,
    HistoricalBookBatch,
    HistoricalBookEntry,
    UserRole,
)
from app.services import historical_book as hb
from app.services.settings import get_go_live_date
from app.utils import roles_required

historical_bp = Blueprint("historical", __name__, url_prefix="/historical")

ADMIN = (UserRole.ADMIN,)
WORKERS = (UserRole.ADMIN, UserRole.DATA_ENTRY)
READERS = (UserRole.ADMIN, UserRole.DATA_ENTRY, UserRole.VIEWER)
PAGE_SIZE = 50

TEMPLATE_CSV = (
    "source_page,source_row,collection_date,collection_type,book_name,amount,reported_date,note\n"
    "SAMPLE-1,1,2025-01-05,MUKULULO,EXAMPLE NAME A,10000,,synthetic example only\n"
    "SAMPLE-1,2,2025-01-05,FRIDAY,EXAMPLE NAME B,5000,2025-01-10,\n"
)


def _get_batch(batch_id):
    batch = db.session.get(HistoricalBookBatch, batch_id)
    if batch is None:
        abort(404)
    return batch


def _get_entry(entry_id):
    entry = db.session.get(HistoricalBookEntry, entry_id)
    if entry is None:
        abort(404)
    return entry


def _fail(exc, fallback):
    db.session.rollback()
    flash(str(exc), "danger")
    return redirect(fallback)


# --- Home -------------------------------------------------------------------

@historical_bp.route("/")
@login_required
@roles_required(*WORKERS)
def index():
    batches = HistoricalBookBatch.query.order_by(HistoricalBookBatch.created_at.desc()).all()
    counts = hb.batch_counts([b.id for b in batches])
    alias_count = HistoricalBookAlias.query.count()
    return render_template("historical/index.html", batches=batches, counts=counts, alias_count=alias_count,
                           go_live=get_go_live_date())


@historical_bp.route("/template.csv")
@login_required
@roles_required(*WORKERS)
def template_csv():
    return Response(TEMPLATE_CSV, mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=historical_book_import_template.csv"})


@historical_bp.route("/batches/new", methods=["POST"])
@login_required
@roles_required(*WORKERS)
def new_batch():
    try:
        batch = hb.create_batch(request.form.get("name"), request.form.get("description"), current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.index"))
    flash("Batch created.", "success")
    return redirect(url_for("historical.batch_detail", batch_id=batch.id))


# --- Batch detail -------------------------------------------------------------

@historical_bp.route("/batches/<int:batch_id>")
@login_required
@roles_required(*WORKERS)
def batch_detail(batch_id):
    batch = _get_batch(batch_id)
    flt = request.args.get("f", "all")
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))

    query = HistoricalBookEntry.query.filter_by(batch_id=batch.id)
    if q:
        query = query.filter(HistoricalBookEntry.book_name_normalized.like(f"%{hb.normalize_book_name(q)}%"))
    if flt == "unmatched":
        query = query.filter(HistoricalBookEntry.contributor_id.is_(None), HistoricalBookEntry.excluded.is_(False))
    elif flt == "matched":
        query = query.filter(HistoricalBookEntry.contributor_id.isnot(None), HistoricalBookEntry.excluded.is_(False))
    elif flt == "excluded":
        query = query.filter(HistoricalBookEntry.excluded.is_(True))
    query = query.order_by(HistoricalBookEntry.source_page, HistoricalBookEntry.source_row,
                           HistoricalBookEntry.id)

    all_flags = None
    if flt == "flagged":
        everything = query.all()
        all_flags = hb.entry_flags(everything)
        flagged = [e for e in everything if all_flags[e.id]]
        total = len(flagged)
        entries = flagged[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    else:
        total = query.count()
        entries = query.limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE).all()

    flags = hb.entry_flags(entries) if all_flags is None else all_flags
    suggestions = hb.alias_suggestions(entries)
    same_name = {}
    if entries:
        names = {e.book_name_normalized for e in entries if e.contributor_id is None}
        if names:
            rows = (db.session.query(HistoricalBookEntry.book_name_normalized, db.func.count(HistoricalBookEntry.id))
                    .filter(HistoricalBookEntry.batch_id == batch.id, HistoricalBookEntry.contributor_id.is_(None),
                            HistoricalBookEntry.excluded.is_(False),
                            HistoricalBookEntry.book_name_normalized.in_(list(names)))
                    .group_by(HistoricalBookEntry.book_name_normalized).all())
            same_name = dict(rows)

    counts = hb.batch_counts([batch.id])[batch.id]
    n_suggest_all = 0
    if not batch.is_finalized:
        unmatched_all = HistoricalBookEntry.query.filter_by(batch_id=batch.id, contributor_id=None, excluded=False).all()
        n_suggest_all = len(hb.alias_suggestions(unmatched_all))
    pages = max(1, -(-total // PAGE_SIZE))
    return render_template(
        "historical/batch.html", batch=batch, entries=entries, flags=flags, suggestions=suggestions,
        same_name=same_name, counts=counts, flt=flt, q=q, page=page, pages=pages, total=total,
        n_suggest_all=n_suggest_all, go_live=get_go_live_date(), is_admin=current_user.role == UserRole.ADMIN,
    )


# --- Import -------------------------------------------------------------------

@historical_bp.route("/batches/<int:batch_id>/import", methods=["GET", "POST"])
@login_required
@roles_required(*WORKERS)
def import_rows(batch_id):
    batch = _get_batch(batch_id)
    if batch.is_finalized:
        flash("This batch is finalized. Reopen it first.", "warning")
        return redirect(url_for("historical.batch_detail", batch_id=batch.id))
    if request.method == "GET":
        return render_template("historical/import.html", batch=batch, planned=None)

    upload = request.files.get("file")
    try:
        if upload is None or not upload.filename:
            raise hb.HistoricalBookError("Choose a CSV or JSON file.")
        raw_rows = hb.parse_upload(upload.filename, upload.stream.read(3 * 1024 * 1024 + 1))
    except hb.HistoricalBookError as exc:
        flash(str(exc), "danger")
        return render_template("historical/import.html", batch=batch, planned=None)

    planned = hb.plan_import(raw_rows)
    summary = hb.summarize_plan(planned)
    # Re-submitted verbatim and re-validated server-side on confirm.
    payload = json.dumps([{k: ("" if v is None else str(v)) for k, v in r.items()} for r in raw_rows])
    return render_template("historical/import.html", batch=batch, planned=planned, summary=summary,
                           payload=payload, go_live=get_go_live_date(), filename=upload.filename)


@historical_bp.route("/batches/<int:batch_id>/import/confirm", methods=["POST"])
@login_required
@roles_required(*WORKERS)
def import_confirm(batch_id):
    batch = _get_batch(batch_id)
    try:
        raw_rows = json.loads(request.form.get("payload") or "[]")
        if not isinstance(raw_rows, list) or not all(isinstance(r, dict) for r in raw_rows):
            raise ValueError
        if len(raw_rows) > hb.MAX_IMPORT_ROWS:
            raise hb.HistoricalBookError("Too many rows.")
        summary = hb.commit_import(batch, raw_rows, current_user)
        db.session.commit()
    except (ValueError, hb.HistoricalBookError) as exc:
        return _fail(exc if isinstance(exc, hb.HistoricalBookError) else "The import data was invalid.",
                     url_for("historical.import_rows", batch_id=batch.id))
    flash(f"Imported {summary['added']} entr{'y' if summary['added'] == 1 else 'ies'}; "
          f"{summary['skipped']} already present and skipped"
          f"{'; ' + str(summary['errors']) + ' with errors were not imported' if summary['errors'] else ''}. "
          "No accounting figures were changed.", "success")
    return redirect(url_for("historical.batch_detail", batch_id=batch.id))


def _entry_form_data():
    return {k: request.form.get(k, "") for k in hb.ALL_COLUMNS}


@historical_bp.route("/batches/<int:batch_id>/entries/new", methods=["GET", "POST"])
@login_required
@roles_required(*WORKERS)
def new_entry(batch_id):
    batch = _get_batch(batch_id)
    if request.method == "POST":
        try:
            hb.add_single_entry(batch, _entry_form_data(), current_user)
            db.session.commit()
            flash("Entry added.", "success")
            return redirect(url_for("historical.new_entry", batch_id=batch.id))
        except hb.HistoricalBookError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return render_template("historical/entry_form.html", batch=batch, entry=None, form=_entry_form_data())
    return render_template("historical/entry_form.html", batch=batch, entry=None, form={})


@historical_bp.route("/entries/<int:entry_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required(*WORKERS)
def edit_entry(entry_id):
    entry = _get_entry(entry_id)
    if request.method == "POST":
        try:
            hb.update_entry(entry, _entry_form_data(), current_user)
            db.session.commit()
            flash("Entry updated.", "success")
            return redirect(url_for("historical.batch_detail", batch_id=entry.batch_id))
        except hb.HistoricalBookError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return render_template("historical/entry_form.html", batch=entry.batch, entry=entry,
                                   form=_entry_form_data())
    form = {"source_page": entry.source_page, "source_row": entry.source_row or "",
            "collection_date": entry.collection_date.isoformat(), "collection_type": entry.collection_type.value,
            "book_name": entry.book_name, "amount": entry.amount,
            "reported_date": entry.reported_date.isoformat() if entry.reported_date else "",
            "note": entry.note or ""}
    return render_template("historical/entry_form.html", batch=entry.batch, entry=entry, form=form)


# --- Admin-only entry decisions ----------------------------------------------------

def _back(entry):
    return redirect(request.form.get("next") or url_for("historical.batch_detail", batch_id=entry.batch_id))


@historical_bp.route("/contributor-search")
@login_required
@roles_required(*ADMIN)
def contributor_search():
    """Plain substring search over existing contributors. Presents
    candidates for the Admin to choose from; ranks nothing by similarity."""
    q = (request.args.get("q") or "").strip()
    query = Contributor.query.filter(Contributor.merged_into_id.is_(None), Contributor.active.is_(True))
    if q:
        query = query.filter(Contributor.name_normalized.like(f"%{Contributor.normalize(q)}%"))
    rows = query.order_by(Contributor.name.asc()).limit(15).all()
    return jsonify([{"id": c.id, "name": c.name} for c in rows])


@historical_bp.route("/entries/<int:entry_id>/match", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def match(entry_id):
    entry = _get_entry(entry_id)
    contributor = db.session.get(Contributor, request.form.get("contributor_id", type=int) or 0)
    try:
        n = hb.match_entry(entry, contributor, current_user,
                           remember=request.form.get("remember") == "1",
                           apply_same=request.form.get("apply_same") == "1")
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash(f"Matched {n} entr{'y' if n == 1 else 'ies'} to {contributor.name}. Accounting totals are unchanged.", "success")
    return _back(entry)


@historical_bp.route("/entries/<int:entry_id>/confirm-alias", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def confirm_alias(entry_id):
    entry = _get_entry(entry_id)
    try:
        hb.confirm_alias_suggestion(entry, current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash("Remembered match confirmed.", "success")
    return _back(entry)


@historical_bp.route("/batches/<int:batch_id>/confirm-all-aliases", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def confirm_all_aliases(batch_id):
    batch = _get_batch(batch_id)
    try:
        n = hb.confirm_all_alias_suggestions(batch, current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=batch.id))
    flash(f"Confirmed {n} remembered match{'es' if n != 1 else ''}.", "success")
    return redirect(url_for("historical.batch_detail", batch_id=batch.id, f="unmatched"))


@historical_bp.route("/entries/<int:entry_id>/unmatch", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def unmatch(entry_id):
    entry = _get_entry(entry_id)
    try:
        hb.unmatch_entry(entry, current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash("Match removed.", "success")
    return _back(entry)


@historical_bp.route("/entries/<int:entry_id>/exclude", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def exclude(entry_id):
    entry = _get_entry(entry_id)
    try:
        hb.set_excluded(entry, True, request.form.get("reason"), current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash("Entry excluded. It will not appear in any statement.", "success")
    return _back(entry)


@historical_bp.route("/entries/<int:entry_id>/include", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def include(entry_id):
    entry = _get_entry(entry_id)
    try:
        hb.set_excluded(entry, False, None, current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash("Entry restored.", "success")
    return _back(entry)


@historical_bp.route("/entries/<int:entry_id>/keep-duplicate", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def keep_duplicate(entry_id):
    entry = _get_entry(entry_id)
    try:
        hb.mark_duplicate_reviewed(entry, current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=entry.batch_id))
    flash("Marked as a separate contribution.", "success")
    return _back(entry)


# --- Finalize / reopen -----------------------------------------------------------------

@historical_bp.route("/batches/<int:batch_id>/finalize", methods=["GET", "POST"])
@login_required
@roles_required(*ADMIN)
def finalize(batch_id):
    batch = _get_batch(batch_id)
    if batch.is_finalized:
        return redirect(url_for("historical.batch_detail", batch_id=batch.id))
    if request.method == "POST":
        try:
            hb.finalize_batch(batch, current_user, acknowledged=request.form.get("ack") == "1",
                              note=request.form.get("note"))
            db.session.commit()
            flash("Batch finalized. Official historical totals were not changed.", "success")
            return redirect(url_for("historical.batch_detail", batch_id=batch.id))
        except hb.HistoricalBookError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
    check = hb.finalize_check(batch)
    return render_template("historical/finalize.html", batch=batch, check=check)


@historical_bp.route("/batches/<int:batch_id>/reopen", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def reopen(batch_id):
    batch = _get_batch(batch_id)
    try:
        hb.reopen_batch(batch, request.form.get("reason"), current_user)
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.batch_detail", batch_id=batch.id))
    flash("Batch reopened for changes.", "success")
    return redirect(url_for("historical.batch_detail", batch_id=batch.id))


# --- Aliases ------------------------------------------------------------------------------

@historical_bp.route("/aliases")
@login_required
@roles_required(*ADMIN)
def aliases():
    rows = (HistoricalBookAlias.query.order_by(HistoricalBookAlias.display_name.asc()).all())
    usage = dict(db.session.query(HistoricalBookEntry.book_name_normalized, db.func.count(HistoricalBookEntry.id))
                 .group_by(HistoricalBookEntry.book_name_normalized).all())
    return render_template("historical/aliases.html", aliases=rows, usage=usage)


@historical_bp.route("/aliases/<int:alias_id>/edit", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def alias_edit(alias_id):
    alias = db.session.get(HistoricalBookAlias, alias_id) or abort(404)
    contributor = db.session.get(Contributor, request.form.get("contributor_id", type=int) or 0)
    try:
        moved = hb.update_alias(alias, contributor, current_user, repoint=request.form.get("repoint") == "1")
        db.session.commit()
    except hb.HistoricalBookError as exc:
        return _fail(exc, url_for("historical.aliases"))
    flash(f"Remembered match updated ({moved} draft entr{'y' if moved == 1 else 'ies'} followed).", "success")
    return redirect(url_for("historical.aliases"))


@historical_bp.route("/aliases/<int:alias_id>/delete", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def alias_delete(alias_id):
    alias = db.session.get(HistoricalBookAlias, alias_id) or abort(404)
    hb.delete_alias(alias, current_user)
    db.session.commit()
    flash("Remembered match removed. Existing attributions are unchanged.", "success")
    return redirect(url_for("historical.aliases"))


# --- Reconciliation -------------------------------------------------------------------------

@historical_bp.route("/reconciliation")
@login_required
@roles_required(*READERS)
def reconciliation():
    year = request.args.get("year", type=int)
    rows = hb.reconcile(year=year)
    years = sorted({r["year"] for r in hb.reconcile()}) if year else sorted({r["year"] for r in rows})
    return render_template("historical/reconciliation.html", rows=rows, year=year, years=years,
                           go_live=get_go_live_date())
