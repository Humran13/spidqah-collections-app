from datetime import date

from sqlalchemy import func

from app.extensions import db
from app.models import (
    BankDeposit,
    BankAdjustment,
    BankAccount,
    FundType,
    AdjustmentDirection,
)
from app.services.totals import collected_fund_total_all_time
from app.services.mukululo_cash import unbanked_used_total


def deposited_fund_total_all_time(fund: FundType, upto: date = None) -> int:
    q = BankDeposit.query.filter(BankDeposit.fund == fund)
    if upto is not None:
        q = q.filter(BankDeposit.deposit_date <= upto)
    total = q.with_entities(func.coalesce(func.sum(BankDeposit.amount), 0)).scalar()
    return int(total or 0)


def awaiting_banking(fund: FundType, upto: date = None) -> int:
    """Collected - deposited, and (Mukululo only) minus Mukululo cash already
    spent from the unbanked pile by an ACTIVE Mukululo use. That cash no
    longer exists to be banked."""
    collected = collected_fund_total_all_time(fund, upto=upto)
    deposited = deposited_fund_total_all_time(fund, upto=upto)
    spent_unbanked = unbanked_used_total(upto=upto) if fund == FundType.MUKULULO else 0
    return collected - deposited - spent_unbanked


def deposit_available(fund: FundType, deposit_date: date) -> int:
    """How much may be deposited on ``deposit_date`` for ``fund``.

    Normally the awaiting-banking figure as of that date. If Mukululo cash was
    spent from the unbanked pile on a LATER date, the stricter all-time figure
    applies too, so back-dating a deposit cannot bank cash already spent."""
    available = awaiting_banking(fund, upto=deposit_date)
    if fund == FundType.MUKULULO and unbanked_used_total() > unbanked_used_total(upto=deposit_date):
        available = min(available, awaiting_banking(fund))
    return available


def deposits_into_account_total(bank_account_id: int, upto: date = None) -> int:
    q = BankDeposit.query.filter(BankDeposit.bank_account_id == bank_account_id)
    if upto is not None:
        q = q.filter(BankDeposit.deposit_date <= upto)
    total = q.with_entities(func.coalesce(func.sum(BankDeposit.amount), 0)).scalar()
    return int(total or 0)


def adjustments_total(bank_account_id: int, upto: date = None) -> int:
    q = BankAdjustment.query.filter(BankAdjustment.bank_account_id == bank_account_id)
    if upto is not None:
        q = q.filter(BankAdjustment.date <= upto)
    increase = q.filter(BankAdjustment.direction == AdjustmentDirection.INCREASE).with_entities(
        func.coalesce(func.sum(BankAdjustment.amount), 0)
    ).scalar()
    decrease = q.filter(BankAdjustment.direction == AdjustmentDirection.DECREASE).with_entities(
        func.coalesce(func.sum(BankAdjustment.amount), 0)
    ).scalar()
    return int(increase or 0) - int(decrease or 0)


def estimated_balance(bank_account: BankAccount, upto: date = None) -> int:
    """opening_balance + deposits into this physical account + adjustments.

    Note: this is the PHYSICAL account balance (based on what was actually
    deposited into it), independent of fund ownership - money can be
    deposited into a bank account that belongs to a different fund.
    """
    opening = bank_account.opening_balance or 0
    deposits = deposits_into_account_total(bank_account.id, upto=upto)
    adj = adjustments_total(bank_account.id, upto=upto)
    return opening + deposits + adj
