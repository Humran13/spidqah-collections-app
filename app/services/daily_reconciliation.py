"""Daily Reconciliation report data (every Daily Close over time).

This is READ-ONLY reporting over the existing CollectionSession records
(the Daily Close). Nothing here writes to the database.

The report uses the SAME complete calculation as the Close Day page
(``app.services.close_reconciliation``), so a day that is fully accounted for
never shows as SHORT just because its cash count alone was lower than the day's
total:

    expected  = the day's ACTIVE contributions, today (not a stale snapshot)
    accounted = verified cash + authorised organisation Mobile Money
                + money paid straight into the bank + authorised disbursements
    difference = accounted - expected

Money still in a personal Mobile Money wallet is shown on its own and is NOT
accounted for. A day an Admin accepted is shown as ACCEPTED (never BALANCED) and
its difference stays in the totals; a day whose entries changed after it was
reconciled is shown as CHANGED.

Bank Reconciliation is a separate report and is not touched here.
"""
from sqlalchemy.orm import joinedload

from app.models import CollectionSession
from app.services import close_reconciliation as cr

# The report's own vocabulary (kept from the original report where it still applies).
REPORT_STATUS = {"RECONCILED": "BALANCED", "SHORT": "SHORT", "OVER": "OVER", "ACCEPTED": "ACCEPTED",
                 "CHANGED": "CHANGED", "NOT_CLOSED": "SHORT"}


def closes_in_range(start, end):
    """Daily Closes whose collection date is in [start, end], oldest first.
    Loads the closer and the accepting Admin in the same query to avoid per-row lookups."""
    return (
        CollectionSession.query.options(joinedload(CollectionSession.created_by),
                                        joinedload(CollectionSession.variance_accepted_by))
        .filter(CollectionSession.date >= start, CollectionSession.date <= end)
        .order_by(CollectionSession.date.asc())
        .all()
    )


def close_row(close: CollectionSession, st) -> dict:
    return {
        "date": close.date,
        "mukululo": st.types.get("MUKULULO", 0),
        "friday": st.types.get("FRIDAY", 0),
        "sunday": st.types.get("SUNDAY", 0),
        "expected": st.total,
        "physical": st.cash,                      # cash counted in the safe
        "mobile": st.mobile,                      # authorised organisation Mobile Money
        "org_account": st.org_account,
        "banked": st.banked,
        "paid_out": st.paid_out,
        "personal": st.personal,                  # personal wallet: not accounted for
        "accounted": st.accounted,
        "difference": st.difference,              # accounted - expected (the complete figure)
        "cash_difference": st.cash - st.total,    # the old cash-only figure, for reference
        "status": REPORT_STATUS[st.status],
        "status_label": st.label,
        "accepted": st.accepted,
        "accepted_reason": st.accepted_reason if st.accepted else "",
        "accepted_by": st.accepted_by if st.accepted else "",
        "accepted_at": st.accepted_at if st.accepted else None,
        "acceptance_voided": st.acceptance_voided,
        "changed": st.changed,
        "closed_by": close.created_by.display_name if close.created_by else "",
        "closed_at": close.created_at,
        "notes": close.notes or "",
    }


def daily_reconciliation_rows(start, end):
    closes = closes_in_range(start, end)
    return [close_row(c, st) for c, st in zip(closes, cr.assess_closes(closes))]


def summarize(rows) -> dict:
    """Totals over the ENTIRE filtered result set (there is no pagination)."""
    summary = {
        "days": len(rows),
        "mukululo": sum(r["mukululo"] for r in rows),
        "friday": sum(r["friday"] for r in rows),
        "sunday": sum(r["sunday"] for r in rows),
        "expected": sum(r["expected"] for r in rows),
        "physical": sum(r["physical"] for r in rows),
        "mobile": sum(r["mobile"] for r in rows),
        "banked": sum(r["banked"] for r in rows),
        "paid_out": sum(r["paid_out"] for r in rows),
        "personal": sum(r["personal"] for r in rows),
        "accounted": sum(r["accounted"] for r in rows),
        "balanced": 0,
        "short": 0,
        "over": 0,
        "accepted": 0,
        "changed": 0,
        "total_short": 0,      # absolute sum of negative day differences (accepted days included: still a difference)
        "total_over": 0,       # sum of positive day differences
        "accepted_difference": 0,   # the part of the above an Admin accepted (signed)
    }
    for r in rows:
        summary[r["status"].lower()] += 1
        if r["difference"] < 0:
            summary["total_short"] += -r["difference"]
        elif r["difference"] > 0:
            summary["total_over"] += r["difference"]
        if r["accepted"]:
            summary["accepted_difference"] += r["difference"]
    summary["net_difference"] = summary["accounted"] - summary["expected"]
    return summary
