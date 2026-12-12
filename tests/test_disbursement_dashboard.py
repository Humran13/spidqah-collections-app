"""Dashboard Disburse button, the disbursement form, History, and the historical pre-bank outflow.

Synthetic data only. The historical outflow (the dashboard's "already deducted") must show in the history
WITHOUT being deducted again and without creating any transaction.
"""
import html as htmllib
import re
from datetime import date

import pytest

from app.models import (AuditLog, CashMovementType, ContributionTransaction, HistoricalCashMovement,
                        HistoricalOfficialMonthlyTotal, MukululoDisbursement, MukululoSourceType)
from app.services import disbursement_history as dh
from app.services import mukululo_fund as mf
from app.services.pooled_cash import overall_awaiting_banking, pooled_historical_issued_all_time
from tests.conftest import login
from tests.test_mukululo_fund import TODAY_FUND, alice, alloc, fund, give  # noqa: F401

D = "2026-12-08"
HIST_TOTAL = 2_300_000


def body(**kw):
    data = {"use_date": D, "amount": "200,000", "purpose": "Land payment", "payment_method": "MOBILE_MONEY",
            "recipient": "Seller One", "paid_from": "UNBANKED", "action": "preview"}
    data.update(kw)
    return data


def save(client, **kw):
    html = client.post("/mukululo-use/new", data=body(**kw)).data.decode()
    sig = re.search(r'name="plan_signature" value="([0-9a-f]+)"', html).group(1)
    return client.post("/mukululo-use/new", data=body(action="save", plan_signature=sig, **kw))


def text(resp):
    return htmllib.unescape(resp.data.decode())


@pytest.fixture()
def historical(db, admin_user):
    """2,300,000 pre-bank outflow: two original movements, allocated into the monthly totals."""
    db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=2, mukululo_total=3_000_000, friday_total=0, sunday_total=0,
                                                  historical_issued_allocated=1_800_000, locked=True, created_by_id=admin_user.id))
    db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=3, mukululo_total=1_000_000, friday_total=0, sunday_total=0,
                                                  historical_issued_allocated=500_000, locked=True, created_by_id=admin_user.id))
    a = HistoricalCashMovement(movement_date=date(2026, 2, 20), movement_type=CashMovementType.ISSUED, amount=1_800_000,
                               description="Synthetic land deposit", source="Synthetic ledger r.4", created_by_id=admin_user.id)
    b = HistoricalCashMovement(movement_date=date(2026, 3, 9), movement_type=CashMovementType.ISSUED, amount=500_000,
                               created_by_id=admin_user.id)
    db.session.add_all([a, b])
    db.session.commit()
    return a, b


class TestDashboard:
    def test_button_order_colours_and_deposit_removed(self, client, db, admin_user):
        login(client, "admin1")
        html = client.get("/").data.decode()
        bar = html[html.index("Collect</a>") - 300:html.index("Close day") + 20]
        assert bar.index("Collect") < bar.index("Disburse") < bar.index("Close day")
        assert 'class="btn btn-success"' in bar and 'btn btn-disburse' in bar
        assert "bi-bank" not in bar and ">Deposit<" not in bar and "banking/deposits/new" not in bar
        assert "/mukululo-use/new" in html

    def test_deposit_stays_under_banking(self, client, db, admin_user):
        login(client, "admin1")
        assert "Deposit</a>" in client.get("/banking/").data.decode()

    def test_collector_sees_collect_only_and_cannot_disburse(self, client, db, collector_user):
        login(client, "collector1")
        html = client.get("/").data.decode()
        assert "Collect</a>" in html and "dash-disburse" not in html and "Close day" not in html
        assert client.get("/mukululo-use/new").status_code == 403

    def test_data_entry_sees_disburse(self, client, db, data_entry_user):
        login(client, "dataentry1")
        assert "dash-disburse" in client.get("/").data.decode()


