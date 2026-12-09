"""TEMPORARY Admin screen: one-time Mukululo book-name -> contributor attribution.

Everything for the screen lives in this package, its templates folder
(app/templates/mukululo_migration), app/services/mukululo_migration.py and the
single registration line in app/__init__.py. Switch it off with
MUKULULO_MIGRATION_ENABLED=0, or delete those and the screen is gone - the
attribution already saved, the audit trail and every contributor report keep
working because none of them import this package.

Admin only, enforced here on every route (UI hiding is cosmetic). Mukululo
only: the service pins every query to Mukululo entries. No accounting figure
is read or written.
"""
import json
from datetime import date

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.extensions import db
from app.models import Contributor, UserRole
from app.services import book_workbook as bw
from app.services import mukululo_migration as mm
from app.utils import roles_required

migration_bp = Blueprint("mukululo_migration", __name__, url_prefix="/migration/mukululo")

ADMIN = (UserRole.ADMIN,)
PAGE_SIZE = 100
CONTRIBUTOR_LIMIT = 300


@migration_bp.before_request
def _feature_switch():
    if not current_app.config.get("MUKULULO_MIGRATION_ENABLED", True):
        abort(404)


def _fail(exc, fallback):
    db.session.rollback()
    flash(str(exc), "danger")
    return redirect(fallback)


def _args():
    """The list/filter state carried between requests (selection, filters, sort)."""
    return {
        "c": request.values.get("c", type=int),
        "cq": (request.values.get("cq") or "").strip(),
        "f": request.values.get("f") if request.values.get("f") in ("unmatched", "matched", "all") else "unmatched",
        "q": (request.values.get("q") or "").strip(),
        "sort": request.values.get("sort") if request.values.get("sort") in mm.SORTS else "name",
        "dir": "desc" if request.values.get("dir") == "desc" else "asc",
        "page": max(1, request.values.get("page", 1, type=int) or 1),
    }


_DEFAULTS = {"f": "unmatched", "sort": "name", "dir": "asc", "page": 1}


def _link(a):
    """url_for('index') keeping the current selection/filters, with overrides; defaults are dropped."""
    def link(**override):
        merged = {**a, **override}
        clean = {k: v for k, v in merged.items() if v not in (None, "") and _DEFAULTS.get(k) != v}
        return url_for("mukululo_migration.index", **clean)
    return link


