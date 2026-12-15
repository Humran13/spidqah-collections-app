from datetime import date

from flask import Blueprint, render_template, request
from flask_login import current_user, login_required

from app.models import (
    CollectionType,
    FundType,
    ContributionTransaction,
    TransactionStatus,
    BankDeposit,
    UserRole,
)
from app.services.mukululo_fund import summary as mukululo_fund_summary
from app.services.totals import month_official_total, month_official_fund_total, month_bounds
from app.services.pooled_cash import overall_awaiting_banking, pooled_historical_issued_all_time
from app.services.mukululo_cash import unbanked_used_total
from app.services.close_reconciliation import pending_count
from app.utils import today_local

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
@login_required
def dashboard():
    today = today_local()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month

    mukululo = month_official_total(year, month, CollectionType.MUKULULO)
    friday = month_official_total(year, month, CollectionType.FRIDAY)
    sunday = month_official_total(year, month, CollectionType.SUNDAY)
    friday_sunday_combined = friday + sunday
    overall = mukululo + friday_sunday_combined

    start, end = month_bounds(year, month)
    mukululo_banked = _month_deposited(FundType.MUKULULO, start, end)
    # Mukululo cash spent before it was banked (a Mukululo Use paid from
    # unbanked cash) no longer exists to be banked.
    mukululo_cash_used = unbanked_used_total(start=start, end=end)
    fs_banked = _month_deposited(FundType.FRIDAY_SUNDAY, start, end)

    cards = {
        "mukululo": {
            "collected": mukululo,
            "banked": mukululo_banked,
            "awaiting": mukululo - mukululo_banked - mukululo_cash_used,
            "cash_used": mukululo_cash_used,
        },
        "friday": {"collected": friday},
        "sunday": {"collected": sunday},
        "friday_sunday": {
            "collected": friday_sunday_combined,
            "banked": fs_banked,
            "awaiting": friday_sunday_combined - fs_banked,
        },
        "overall": {
            "collected": overall,
            "banked": mukululo_banked + fs_banked,
            "awaiting": overall - (mukululo_banked + fs_banked) - mukululo_cash_used,
        },
    }

    recent_transactions = (
        ContributionTransaction.query.filter(ContributionTransaction.status == TransactionStatus.ACTIVE)
        .order_by(ContributionTransaction.created_at.desc())
        .limit(10)
        .all()
    )
    recent_deposits = BankDeposit.query.order_by(BankDeposit.created_at.desc()).limit(10).all()

    # Corrected, pooled, all-time "cash that still exists and can
    # actually be banked" - NOT simply the sum of the two per-fund cards
    # above, which deliberately do not attempt to split the pooled
    # historical pre-bank outflow between funds (see app.services.pooled_cash).
    overall_awaiting_all_time = overall_awaiting_banking()
    historical_issued_all_time = pooled_historical_issued_all_time()

    return render_template(
        "main/dashboard.html",
        year=year,
        month=month,
        cards=cards,
        recent_transactions=recent_transactions,
        recent_deposits=recent_deposits,
        overall_awaiting_all_time=overall_awaiting_all_time,
        historical_issued_all_time=historical_issued_all_time,
        mukululo_fund=mukululo_fund_summary() if current_user.role != UserRole.COLLECTOR else None,
        pending_closures=pending_count(today) if current_user.role in (UserRole.ADMIN, UserRole.DATA_ENTRY) else 0,
        today=today,
    )


def _month_deposited(fund, start, end):
    from sqlalchemy import func
    total = (
        BankDeposit.query.filter(
            BankDeposit.fund == fund,
            BankDeposit.deposit_date >= start,
            BankDeposit.deposit_date <= end,
        )
        .with_entities(func.coalesce(func.sum(BankDeposit.amount), 0))
        .scalar()
    )
    return int(total or 0)
