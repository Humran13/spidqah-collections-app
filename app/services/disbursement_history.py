"""Disbursement history: every outflow in one dated list, plus period totals.

Read-only. It never writes, never changes a balance and creates no transaction.

Two kinds of row, kept distinct so nothing is counted twice:

  DISBURSEMENT  an ``MukululoDisbursement`` recorded through the app (Disburse).
  HISTORICAL    pre-bank cash already deducted before the app tracked disbursements
                (``HistoricalCashMovement``). It is shown for completeness with its
                original details only; fields that were never recorded say
                "Not recorded". A movement that a disbursement already claims
                (PREBANK_RECORDED) shows only its UNCLAIMED remainder, so that
                payment appears once.
  UNITEMISED    only if the monthly totals' pre-bank outflow (the figure the
                dashboard has already deducted) exceeds what the itemised rows
                explain. No date, recipient or reason is invented.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import List, Optional

from app.models import (
    CashMovementType,
    HistoricalCashMovement,
    MukululoDisbursement,
    MukululoSourceType,
    PAYMENT_METHODS,
    TransactionStatus,
)
from app.services import mukululo_cash as cash
from app.services.pooled_cash import pooled_historical_issued_all_time

NOT_RECORDED = "Not recorded"
HISTORICAL_SOURCE = "Historical pre-bank cash (already deducted)"
KIND_DISBURSEMENT, KIND_HISTORICAL, KIND_UNITEMISED = "DISBURSEMENT", "HISTORICAL", "UNITEMISED"


@dataclass
class HistoryRow:
    kind: str
    date: Optional[date]
    amount: int                      # historical RETURN rows are negative (cash came back)
    source: str
    payment_method: str
    recipient: str
    reason: str
    recorded_by: str
    disbursement_id: Optional[int] = None
    voided: bool = False
    reference: str = ""

    @property
    def counts(self):
        return not self.voided


def _disbursements(start, end, include_voided):
    q = MukululoDisbursement.query
    if not include_voided:
        q = q.filter(MukululoDisbursement.status == TransactionStatus.ACTIVE)
    if start:
        q = q.filter(MukululoDisbursement.use_date >= start)
    if end:
        q = q.filter(MukululoDisbursement.use_date <= end)
    for r in q.order_by(MukululoDisbursement.use_date.desc(), MukululoDisbursement.id.desc()).all():
        yield HistoryRow(KIND_DISBURSEMENT, r.use_date, r.amount, r.source_label, r.payment_method_label,
                         r.recipient or NOT_RECORDED, r.purpose, r.created_by.display_name if r.created_by else NOT_RECORDED,
                         disbursement_id=r.id, voided=not r.is_active, reference=r.reference or "")


def _claimed_by_disbursements() -> int:
    """Pre-bank cash that ACTIVE disbursements already show as their own rows."""
    return cash.source_total(MukululoSourceType.PREBANK_RECORDED)


def _historical(start, end):
    rows, itemised = [], 0
    for mv in (HistoricalCashMovement.query.filter(HistoricalCashMovement.status == TransactionStatus.ACTIVE)
               .order_by(HistoricalCashMovement.movement_date.desc(), HistoricalCashMovement.id.desc()).all()):
        if mv.movement_type == CashMovementType.RETURN:
            amount = -mv.amount
        else:
            amount = mv.amount - cash.linked_to_movement(mv.id)
        itemised += amount
        if amount == 0 or (start and mv.movement_date < start) or (end and mv.movement_date > end):
            continue
        label = "Cash returned (pre-bank)" if mv.movement_type == CashMovementType.RETURN else mv.description
        rows.append(HistoryRow(KIND_HISTORICAL, mv.movement_date, amount, HISTORICAL_SOURCE, NOT_RECORDED, NOT_RECORDED,
                               label or NOT_RECORDED, mv.created_by.display_name if mv.created_by else NOT_RECORDED,
                               reference=mv.source or ""))
    return rows, itemised


def history(start: Optional[date] = None, end: Optional[date] = None, include_voided: bool = False) -> List[HistoryRow]:
    rows = list(_disbursements(start, end, include_voided))
    hist, itemised = _historical(start, end)
    rows += hist
    if not start and not end:
        # What the dashboard already deducted that the itemised rows do not explain (+ what disbursements claim).
        gap = pooled_historical_issued_all_time() - itemised - _claimed_by_disbursements()
        if gap:
            rows.append(HistoryRow(KIND_UNITEMISED, None, gap, HISTORICAL_SOURCE, NOT_RECORDED, NOT_RECORDED,
                                   "Pre-bank outflow in the monthly totals; original details not available",
                                   NOT_RECORDED))
    rows.sort(key=lambda r: (r.date is None, -(r.date.toordinal()) if r.date else 0))
    return rows


def totals(rows: List[HistoryRow]) -> dict:
    counted = [r for r in rows if r.counts]
    rec = sum(r.amount for r in counted if r.kind == KIND_DISBURSEMENT)
    hist = sum(r.amount for r in counted if r.kind in (KIND_HISTORICAL, KIND_UNITEMISED))
    return {"recorded": rec, "historical": hist, "all": rec + hist, "count": len(counted)}


def period_totals(rows: List[HistoryRow], by="month") -> list:
    """[(key, label, recorded, historical, total)] newest first. Undated rows are left out (they have no period)."""
    acc = defaultdict(lambda: [0, 0])
    for r in rows:
        if not r.counts or r.date is None:
            continue
        key = (r.date.year, r.date.month) if by == "month" else (r.date.year,)
        acc[key][0 if r.kind == KIND_DISBURSEMENT else 1] += r.amount
    out = []
    for key in sorted(acc, reverse=True):
        label = date(key[0], key[1], 1).strftime("%B %Y") if by == "month" else str(key[0])
        rec, hist = acc[key]
        out.append((key, label, rec, hist, rec + hist))
    return out
