from datetime import date, datetime

from flask import Blueprint, render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user

from app.extensions import db
from app.models import (
    Contributor,
    ContributionTransaction,
    CollectionType,
    TransactionStatus,
    UserRole,
    AuditAction,
    ContributorAnnualMukululoTarget,
)
from app.services.totals import contributor_detail_total
from app.services.contributors import find_exact, find_similar
from app.services.audit import log_audit
from app.utils import roles_required, parse_amount_ugx
from app.services.mukululo_statement import (HISTORICAL_SOURCE, book_names_for, build_statement_for,
                                             get_target, historical_entries, migration_open)
from app.blueprints.contributors.forms import ContributorForm

contributors_bp = Blueprint("contributors", __name__, url_prefix="/contributors")

MANAGE_ROLES = (UserRole.ADMIN, UserRole.DATA_ENTRY)


@contributors_bp.route("/")
@login_required
def list_contributors():
    q = request.args.get("q", "").strip()
    show_inactive = request.args.get("show_inactive") == "1"
    query = Contributor.query.filter(Contributor.merged_into_id.is_(None))
    if not show_inactive:
        query = query.filter(Contributor.active.is_(True))
    if q:
        query = query.filter(Contributor.name_normalized.ilike(f"%{Contributor.normalize(q)}%"))
    contributors = query.order_by(Contributor.name.asc()).all()
    return render_template("contributors/list.html", contributors=contributors, q=q, show_inactive=show_inactive)


@contributors_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required(*MANAGE_ROLES)
def new_contributor():
    form = ContributorForm()
    if form.validate_on_submit():
        name = form.name.data.strip()
        existing = find_exact(name)
        if existing:
            flash(f'"{existing.name}" already exists.', "warning")
            return redirect(url_for("contributors.profile", contributor_id=existing.id))

        similar = find_similar(name)
        if similar and request.form.get("confirm_new") != "1":
            return render_template("contributors/new.html", form=form, similar=similar)

        contributor = Contributor(
            name=name,
            name_normalized=Contributor.normalize(name),
            phone=(form.phone.data or "").strip() or None,
            notes=(form.notes.data or "").strip() or None,
            active=True,
            created_by_id=current_user.id,
        )
        db.session.add(contributor)
        db.session.commit()
        flash(f"Contributor {contributor.name} added.", "success")
        return redirect(url_for("contributors.profile", contributor_id=contributor.id))

    return render_template("contributors/new.html", form=form, similar=None)


@contributors_bp.route("/<int:contributor_id>")
@login_required
def profile(contributor_id):
    contributor = db.session.get(Contributor, contributor_id)
    if not contributor:
        flash("Contributor not found.", "danger")
        return redirect(url_for("contributors.list_contributors"))

    year = request.args.get("year", type=int) or date.today().year
    start, end = date(year, 1, 1), date(year, 12, 31)

    mukululo_total = contributor_detail_total([CollectionType.MUKULULO], start, end, contributor.id)
    friday_total = contributor_detail_total([CollectionType.FRIDAY], start, end, contributor.id)
    sunday_total = contributor_detail_total([CollectionType.SUNDAY], start, end, contributor.id)

    # Voided entries stay visible (muted, marked VOIDED) for traceability.
    # Totals above are computed separately and exclude them.
    txn_query = ContributionTransaction.query.filter(
        ContributionTransaction.contributor_id == contributor.id,
        ContributionTransaction.date >= start,
        ContributionTransaction.date <= end,
    )
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    if date_from:
        txn_query = txn_query.filter(ContributionTransaction.date >= datetime.strptime(date_from, "%Y-%m-%d").date())
    if date_to:
        txn_query = txn_query.filter(ContributionTransaction.date <= datetime.strptime(date_to, "%Y-%m-%d").date())
    collection_type = request.args.get("type")
    if collection_type in CollectionType.__members__:
        txn_query = txn_query.filter(ContributionTransaction.collection_type == CollectionType[collection_type])

    transactions = txn_query.order_by(ContributionTransaction.date.desc()).all()
    # Headline Mukululo figure = exactly what the printed statement shows
    # (finalized historical book detail + active entries), so the two agree.
    stmt = build_statement_for(contributor, start, end)
    target = get_target(contributor.id, year)
    target_view = None
    if target is not None:
        target_view = {
            "amount": target.amount, "note": target.note, "contributed": stmt.total,
            "remaining": max(0, target.amount - stmt.total),
            "percent": int(round(stmt.total * 100 / target.amount)),
        }
    # Unified Mukululo history (display filter only - totals above never change with it).
    src = request.args.get("src") if request.args.get("src") in ("historical", "live") else ""
    history_lines = [l for l in stmt.lines
                     if not src or (l.source == HISTORICAL_SOURCE) == (src == "historical")]
    history_lines = sorted(history_lines, key=lambda l: (l.date, l.entered_on or date.min), reverse=True)
    book_names = book_names_for(contributor.id) if current_user.role == UserRole.ADMIN else []
    pending_book_rows = sum(n["pending"] for n in book_names)

    return render_template(
        "contributors/profile.html",
        provisional=stmt.provisional,
        contributor=contributor,
        year=year,
        mukululo_total=mukululo_total,
        friday_total=friday_total,
        sunday_total=sunday_total,
        overall_total=mukululo_total + friday_total + sunday_total,
        transactions=transactions,
        statement_total=stmt.total,
        statement_count=stmt.count,
        stmt=stmt, history_lines=history_lines, src=src, book_names=book_names,
        pending_book_rows=pending_book_rows,
        target=target_view,
        type_filter=collection_type if collection_type in CollectionType.__members__ else "",
        can_edit=current_user.role in (UserRole.ADMIN, UserRole.DATA_ENTRY),
        reason_required=current_user.role != UserRole.ADMIN,
        return_to=request.full_path.rstrip("?"),
    )


