"""Close Day notifications and outstanding-collections reconciliation (synthetic data only).

Recording a contribution does not mean the money is secured: a date stays pending until it is fully accounted for.
The reconciliation notes are a control layer - they must never create or change a financial record.
"""
import re
from datetime import date, datetime

import pytest

from app.models import (AuditLog, BankAdjustment, BankAccount, BankDeposit, CollectionSession, CollectionType,
                        ContributionTransaction, FundType, HistoricalOfficialMonthlyTotal, MukululoDisbursement,
                        MukululoSourceType, TransactionStatus)
from app.services import close_reconciliation as cr
from app.services import mukululo_fund as mf
from app.services.settings import set_setting
from app.services.pooled_cash import overall_awaiting_banking
from app.utils import KAMPALA_TZ, today_local
from tests.conftest import login, make_user
from tests.test_mukululo_fund import alice  # noqa: F401

D1, D2, D3 = date(2026, 10, 5), date(2026, 10, 20), date(2026, 11, 12)
LATER = date(2027, 3, 1)


def give(db, user, who, d, amount, method=None, t=CollectionType.MUKULULO, backentry=False):
    row = ContributionTransaction(date=d, collection_type=t, contributor_id=who.id, amount=amount, payment_method=method,
                                  is_historical_backentry=backentry, created_by_id=user.id)
    db.session.add(row)
    db.session.commit()
    return row


MM_ACCOUNT = "Test Org MoMo"


@pytest.fixture()
def org_mm(db):
    """An Admin-registered, authorised organisation Mobile Money account."""
    set_setting(cr.ORG_MM_ACCOUNTS_KEY, MM_ACCOUNT)
    db.session.commit()
    return MM_ACCOUNT


def reconcile(db, user, day, cash, mobile=None, banked=None, paid=None, notes=None, org=None, account=MM_ACCOUNT):
    """``mobile`` = money still in a PERSONAL wallet (not counted); ``org`` = in an authorised organisation account."""
    row, st = cr.save_reconciliation(day, user, str(cash), None if mobile is None else str(mobile),
                                     None if banked is None else str(banked), None if paid is None else str(paid), notes,
                                     org_mobile_raw=None if org is None else str(org), org_account=account)
    db.session.commit()
    return st


def money_state():
    return (ContributionTransaction.query.count(), BankDeposit.query.count(), BankAdjustment.query.count(),
            MukululoDisbursement.query.count(), overall_awaiting_banking(),
            sorted((t.id, t.amount, t.status.value) for t in ContributionTransaction.query.all()))


class TestPendingDates:
    def test_multiple_dates_oldest_first_with_combined_amount(self, db, admin_user, alice):
        give(db, admin_user, alice, D2, 5_000)
        give(db, admin_user, alice, D1, 3_000)
        give(db, admin_user, alice, D3, 2_000)
        days = cr.pending_days(LATER)
        assert [d.date for d in days] == [D1, D2, D3]
        s = cr.pending_summary(LATER)
        assert s["count"] == 3 and s["outstanding"] == 10_000 and s["total"] == 10_000

    def test_several_entries_on_one_date_count_as_one_date(self, db, admin_user, alice):
        for amt in (1_000, 2_000, 3_000):
            give(db, admin_user, alice, D1, amt, t=CollectionType.FRIDAY if amt == 2_000 else CollectionType.MUKULULO)
        [d] = cr.pending_days(LATER)
        assert (d.entries, d.total, d.outstanding, d.status) == (3, 6_000, 6_000, "NOT_CLOSED")
        assert cr.pending_count(LATER) == 1

    def test_methods_shown_per_date_and_unstated_is_not_guessed(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 4_000, "MOBILE_MONEY")
        give(db, admin_user, alice, D1, 1_000, "CASH")
        give(db, admin_user, alice, D1, 500)
        [d] = cr.pending_days(LATER)
        assert d.methods == [("Cash", 1_000, 1), ("Mobile money", 4_000, 1), ("Not stated", 500, 1)]

    def test_today_and_future_are_not_pending_yet_but_yesterday_is(self, db, admin_user, alice):
        t = today_local()
        give(db, admin_user, alice, t, 1_000)
        assert cr.pending_count() == 0
        assert cr.pending_count(date(t.year + 1, 1, 1)) == 1

    def test_pre_go_live_and_historical_entries_are_never_pending(self, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 3, 1), 9_000, backentry=True)
        give(db, admin_user, alice, date(2026, 9, 17), 9_000)                      # the day before go-live
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=3, mukululo_total=5_000_000, friday_total=0,
                                                      sunday_total=0, locked=True, created_by_id=admin_user.id))
        db.session.commit()
        assert cr.pending_count(LATER) == 0

    def test_voided_entries_do_not_count(self, db, admin_user, alice):
        t = give(db, admin_user, alice, D1, 2_000)
        t.status = TransactionStatus.VOID
        db.session.commit()
        assert cr.pending_count(LATER) == 0

    def test_a_new_day_month_or_year_never_clears_a_pending_date(self, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 12, 30), 1_000)
        give(db, admin_user, alice, date(2027, 1, 4), 2_000)
        for today in (date(2026, 12, 31), date(2027, 1, 5), date(2027, 6, 1), date(2028, 2, 2)):
            days = cr.pending_days(today)
            assert [d.date for d in days if d.date < today] == [d.date for d in days]
            assert date(2026, 12, 30) in [d.date for d in days]
        assert [d.date for d in cr.pending_days(date(2028, 2, 2))] == [date(2026, 12, 30), date(2027, 1, 4)]