class TestForm:
    def test_form_has_every_field_balance_and_history_button(self, client, db, admin_user, fund):
        login(client, "admin1")
        html = client.get("/mukululo-use/new").data.decode()
        for needle in ('name="use_date"', 'name="amount"', 'name="paid_from"', 'name="payment_method"', 'name="recipient"',
                       'name="purpose"', 'id="available-source"', 'id="remaining-after"', "Review disbursement",
                       'id="disburse-history"', "/mukululo-use/history", "Unbanked collections", "Banked funds"):
            assert needle in html, needle
        assert date.today().isoformat() in html                           # date defaults to today

    def test_payment_method_is_required_and_validated(self, client, db, admin_user, fund):
        login(client, "admin1")
        for pm in ("", "BARTER"):
            resp = client.post("/mukululo-use/new", data=body(payment_method=pm, action="save", plan_signature="x"))
            assert resp.status_code == 200 and MukululoDisbursement.query.count() == 0
            assert b"payment method" in resp.data.lower()

    def test_save_records_method_recipient_reason_and_audit(self, client, db, admin_user, fund):
        login(client, "admin1")
        assert save(client).status_code == 302
        row = MukululoDisbursement.query.one()
        assert (row.payment_method, row.recipient, row.purpose) == ("MOBILE_MONEY", "Seller One", "Land payment")
        assert row.payment_method_label == "Mobile money" and row.created_by.username == "admin1"
        log = AuditLog.query.filter_by(entity_type="MukululoDisbursement", entity_id=row.id).one()
        assert '"payment_method": "MOBILE_MONEY"' in log.after_json
        assert "Mobile money" in client.get(f"/mukululo-use/{row.id}").data.decode()

    def test_cannot_disburse_beyond_available_funds(self, client, db, admin_user, fund):
        login(client, "admin1")
        resp = client.post("/mukululo-use/new", data=body(amount="1,600,000", action="save", plan_signature="x"))
        assert b"You cannot disburse UGX 1,600,000" in resp.data and MukululoDisbursement.query.count() == 0
        # banked funds are limited too (nothing banked yet)
        resp = client.post("/mukululo-use/new", data=body(paid_from="BANKED", action="preview"))
        assert MukululoDisbursement.query.count() == 0

    def test_contributions_and_contributor_totals_untouched(self, client, db, admin_user, fund):
        login(client, "admin1")
        before = [(t.id, t.amount, t.status) for t in ContributionTransaction.query.order_by(ContributionTransaction.id)]
        gross = mf.gross_collected()
        assert save(client).status_code == 302
        assert [(t.id, t.amount, t.status) for t in ContributionTransaction.query.order_by(ContributionTransaction.id)] == before
        assert mf.gross_collected() == gross and mf.available_balance() == gross - 200_000


class TestHistory:
    def test_lists_every_column_with_period_totals(self, client, db, admin_user, fund):
        login(client, "admin1")
        assert save(client).status_code == 302
        assert save(client, use_date="2026-11-20", amount="100,000", purpose="Fencing", recipient="Contractor").status_code == 302
        html = text(client.get("/mukululo-use/history"))
        for needle in ("08 Dec 2026", "UGX 200,000", "Unbanked cash", "Mobile money", "Seller One", "Land payment", "admin1",
                       "Fencing", "Contractor", "Monthly totals", "Annual totals", "December 2026", "November 2026", "2026"):
            assert needle in html, needle
        assert 'id="total-recorded">UGX 300,000<' in html and 'id="total-all">UGX 300,000<' in html
        assert "Print" in html

    def test_date_filters_and_voided_toggle(self, client, db, admin_user, fund):
        login(client, "admin1")
        save(client)
        save(client, use_date="2026-11-20", amount="100,000", purpose="Fencing")
        html = text(client.get("/mukululo-use/history?date_from=2026-12-01&date_to=2026-12-31"))
        assert "Land payment" in html and "Fencing" not in html and 'id="total-all">UGX 200,000<' in html
        row = MukululoDisbursement.query.filter_by(purpose="Fencing").one()
        mf.void_disbursement(row, admin_user, "entered twice")
        db.session.commit()
        assert "Fencing" not in text(client.get("/mukululo-use/history"))
        shown = text(client.get("/mukululo-use/history?voided=1"))
        assert "Fencing" in shown and "Voided" in shown and 'id="total-all">UGX 200,000<' in shown   # voided never counted

    def test_roles(self, client, db, admin_user, viewer_user, collector_user, fund):
        login(client, "viewer1")
        assert client.get("/mukululo-use/history").status_code == 200
        client.get("/auth/logout")
        login(client, "collector1")
        assert client.get("/mukululo-use/history").status_code == 403

    def test_history_is_read_only(self, client, db, admin_user, fund, historical):
        login(client, "admin1")
        snap = (MukululoDisbursement.query.count(), ContributionTransaction.query.count(), AuditLog.query.count(),
                overall_awaiting_banking(), mf.available_balance())
        for q in ("", "?date_from=2026-01-01", "?voided=1&autoprint=1"):
            assert client.get("/mukululo-use/history" + q).status_code == 200
        assert snap == (MukululoDisbursement.query.count(), ContributionTransaction.query.count(), AuditLog.query.count(),
                        overall_awaiting_banking(), mf.available_balance())


