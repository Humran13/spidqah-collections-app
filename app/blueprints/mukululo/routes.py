"""Mukululo Use / Disbursement (fund ledger).

Reads and writes only the disbursement tables. Contributions, contributor
totals, historical totals, the book layer and banking are never touched.
"""
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.extensions import db
from app.models import AuditLog, MukululoDisbursement, TransactionStatus, UserRole
from app.services import mukululo_fund as fund
from app.services.pooled_cash import pooled_historical_issued_all_time
from app.utils import parse_amount_ugx, roles_required
from app.services.report_filters import parse_iso_date

mukululo_bp = Blueprint("mukululo", __name__, url_prefix="/mukululo-use")

VIEW_ROLES = (UserRole.ADMIN, UserRole.DATA_ENTRY, UserRole.VIEWER)
CREATE_ROLES = (UserRole.ADMIN, UserRole.DATA_ENTRY)
ADMIN_ONLY = (UserRole.ADMIN,)


def _get(disbursement_id) -> MukululoDisbursement:
    row = db.session.get(MukululoDisbursement, disbursement_id)
    if row is None:
        abort(404)
    return row


@mukululo_bp.route("/")
@login_required
@roles_required(*VIEW_ROLES)
def index():
    show = request.args.get("show", "active")
    q = MukululoDisbursement.query
    if show == "voided":
        q = q.filter(MukululoDisbursement.status == TransactionStatus.VOID)
    elif show != "all":
        show = "active"
        q = q.filter(MukululoDisbursement.status == TransactionStatus.ACTIVE)
    rows = q.order_by(MukululoDisbursement.use_date.desc(), MukululoDisbursement.id.desc()).limit(300).all()
    return render_template(
        "mukululo/index.html", summary=fund.summary(), rows=rows, show=show,
        over_allocated=fund.over_allocated_months(), pooled_issued=pooled_historical_issued_all_time(),
        can_create=current_user.role in CREATE_ROLES)


@mukululo_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required(*CREATE_ROLES)
def new():
    form = {k: request.form.get(k, "") for k in ("use_date", "amount", "purpose", "recipient", "reference", "note")}
    if request.method == "GET":
        form["use_date"] = date.today().isoformat()
        return render_template("mukululo/new.html", form=form, plan=None, summary=fund.summary())

    action = request.form.get("action", "preview")
    plan, error = None, None
    try:
        use_date = parse_iso_date(form["use_date"])
        if use_date is None:
            raise fund.DisbursementError("Enter a valid date.")
        fund.validate_use_date(use_date)
        try:
            amount = parse_amount_ugx(form["amount"])
        except ValueError as exc:
            raise fund.DisbursementError(str(exc))
        if not form["purpose"].strip():
            raise fund.DisbursementError("Purpose is required.")
        plan = fund.plan_allocation(use_date, amount)
        if not plan.ok:
            raise fund.DisbursementError(fund.insufficient_message(plan))

        if action == "save":
            row = fund.create_disbursement(
                use_date, amount, form["purpose"], current_user, recipient=form["recipient"],
                reference=form["reference"], note=form["note"],
                expected_signature=request.form.get("plan_signature") or "")
            db.session.commit()
            flash(f"Use recorded: UGX {amount:,}. Available Mukululo is now UGX {fund.available_balance():,}.", "success")
            return redirect(url_for("mukululo.detail", disbursement_id=row.id))
    except fund.DisbursementError as exc:
        db.session.rollback()
        error = str(exc)
        flash(error, "danger")           # `plan` (if any) is the fresh one: shown again for re-confirmation
    return render_template("mukululo/new.html", form=form, plan=plan, error=error, summary=fund.summary())


@mukululo_bp.route("/<int:disbursement_id>")
@login_required
@roles_required(*VIEW_ROLES)
def detail(disbursement_id):
    row = _get(disbursement_id)
    trail = (AuditLog.query.filter_by(entity_type="MukululoDisbursement", entity_id=row.id)
             .order_by(AuditLog.timestamp.asc(), AuditLog.id.asc()).all())
    return render_template("mukululo/detail.html", row=row, trail=trail,
                           is_admin=current_user.role in ADMIN_ONLY, summary=fund.summary())


@mukululo_bp.route("/<int:disbursement_id>/edit", methods=["POST"])
@login_required
@roles_required(*ADMIN_ONLY)
def edit(disbursement_id):
    row = _get(disbursement_id)
    try:
        fund.update_details(row, current_user, request.form.get("purpose"), request.form.get("recipient"),
                            request.form.get("reference"), request.form.get("note"))
        db.session.commit()
        flash("Details updated.", "success")
    except fund.DisbursementError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("mukululo.detail", disbursement_id=row.id))


@mukululo_bp.route("/<int:disbursement_id>/void", methods=["POST"])
@login_required
@roles_required(*ADMIN_ONLY)
def void(disbursement_id):
    row = _get(disbursement_id)
    try:
        fund.void_disbursement(row, current_user, request.form.get("reason"))
        db.session.commit()
        flash(f"Use voided. Available Mukululo is now UGX {fund.available_balance():,}.", "success")
    except fund.DisbursementError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("mukululo.detail", disbursement_id=row.id))


@mukululo_bp.route("/monthly")
@login_required
@roles_required(*VIEW_ROLES)
def monthly():
    year = request.args.get("year", type=int) or date.today().year
    if not 2000 <= year <= 2100:
        year = date.today().year
    rows = fund.monthly_report(year)
    totals = {"collected": sum(r["collected"] for r in rows), "used": sum(r["used"] for r in rows)}
    return render_template("mukululo/monthly.html", year=year, rows=rows, totals=totals,
                           summary=fund.summary(), over_allocated=fund.over_allocated_months())