@contributors_bp.route("/<int:contributor_id>/historical-book")
@login_required
def historical_book(contributor_id):
    """Every confirmed historical book contribution of one contributor, beside the live ones.

    Read-only: it shows exactly the rows the Mukululo statement counts (same
    eligibility rule, same go-live boundary) and writes nothing. Admins get a
    link to manage the assignments while the migration is still open."""
    contributor = db.session.get(Contributor, contributor_id)
    if not contributor:
        flash("Contributor not found.", "danger")
        return redirect(url_for("contributors.list_contributors"))
    year = request.args.get("year", type=int)
    if year and not 2000 <= year <= 2100:
        year = None
    start, end = (date(year, 1, 1), date(year, 12, 31)) if year else (date(2000, 1, 1), date(2100, 12, 31))
    stmt = build_statement_for(contributor, start, end)
    entries = historical_entries(contributor.id, start, end)
    is_admin = current_user.role == UserRole.ADMIN
    return render_template(
        "contributors/historical_book.html", contributor=contributor, year=year, stmt=stmt, entries=entries,
        provisional=stmt.provisional, can_manage=is_admin and migration_open(),
        book_names=book_names_for(contributor.id) if is_admin else [])


@contributors_bp.route("/<int:contributor_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required(*MANAGE_ROLES)
def edit_contributor(contributor_id):
    contributor = db.session.get(Contributor, contributor_id)
    if not contributor:
        flash("Contributor not found.", "danger")
        return redirect(url_for("contributors.list_contributors"))

    form = ContributorForm(obj=contributor)
    if form.validate_on_submit():
        before = {"name": contributor.name, "phone": contributor.phone, "active": contributor.active}
        contributor.name = form.name.data.strip()
        contributor.name_normalized = Contributor.normalize(contributor.name)
        contributor.phone = (form.phone.data or "").strip() or None
        contributor.notes = (form.notes.data or "").strip() or None
        contributor.active = form.active.data
        after = {"name": contributor.name, "phone": contributor.phone, "active": contributor.active}
        log_audit("Contributor", contributor.id, AuditAction.EDIT, before=before, after=after)
        db.session.commit()
        flash("Contributor updated.", "success")
        return redirect(url_for("contributors.profile", contributor_id=contributor.id))

    return render_template("contributors/edit.html", form=form, contributor=contributor)


@contributors_bp.route("/<int:contributor_id>/target", methods=["POST"])
@login_required
@roles_required(*MANAGE_ROLES)
def set_target(contributor_id):
    """Optional declared annual Mukululo target. Presentation only: it is
    never read by any accounting calculation."""
    contributor = db.session.get(Contributor, contributor_id)
    if not contributor:
        flash("Contributor not found.", "danger")
        return redirect(url_for("contributors.list_contributors"))
    year = request.form.get("year", type=int)
    back = url_for("contributors.profile", contributor_id=contributor.id, year=year or date.today().year)
    if not year or not 2000 <= year <= 2100:
        flash("Choose a valid year.", "danger")
        return redirect(back)
    try:
        amount = parse_amount_ugx(request.form.get("amount"))
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(back)
    note = (request.form.get("note") or "").strip()[:300] or None

    target = get_target(contributor.id, year)
    if target is None:
        target = ContributorAnnualMukululoTarget(contributor_id=contributor.id, year=year, amount=amount,
                                                 note=note, created_by_id=current_user.id)
        db.session.add(target)
        db.session.flush()
        log_audit("ContributorAnnualMukululoTarget", target.id, AuditAction.CREATE,
                  after={"contributor_id": contributor.id, "year": year, "amount": amount, "note": note})
    else:
        before = {"amount": target.amount, "note": target.note}
        target.amount, target.note = amount, note
        target.updated_by_id, target.updated_at = current_user.id, datetime.utcnow()
        log_audit("ContributorAnnualMukululoTarget", target.id, AuditAction.EDIT, before=before,
                  after={"amount": amount, "note": note})
    db.session.commit()
    flash(f"Target for {year} saved.", "success")
    return redirect(back)


@contributors_bp.route("/<int:contributor_id>/target/<int:year>/remove", methods=["POST"])
@login_required
@roles_required(*MANAGE_ROLES)
def remove_target(contributor_id, year):
    target = get_target(contributor_id, year)
    if target is not None:
        log_audit("ContributorAnnualMukululoTarget", target.id, AuditAction.VOID,
                  before={"contributor_id": contributor_id, "year": year, "amount": target.amount,
                          "note": target.note})
        db.session.delete(target)
        db.session.commit()
        flash(f"Target for {year} removed.", "success")
    return redirect(url_for("contributors.profile", contributor_id=contributor_id, year=year))