class TestReconciling:
    def test_mobile_money_recorded_but_not_secured_stays_pending(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        st = reconcile(db, admin_user, D1, 0)                                    # admin checked the safe: nothing there
        assert st.status == "SHORT" and st.outstanding == 10_000 and st.pending
        assert cr.pending_count(LATER) == 1

    def test_partial_then_complete_reconciliation(self, db, admin_user, alice, org_mm):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        st = reconcile(db, admin_user, D1, 3_000)
        assert st.pending and st.outstanding == 7_000 and st.label == "Partly accounted for"
        st = reconcile(db, admin_user, D1, 3_000, org=7_000)                    # verified the rest is in the organisation account
        assert st.status == "RECONCILED" and not st.pending and cr.pending_count(LATER) == 0
        row = CollectionSession.query.filter_by(date=D1).one()
        assert row.reconciled_at is not None and row.reconciled_by_id == admin_user.id and row.date == D1   # two separate dates
        assert row.reconciled_at.date() != D1

    def test_withdrawing_the_money_and_counting_it_completes_the_date(self, db, admin_user, alice, org_mm):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        reconcile(db, admin_user, D1, 0, org=10_000)
        assert cr.pending_count(LATER) == 0
        st = reconcile(db, admin_user, D1, 10_000, org=0)                       # later withdrawn and put in the safe
        assert st.status == "RECONCILED" and cr.pending_count(LATER) == 0

    def test_a_partial_save_keeps_the_date_and_the_combined_outstanding_falls(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        give(db, admin_user, alice, D2, 6_000)
        reconcile(db, admin_user, D1, 4_000)
        s = cr.pending_summary(LATER)
        assert s["count"] == 2 and s["outstanding"] == 12_000
        reconcile(db, admin_user, D2, 6_000)
        s = cr.pending_summary(LATER)
        assert s["count"] == 1 and s["outstanding"] == 6_000 and s["days"][0].date == D1

    def test_nothing_is_assumed_a_close_needs_an_explicit_count(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        login(client, "admin1")
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert 'name="physical_cash_counted"' in html and 'value="10000"' not in html and 'value="10,000"' not in html
        resp = client.post(f"/collections/session?date={D1.isoformat()}", data={"physical_cash_counted": "",
                           "reconciliation_date": D1.isoformat()})
        assert CollectionSession.query.count() == 0 and resp.status_code == 200

    def test_late_added_entry_on_a_reconciled_date_flags_it_again(self, db, admin_user, alice, org_mm):
        give(db, admin_user, alice, D1, 10_000)
        assert reconcile(db, admin_user, D1, 10_000).status == "RECONCILED"
        assert cr.pending_count(LATER) == 0
        give(db, admin_user, alice, D1, 2_500, "MOBILE_MONEY")                  # added later, snapshot not refreshed
        [d] = cr.pending_days(LATER)
        assert d.changed and d.status == "SHORT" and d.outstanding == 2_500
        assert reconcile(db, admin_user, D1, 10_000, org=2_500).status == "RECONCILED"
        assert cr.pending_count(LATER) == 0

    def test_a_voided_entry_on_a_reconciled_date_shows_extra_counted(self, client, db, admin_user, alice):
        t1 = give(db, admin_user, alice, D1, 10_000)
        give(db, admin_user, alice, D1, 5_000)
        reconcile(db, admin_user, D1, 15_000)
        login(client, "admin1")
        client.post(f"/collections/transactions/{t1.id}/void", data={"reason": "Wrong person", "confirm": "y"})
        [d] = cr.pending_days(LATER)
        assert d.status == "OVER" and d.extra == 10_000 and d.pending

    def test_reconciling_creates_no_financial_record_and_no_duplicates(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        before = money_state()
        reconcile(db, admin_user, D1, 4_000, mobile=6_000)
        reconcile(db, admin_user, D1, 4_000, mobile=6_000)                      # saving twice changes nothing financial
        assert money_state() == before
        assert CollectionSession.query.filter_by(date=D1).count() == 1

    def test_every_save_is_audited(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 4_000)
        reconcile(db, admin_user, D1, 10_000)
        row = CollectionSession.query.filter_by(date=D1).one()
        logs = AuditLog.query.filter_by(entity_type="CollectionSession", entity_id=row.id).order_by(AuditLog.id).all()
        assert len(logs) == 2 and '"physical_cash_counted": 4000' in logs[0].after_json and '"physical_cash_counted": 10000' in logs[1].after_json


class TestProductionStyleData:
    def test_existing_closes_are_judged_retrospectively(self, db, admin_user, alice):
        # closes saved before this feature: no reconciled_expected, no new fields
        give(db, admin_user, alice, D1, 7_000)
        give(db, admin_user, alice, D2, 8_000)
        give(db, admin_user, alice, D3, 4_000)
        for d, total, physical in ((D1, 7_000, 7_000), (D2, 8_000, 6_500)):
            db.session.add(CollectionSession(date=d, mukululo_system_total=total, friday_system_total=0, sunday_system_total=0,
                                             physical_cash_counted=physical, difference=physical - total, created_by_id=admin_user.id))
        db.session.commit()
        days = {d.date: d for d in cr.pending_days(LATER)}
        assert D1 not in days                                                   # balanced close: fine, never nagged
        assert days[D2].status == "SHORT" and days[D2].outstanding == 1_500     # short close: detected retroactively
        assert days[D3].status == "NOT_CLOSED"                                  # never closed at all

    def test_old_balanced_close_with_later_added_entries_is_detected(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 7_000)
        db.session.add(CollectionSession(date=D1, mukululo_system_total=7_000, friday_system_total=0, sunday_system_total=0,
                                         physical_cash_counted=7_000, difference=0, created_by_id=admin_user.id))
        db.session.commit()
        assert cr.pending_count(LATER) == 0
        give(db, admin_user, alice, D1, 1_000, "MOBILE_MONEY")
        [d] = cr.pending_days(LATER)
        assert d.changed and d.outstanding == 1_000

    def test_the_existing_daily_reconciliation_report_figures_are_unchanged(self, client, db, admin_user, alice):
        from app.services.daily_reconciliation import daily_reconciliation_rows
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 4_000, mobile=6_000)
        [row] = daily_reconciliation_rows(D1, D1)
        assert (row["expected"], row["physical"], row["difference"], row["status"]) == (10_000, 4_000, -6_000, "SHORT")


class TestBackingAndDuplicates:
    def test_banked_and_paid_out_need_recorded_backing_and_cannot_be_claimed_twice(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        give(db, admin_user, alice, D2, 10_000)
        for kw in ({"banked": 4_000}, {"paid": 4_000}):
            with pytest.raises(cr.ReconcileError):
                cr.save_reconciliation(D1, admin_user, "0", None, str(kw.get("banked", "")) or None, str(kw.get("paid", "")) or None)
            db.session.rollback()
        acc = BankAccount(name="Test Acct", fund_type=FundType.MUKULULO)
        db.session.add(acc)
        db.session.flush()
        db.session.add(BankDeposit(deposit_date=D2, fund=FundType.MUKULULO, bank_account_id=acc.id, amount=6_000, created_by_id=admin_user.id))
        db.session.commit()
        assert reconcile(db, admin_user, D1, 6_000, banked=4_000).status == "RECONCILED"
        with pytest.raises(cr.ReconcileError) as exc:                           # only 2,000 of the deposit is left to claim
            cr.save_reconciliation(D2, admin_user, "4000", None, "4000", None)
        assert "2,000" in str(exc.value)
        db.session.rollback()
        assert reconcile(db, admin_user, D2, 8_000, banked=2_000).status == "RECONCILED"

    def test_authorised_disbursement_before_closure_is_accounted_via_its_record(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        give(db, admin_user, alice, date(2026, 10, 1), 50_000)                  # collected money to spend from
        mf.create_disbursement(D1, 3_000, "Fuel", admin_user, today=date(2026, 12, 8), payment_method="CASH",
                               sources=[mf.SourceSpec(MukululoSourceType.UNBANKED_CASH, 3_000)])
        db.session.commit()
        before = money_state()
        assert reconcile(db, admin_user, D1, 7_000, paid=3_000).status == "RECONCILED"
        assert money_state() == before                                          # the disbursement is not deducted again
        with pytest.raises(cr.ReconcileError):                                   # the same payment cannot cover a second day
            give(db, admin_user, alice, D2, 4_000)
            cr.save_reconciliation(D2, admin_user, "1000", None, None, "3000")
        db.session.rollback()

    def test_negative_or_bad_amounts_are_refused(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 1_000)
        for bad in ("-5", "abc", "1.5"):
            with pytest.raises(cr.ReconcileError):
                cr.save_reconciliation(D1, admin_user, bad)
            db.session.rollback()


class TestAcceptedDifference:
    def test_admin_can_accept_with_a_reason_and_a_later_change_voids_it(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        with pytest.raises(cr.ReconcileError):
            cr.accept_variance(D1, admin_user, "ok")                            # reason too short
        cr.accept_variance(D1, admin_user, "Counting error confirmed with the treasurer")
        db.session.commit()
        st = cr.status_for(D1)
        assert st.status == "ACCEPTED" and not st.pending and "treasurer" in st.accepted_reason
        assert cr.pending_count(LATER) == 0
        assert CollectionSession.query.filter_by(date=D1).one().difference == -1_000           # still visible on record
        give(db, admin_user, alice, D1, 500)                                    # a later entry brings it back
        assert cr.pending_count(LATER) == 1

    def test_accept_needs_a_saved_close_and_is_admin_only_in_the_ui(self, client, db, admin_user, data_entry_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        with pytest.raises(cr.ReconcileError):
            cr.accept_variance(D1, admin_user, "A fine reason here")
        reconcile(db, admin_user, D1, 9_000)
        login(client, "dataentry1")
        client.post(f"/collections/session?date={D1.isoformat()}", data={"action": "accept", "accept_reason": "Because I say so",
                    "reconciliation_date": D1.isoformat()})
        assert cr.status_for(D1).pending
        assert "accept-form" not in client.get(f"/collections/session?date={D1.isoformat()}").data.decode()


class TestDashboardAndPage:
    def badge(self, client):
        m = re.search(r'id="close-badge"[^>]*>(\d+)<', client.get("/").data.decode())
        return int(m.group(1)) if m else 0

    def test_badge_counts_distinct_dates_and_hides_at_zero(self, client, db, admin_user, alice):
        login(client, "admin1")
        assert "close-badge" not in client.get("/").data.decode()
        give(db, admin_user, alice, D1, 1_000)
        give(db, admin_user, alice, D1, 2_000)
        give(db, admin_user, alice, D2, 3_000)
        assert self.badge(client) == 2
        html = client.get("/").data.decode()
        bar = html[html.index("Collect</a>") - 200:html.index("close-badge")]
        assert bar.index("Collect") < bar.index("Disburse") < bar.index("Close day")

    def test_badge_updates_after_reconciliation_and_not_on_partial(self, client, db, admin_user, alice, org_mm):
        login(client, "admin1")
        give(db, admin_user, alice, D1, 10_000)
        give(db, admin_user, alice, D2, 5_000)
        assert self.badge(client) == 2
        client.post(f"/collections/session?date={D1.isoformat()}", data={"physical_cash_counted": "4000", "reconciliation_date": D1.isoformat()})
        assert self.badge(client) == 2                                          # partial: still outstanding
        client.post(f"/collections/session?date={D1.isoformat()}", data={"physical_cash_counted": "4000", "mobile_money_org": "6000",
                    "mobile_money_org_account": MM_ACCOUNT, "reconciliation_date": D1.isoformat()})
        assert self.badge(client) == 1

    def test_badge_survives_a_new_day_and_is_for_admin_and_data_entry_only(self, client, db, admin_user, data_entry_user, collector_user, alice, monkeypatch):
        give(db, admin_user, alice, D1, 1_000)
        login(client, "admin1")
        assert self.badge(client) == 1
        import app.blueprints.main.routes as main_routes
        monkeypatch.setattr(main_routes, "today_local", lambda: date(2028, 1, 1))
        assert self.badge(client) == 1
        client.get("/auth/logout")
        login(client, "dataentry1")
        assert self.badge(client) == 1
        client.get("/auth/logout")
        login(client, "collector1")
        assert "close-badge" not in client.get("/").data.decode()

    def test_close_day_lists_pending_above_the_form_oldest_first_with_reconcile_links(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D2, 5_000, "MOBILE_MONEY")
        give(db, admin_user, alice, D1, 3_000, "CASH")
        login(client, "admin1")
        html = client.get("/collections/session").data.decode()
        assert html.index("Pending Daily Closures") < html.index("Reconciliation date")
        table = html[html.index('id="pending-table"'):html.index("</table>")]
        assert table.index("05 Oct 2026") < table.index("20 Oct 2026")
        assert f"/collections/session?date={D1.isoformat()}" in table and "Reconcile" in table
        assert "Mobile money: UGX 5,000" in table and 'id="pending-outstanding">UGX 8,000<' in html

    def test_reconcile_opens_that_date_with_names_amounts_and_methods(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 5_000, "MOBILE_MONEY")
        login(client, "admin1")
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert 'value="2026-10-05"' in html and "Collections on 05 Oct 2026" in html
        entries = html[html.index('id="day-entries"'):]
        assert "ALICE TEST" in entries and "UGX 5,000" in entries and "Mobile money" in entries
        assert "Not fully accounted for" in html or "Not closed yet" in html

    def test_save_reports_whether_the_date_is_now_resolved(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 5_000)
        login(client, "admin1")
        r = client.post(f"/collections/session?date={D1.isoformat()}", data={"physical_cash_counted": "2000", "reconciliation_date": D1.isoformat()},
                        follow_redirects=True)
        assert b"Still to account for" in r.data and b"3,000" in r.data
        r = client.post(f"/collections/session?date={D1.isoformat()}", data={"physical_cash_counted": "5000", "reconciliation_date": D1.isoformat()},
                        follow_redirects=True)
        assert b"fully accounted for" in r.data and b"Pending Daily Closures" not in r.data

    def test_no_pending_section_when_nothing_is_outstanding(self, client, db, admin_user):
        login(client, "admin1")
        assert "Pending Daily Closures" not in client.get("/collections/session").data.decode()


class TestPaymentMethodAndTime:
    def test_collect_stores_and_validates_the_payment_method(self, client, db, admin_user, alice):
        login(client, "admin1")
        ok = client.post("/collections/api/save-entry", json={"date": D1.isoformat(), "collection_type": "MUKULULO",
                         "contributor_id": alice.id, "amount": "5000", "payment_method": "MOBILE_MONEY"})
        assert ok.status_code == 200
        assert ContributionTransaction.query.one().payment_method == "MOBILE_MONEY"
        bad = client.post("/collections/api/save-entry", json={"date": D1.isoformat(), "collection_type": "MUKULULO",
                          "contributor_id": alice.id, "amount": "5000", "payment_method": "BARTER"})
        assert bad.status_code == 400 and ContributionTransaction.query.count() == 1
        none = client.post("/collections/api/save-entry", json={"date": D1.isoformat(), "collection_type": "MUKULULO",
                           "contributor_id": alice.id, "amount": "100"})
        assert none.status_code == 200 and ContributionTransaction.query.order_by(ContributionTransaction.id.desc()).first().payment_method is None
        assert 'id="payment-method"' in client.get("/collections/entry").data.decode()

    def test_edit_can_change_the_method_without_touching_amounts(self, client, db, admin_user, alice):
        t = give(db, admin_user, alice, D1, 5_000)
        login(client, "admin1")
        r = client.post(f"/collections/transactions/{t.id}/edit", data={"contributor_name": alice.name, "date": D1.isoformat(),
                        "collection_type": "MUKULULO", "amount": "5000", "note": "", "payment_method": "CASH", "reason": "Method added"})
        assert r.status_code == 302
        db.session.refresh(t)
        assert (t.payment_method, t.amount) == ("CASH", 5_000)

    def test_dates_use_the_kampala_timezone(self):
        assert today_local() == datetime.now(KAMPALA_TZ).date()

    def test_contributor_totals_are_unchanged_by_reconciliation(self, db, admin_user, alice):
        from app.services.totals import contributor_detail_total
        give(db, admin_user, alice, D1, 5_000)
        a = contributor_detail_total([CollectionType.MUKULULO], date(2026, 1, 1), date(2026, 12, 31), alice.id)
        reconcile(db, admin_user, D1, 5_000)
        assert contributor_detail_total([CollectionType.MUKULULO], date(2026, 1, 1), date(2026, 12, 31), alice.id) == a == 5_000
