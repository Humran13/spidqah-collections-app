"""Cash-side figures for Mukululo uses (payment sources).

Deliberately tiny and dependency-free (models only) so the existing banking
and pooled-cash services can use it without import cycles.

Only sources of ACTIVE uses count, so a void releases cash automatically.
"""
from sqlalchemy import func

from app.models import (
    MukululoDisbursement,
    MukululoDisbursementSource,
    MukululoSourceType,
    TransactionStatus,
)


def source_total(source_type, upto=None, start=None, end=None, exclude_disbursement_id=None) -> int:
    """Sum of ACTIVE uses' source amounts of one type, filtered by the use date."""
    q = (MukululoDisbursementSource.query
         .join(MukululoDisbursement, MukululoDisbursement.id == MukululoDisbursementSource.disbursement_id)
         .filter(MukululoDisbursement.status == TransactionStatus.ACTIVE,
                 MukululoDisbursementSource.source_type == source_type))
    if upto is not None:
        q = q.filter(MukululoDisbursement.use_date <= upto)
    if start is not None:
        q = q.filter(MukululoDisbursement.use_date >= start)
    if end is not None:
        q = q.filter(MukululoDisbursement.use_date <= end)
    if exclude_disbursement_id is not None:
        q = q.filter(MukululoDisbursement.id != exclude_disbursement_id)
    return int(q.with_entities(func.coalesce(func.sum(MukululoDisbursementSource.amount), 0)).scalar() or 0)


def unbanked_used_total(upto=None, start=None, end=None) -> int:
    """Mukululo cash spent BEFORE it was banked. Reduces cash awaiting banking."""
    return source_total(MukululoSourceType.UNBANKED_CASH, upto=upto, start=start, end=end)


def banked_used_total(upto=None) -> int:
    """Mukululo money paid out of bank accounts (each also a BankAdjustment)."""
    return source_total(MukululoSourceType.BANKED_FUNDS, upto=upto)


def linked_to_movement(movement_id: int) -> int:
    """How much of one HistoricalCashMovement is already claimed by ACTIVE uses."""
    q = (MukululoDisbursementSource.query
         .join(MukululoDisbursement, MukululoDisbursement.id == MukululoDisbursementSource.disbursement_id)
         .filter(MukululoDisbursement.status == TransactionStatus.ACTIVE,
                 MukululoDisbursementSource.source_type == MukululoSourceType.PREBANK_RECORDED,
                 MukululoDisbursementSource.cash_movement_id == movement_id))
    return int(q.with_entities(func.coalesce(func.sum(MukululoDisbursementSource.amount), 0)).scalar() or 0)