@migration_bp.route("/")
@login_required
@roles_required(*ADMIN)
def index():
    a = _args()
    selected = db.session.get(Contributor, a["c"]) if a["c"] else None
    if selected is not None and (selected.merged_into_id is not None or not selected.active):
        selected = None
    contributors = mm.live_contributors(a["cq"])
    total_contributors = len(contributors)
    shown = contributors[:CONTRIBUTOR_LIMIT]
    ids = [c.id for c in shown] + ([selected.id] if selected else [])
    attributed = mm.attributed_by_contributor(ids)

    groups = mm.name_groups(a["f"], a["q"], a["sort"], a["dir"] == "desc")
    total = len(groups)
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(a["page"], pages)
    page_groups = groups[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    holders = mm.holders_of([g["name"] for g in page_groups if g["matched_rows"]])
    return render_template(
        "mukululo_migration/index.html", a=a, selected=selected, shown=shown, total_contributors=total_contributors,
        contributor_limit=CONTRIBUTOR_LIMIT, attributed=attributed, groups=page_groups, total=total, page=page,
        pages=pages, holders=holders, progress=mm.progress(), finalized=mm.is_finalized(), link=_link(a),
        selected_stats=attributed.get(selected.id) if selected else None)


@migration_bp.route("/names/detail")
@login_required
@roles_required(*ADMIN)
def name_detail():
    name = " ".join((request.args.get("name") or "").split())
    return render_template("mukululo_migration/_lines.html", name=name, entries=mm.name_lines(name))


# --- assign -------------------------------------------------------------------------------

@migration_bp.route("/assign/preview", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def assign_preview():
    a = _args()
    try:
        plan = mm.plan_assign(request.form.getlist("names"), a["c"])
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.index", **{k: v for k, v in a.items() if v not in (None, "")}))
    return render_template("mukululo_migration/confirm.html", plan=plan, a=a, sig=plan.signature())


@migration_bp.route("/assign/confirm", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def assign_confirm():
    a = _args()
    back = url_for("mukululo_migration.index", **{k: v for k, v in a.items() if v not in (None, "", "page")})
    try:
        plan = mm.plan_assign(request.form.getlist("names"), a["c"])
        done = mm.apply(plan, current_user, expected=request.form.get("sig"))
        db.session.commit()
    except mm.MigrationError as exc:
        return _fail(exc, back)
    left = mm.progress()["names_unmatched"]
    flash(f"Assigned {len(done.items)} book name(s) - {done.rows} contribution(s), UGX {done.amount:,} - to "
          f"{done.target.name}. {left} unmatched name{'s' if left != 1 else ''} remaining.", "success")
    return redirect(back)


# --- unassign / reassign -----------------------------------------------------------------------

@migration_bp.route("/assigned")
@login_required
@roles_required(*ADMIN)
def assigned():
    cid = request.args.get("c", type=int)
    q = (request.args.get("q") or "").strip().casefold()
    groups = mm.assigned_groups(cid)
    if q:
        groups = [g for g in groups if q in g["name"].casefold() or q in g["contributor"].casefold()]
    return render_template("mukululo_migration/assigned.html", groups=groups, q=q, cid=cid,
                           finalized=mm.is_finalized(), progress=mm.progress())


@migration_bp.route("/change", methods=["GET"])
@login_required
@roles_required(*ADMIN)
def change_form():
    """Pick the new contributor for a reassignment."""
    name, from_id = request.args.get("name"), request.args.get("from_id", type=int)
    cq = (request.args.get("cq") or "").strip()
    try:
        plan = mm.plan_change("unassign", name, from_id)
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.assigned"))
    contributors = [c for c in mm.live_contributors(cq) if c.id != from_id]
    return render_template("mukululo_migration/change.html", plan=plan, name=plan.names[0], from_id=from_id, cq=cq,
                           contributors=contributors[:CONTRIBUTOR_LIMIT], total_contributors=len(contributors),
                           contributor_limit=CONTRIBUTOR_LIMIT)


@migration_bp.route("/change/preview", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def change_preview():
    action = request.form.get("action")
    name, from_id, to_id = request.form.get("name"), request.form.get("from_id", type=int), request.form.get("to_id", type=int)
    try:
        plan = mm.plan_change(action, name, from_id, to_id)
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.assigned"))
    return render_template("mukululo_migration/confirm.html", plan=plan, a=_args(), sig=plan.signature())


@migration_bp.route("/change/confirm", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def change_confirm():
    action = request.form.get("action")
    name, from_id, to_id = request.form.get("name"), request.form.get("from_id", type=int), request.form.get("to_id", type=int)
    try:
        plan = mm.plan_change(action, name, from_id, to_id)
        done = mm.apply(plan, current_user, expected=request.form.get("sig"))
        db.session.commit()
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.assigned"))
    if done.action == "unassign":
        flash(f'"{done.names[0]}" is unassigned and back in the unmatched list ({done.rows} contribution(s), '
              f"UGX {done.amount:,}).", "success")
    else:
        flash(f'"{done.names[0]}" moved from {done.source.name} to {done.target.name} ({done.rows} contribution(s), '
              f"UGX {done.amount:,}).", "success")
    return redirect(url_for("mukululo_migration.assigned"))


@migration_bp.route("/history")
@login_required
@roles_required(*ADMIN)
def history():
    return render_template("mukululo_migration/history.html", events=_decode(mm.history()))


def _decode(events):
    out = []
    for e in events:
        out.append({"when": e.timestamp, "user": e.user.display_name if e.user else "-", "action": e.action.value,
                    "before": json.loads(e.before_json) if e.before_json else None,
                    "after": json.loads(e.after_json) if e.after_json else {}, "reason": e.reason})
    return out


# --- import the reviewed workbook (idempotent) --------------------------------------------------

@migration_bp.route("/import", methods=["GET", "POST"])
@login_required
@roles_required(*ADMIN)
def import_book():
    if mm.is_finalized():
        flash("The migration is finalized and read-only.", "warning")
        return redirect(url_for("mukululo_migration.index"))
    if request.method == "GET":
        return render_template("mukululo_migration/import.html", data=None)
    upload = request.files.get("file")
    try:
        if upload is None or not upload.filename:
            raise bw.WorkbookError("Choose the reviewed book workbook (.xlsx).")
        data = bw.read_workbook(upload.stream)
        planned, summary = bw.plan(data)
    except bw.WorkbookError as exc:
        flash(str(exc), "danger")
        return render_template("mukululo_migration/import.html", data=None)
    payload = json.dumps({"rows": data.rows, "excluded": data.excluded,
                          "no_amount": [{**r, "collection_date": r["collection_date"].isoformat()} for r in data.no_amount]})
    return render_template("mukululo_migration/import.html", data=data, summary=summary, payload=payload,
                           filename=upload.filename)


@migration_bp.route("/import/confirm", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def import_confirm():
    try:
        raw = json.loads(request.form.get("payload") or "{}")
        waiting = [{**r, "collection_date": date.fromisoformat(r["collection_date"])} for r in raw.get("no_amount") or []]
        data = bw.WorkbookData(rows=list(raw.get("rows") or []), excluded=dict(raw.get("excluded") or {}),
                               no_amount=waiting)
        summary = bw.import_data(data, current_user)
        db.session.commit()
    except (bw.WorkbookError, ValueError, TypeError) as exc:
        return _fail(exc, url_for("mukululo_migration.import_book"))
    waiting = summary.get("staged", 0)
    flash(f"Imported {summary['added']} new Mukululo row(s); {summary['skipped']} already present were skipped."
          + (f" {waiting} row(s) with no readable amount were kept under Needs Amount (no amount invented, not counted)."
             if waiting else "")
          + " No contributor was matched or created.", "success")
    return redirect(url_for("mukululo_migration.index"))


# --- Needs Amount: rows whose amount could not be read -----------------------------------------

@migration_bp.route("/needs-amount")
@login_required
@roles_required(*ADMIN)
def needs_amount():
    f = request.args.get("f") if request.args.get("f") in ("needs", "resolved", "excluded", "all") else "needs"
    status = {"needs": mm.STAGING.NEEDS_AMOUNT, "resolved": mm.STAGING.RESOLVED, "excluded": mm.STAGING.EXCLUDED}.get(f)
    return render_template("mukululo_migration/needs_amount.html", rows=mm.staging_rows(status), f=f,
                           progress=mm.progress(), finalized=mm.is_finalized())


@migration_bp.route("/needs-amount/<int:row_id>")
@login_required
@roles_required(*ADMIN)
def needs_amount_row(row_id):
    try:
        row = mm.get_staging(row_id)
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.needs_amount"))
    return render_template("mukululo_migration/needs_amount_row.html", row=row, finalized=mm.is_finalized(),
                           amount=request.args.get("amount", ""), progress=mm.progress())


@migration_bp.route("/needs-amount/<int:row_id>/resolve", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def needs_amount_resolve(row_id):
    here = url_for("mukululo_migration.needs_amount_row", row_id=row_id)
    try:
        row = mm.resolve_amount(row_id, request.form.get("amount"), current_user, request.form.get("confirm") == "y")
        db.session.commit()
    except mm.MigrationError as exc:
        return _fail(exc, here)
    left = mm.progress()["unresolved_rows"]
    flash(f'Source line {row.source_row} saved with UGX {row.amount:,}. "{row.book_name}" is now in the normal '
          f"unmatched-name list (not matched to anyone). {left} row{'s' if left != 1 else ''} still need an amount.", "success")
    return redirect(url_for("mukululo_migration.needs_amount") if left else url_for("mukululo_migration.index"))


@migration_bp.route("/needs-amount/<int:row_id>/exclude", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def needs_amount_exclude(row_id):
    here = url_for("mukululo_migration.needs_amount_row", row_id=row_id)
    try:
        row = mm.exclude_unresolved(row_id, request.form.get("reason"), current_user, request.form.get("confirm") == "y")
        db.session.commit()
    except mm.MigrationError as exc:
        return _fail(exc, here)
    flash(f"Source line {row.source_row} excluded with a recorded reason. It stays visible under Needs Amount "
          "(Excluded) and in the migration history.", "success")
    return redirect(url_for("mukululo_migration.needs_amount"))


@migration_bp.route("/needs-amount/<int:row_id>/restore", methods=["POST"])
@login_required
@roles_required(*ADMIN)
def needs_amount_restore(row_id):
    try:
        row = mm.restore_unresolved(row_id, current_user)
        db.session.commit()
    except mm.MigrationError as exc:
        return _fail(exc, url_for("mukululo_migration.needs_amount", f="excluded"))
    flash(f"Source line {row.source_row} is back under Needs Amount.", "success")
    return redirect(url_for("mukululo_migration.needs_amount"))


# --- final verification / finalize ----------------------------------------------------------------

@migration_bp.route("/finalize", methods=["GET", "POST"])
@login_required
@roles_required(*ADMIN)
def finalize():
    if request.method == "POST":
        try:
            mm.finalize(current_user, request.form.get("confirm") == "y", request.form.get("note"))
            db.session.commit()
        except mm.MigrationError as exc:
            return _fail(exc, url_for("mukululo_migration.finalize"))
        flash("Mukululo migration finalized. Contributor statements now include the attributed historical rows.", "success")
        return redirect(url_for("mukululo_migration.finalize"))
    return render_template("mukululo_migration/finalize.html", v=mm.verification())