class TestHistoricalOutflow:
    def test_the_2_3_million_appears_with_original_details_and_nothing_invented(self, client, db, admin_user, fund, historical):
        assert pooled_historical_issued_all_time() == HIST_TOTAL
        login(client, "admin1")
        html = text(client.get("/mukululo-use/history"))
        assert "20 Feb 2026" in html and "UGX 1,800,000" in html and "Synthetic land deposit" in html and "Synthetic ledger r.4" in html
        assert "09 Mar 2026" in html and "UGX 500,000" in html
        assert "Historical pre-bank cash (already deducted)" in html
        assert 'id="total-historical">UGX 2,300,000<' in html and 'id="total-recorded">UGX 0<' in html
        # the second movement had no description: it says so rather than inventing one
        assert html.count("Not recorded") >= 4
        assert "Unitemised" not in html and "original details not available" not in html   # fully itemised -> no gap row

    def test_no_second_deduction_and_no_transactions_created(self, client, db, admin_user, fund, historical):
        login(client, "admin1")
        awaiting, avail = overall_awaiting_banking(), mf.available_balance()
        txns = (MukululoDisbursement.query.count(), ContributionTransaction.query.count())
        client.get("/mukululo-use/history")
        client.get("/")
        assert overall_awaiting_banking() == awaiting and mf.available_balance() == avail
        assert pooled_historical_issued_all_time() == HIST_TOTAL
        assert (MukululoDisbursement.query.count(), ContributionTransaction.query.count()) == txns
        assert f"UGX {HIST_TOTAL:,}" in text(client.get("/"))                    # the dashboard line is unchanged

    def test_a_disbursement_linked_to_a_movement_shows_the_payment_once(self, client, db, admin_user, fund, historical):
        a, _ = historical
        row = mf.create_disbursement(date(2026, 12, 8), 800_000, "Part of the land deposit", admin_user, today=TODAY_FUND,
                                     sources=[mf.SourceSpec(MukululoSourceType.PREBANK_RECORDED, 800_000, cash_movement_id=a.id)],
                                     payment_method="CASH")
        db.session.commit()
        rows = dh.history()
        t = dh.totals(rows)
        assert t["recorded"] == 800_000 and t["historical"] == HIST_TOTAL - 800_000     # remainder only; sum == full movements
        assert t["all"] == HIST_TOTAL
        assert not [r for r in rows if r.kind == dh.KIND_UNITEMISED]                    # nothing left unexplained
        mf.void_disbursement(row, admin_user, "wrong link")
        db.session.commit()
        t = dh.totals(dh.history())
        assert t["recorded"] == 0 and t["historical"] == HIST_TOTAL

    def test_gap_row_when_only_monthly_totals_exist_has_no_invented_details(self, client, db, admin_user, fund):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=2, mukululo_total=3_000_000, friday_total=0, sunday_total=0,
                                                      historical_issued_allocated=HIST_TOTAL, locked=True, created_by_id=admin_user.id))
        db.session.commit()
        rows = dh.history()
        gap = [r for r in rows if r.kind == dh.KIND_UNITEMISED]
        assert len(gap) == 1 and gap[0].amount == HIST_TOTAL and gap[0].date is None
        assert gap[0].recipient == gap[0].payment_method == "Not recorded"
        assert dh.totals(rows)["historical"] == HIST_TOTAL
        assert not [r for r in dh.history(date(2026, 1, 1), date(2026, 12, 31)) if r.kind == dh.KIND_UNITEMISED]   # undated: not in a period
        login(client, "admin1")
        assert "original details not available" in text(client.get("/mukululo-use/history"))

    def test_returns_reduce_and_period_totals_group_by_month_and_year(self, db, admin_user, fund, historical):
        db.session.add(HistoricalCashMovement(movement_date=date(2026, 3, 20), movement_type=CashMovementType.RETURN, amount=100_000,
                                              created_by_id=admin_user.id))
        db.session.commit()
        rows = dh.history(date(2026, 1, 1), date(2026, 12, 31))
        assert dh.totals(rows)["historical"] == HIST_TOTAL - 100_000
        monthly = {k: tot for k, _, _, _, tot in dh.period_totals(rows, "month")}
        assert monthly == {(2026, 2): 1_800_000, (2026, 3): 400_000}
        assert dh.period_totals(rows, "year")[0][4] == HIST_TOTAL - 100_000
