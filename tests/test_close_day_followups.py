"""Close Day follow-ups (synthetic data only):

1. Money in a PERSONAL Mobile Money wallet is not secured, so it stays outstanding; only an authorised organisation
   account (registered by an Admin), the safe, the bank or an authorised disbursement accounts for money.
2. The Daily Reconciliation report uses the complete calculation (a fully reconciled day never reads SHORT).
3. Material changes to a closed day's entries are detected even when the total is unchanged.
4. An Admin-accepted difference is never shown as balanced; the difference and its history are preserved.
5. Today's unclosed collections are shown separately and never feed the overdue badge.
"""
import csv
import io
import re
from datetime import date, timedelta

import pytest

from app.models import (AuditLog, BankAccount, BankDeposit, CollectionSession, CollectionType, Contributor,
                        ContributionTransaction, FundType, MukululoSourceType)
from app.services import close_reconciliation as cr
from app.services import mukululo_fund as mf
from app.services.settings import set_setting
from app.utils import today_local
from tests.conftest import login
from tests.test_mukululo_fund import alice  # noqa: F401
from tests.test_close_day_reconciliation import D1, D2, LATER, MM_ACCOUNT, give, money_state, org_mm, reconcile  # noqa: F401

REPORT = "/reports/daily-reconciliation"


@pytest.fixture()
def ben(db, admin_user):
    c = Contributor(name="BEN TEST", name_normalized="BEN TEST", created_by_id=admin_user.id)
    db.session.add(c)
    db.session.commit()
    return c


def csv_rows(client, query=""):
    body = client.get(f"{REPORT}?format=csv&{query}").data.decode()
    return list(csv.reader(io.StringIO(body)))


def csv_row(client, day):
    rows = csv_rows(client, f"exact_date={day.isoformat()}")
    head = rows[0]
    return dict(zip(head, next(r for r in rows[1:] if r[0] == day.isoformat())))


def deposit(db, admin_user, amount, d=D2):
    acc = BankAccount.query.first() or BankAccount(name="Test Acct", fund_type=FundType.MUKULULO)
    db.session.add(acc)
    db.session.flush()
    db.session.add(BankDeposit(deposit_date=d, fund=FundType.MUKULULO, bank_account_id=acc.id, amount=amount,
                               created_by_id=admin_user.id))
    db.session.commit()


def section(html, start_marker, end_marker):
    start = html.index(start_marker)
    return html[start:html.index(end_marker, start)]


# ---------------------------------------------------------------------------------------------------------------
# 1. personal wallet vs organisation account
# ---------------------------------------------------------------------------------------------------------------

class TestPersonalWalletVersusOrganisationAccount:
    def test_a_personal_wallet_stays_outstanding(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        st = reconcile(db, admin_user, D1, 0, mobile=10_000)
        assert st.status == "SHORT" and st.pending and st.outstanding == 10_000 and st.personal == 10_000
        assert st.accounted == 0 and cr.pending_count(LATER) == 1
        s = cr.pending_summary(LATER)
        assert s["outstanding"] == 10_000 and s["personal"] == 10_000

    def test_part_in_the_safe_part_in_a_personal_wallet_is_partly_accounted_for(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        st = reconcile(db, admin_user, D1, 4_000, mobile=6_000)
        assert st.accounted == 4_000 and st.outstanding == 6_000 and st.label == "Partly accounted for"

    def test_the_wallet_money_is_only_accounted_for_once_it_is_secured(self, db, admin_user, alice, org_mm):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        reconcile(db, admin_user, D1, 0, mobile=10_000)
        assert cr.pending_count(LATER) == 1
        st = reconcile(db, admin_user, D1, 0, mobile=0, org=10_000)                # moved to the organisation account
        assert st.status == "RECONCILED" and st.mobile == 10_000 and st.personal == 0 and cr.pending_count(LATER) == 0

    def test_organisation_mobile_money_needs_a_registered_authorised_account(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        with pytest.raises(cr.ReconcileError) as exc:                              # nothing registered yet
            cr.save_reconciliation(D1, admin_user, "0", org_mobile_raw="10000", org_account="Anything")
        assert "No organisation Mobile Money account is registered" in str(exc.value)
        db.session.rollback()
        set_setting(cr.ORG_MM_ACCOUNTS_KEY, "Org MTN\nOrg Airtel")
        db.session.commit()
        for bad in (None, "", "Someone's own wallet"):
            with pytest.raises(cr.ReconcileError):
                cr.save_reconciliation(D1, admin_user, "0", org_mobile_raw="10000", org_account=bad)
            db.session.rollback()
        assert CollectionSession.query.count() == 0
        st = reconcile(db, admin_user, D1, 0, org=10_000, account="org airtel")   # case-insensitive match to the registry
        assert st.status == "RECONCILED"
        assert CollectionSession.query.one().mobile_money_org_account == "Org Airtel"

    def test_old_counted_wallet_money_no_longer_counts(self, db, admin_user, alice):
        """A close saved before this change that treated wallet money as accounted for is judged again."""
        give(db, admin_user, alice, D1, 10_000)
        db.session.add(CollectionSession(date=D1, mukululo_system_total=10_000, friday_system_total=0, sunday_system_total=0,
                                         physical_cash_counted=0, difference=-10_000, mobile_money_held=10_000,
                                         reconciled_expected=10_000, created_by_id=admin_user.id))
        db.session.commit()
        [d] = cr.pending_days(LATER)
        assert d.status == "SHORT" and d.outstanding == 10_000 and d.personal == 10_000

    def test_only_an_admin_manages_the_authorised_accounts_and_it_is_audited(self, client, db, admin_user, data_entry_user):
        login(client, "dataentry1")
        assert client.get("/admin/settings").status_code == 403
        client.get("/auth/logout")
        login(client, "admin1")
        r = client.post("/admin/settings", data={"org_name": "SPIDQAH", "go_live_date": "2026-09-18",
                        "org_mobile_money_accounts": "Org MTN \n\nOrg Airtel\norg mtn"}, follow_redirects=True)
        assert r.status_code == 200
        assert cr.authorised_mobile_accounts() == ["Org MTN", "Org Airtel"]          # trimmed, de-duplicated
        log = AuditLog.query.filter_by(entity_type="AppSetting").order_by(AuditLog.id.desc()).first()
        assert "Org Airtel" in log.after_json
        html = client.get("/admin/settings").data.decode()
        assert "Org MTN" in html and "Org Airtel" in html
        # a post that does not carry the field never blanks the list
        client.post("/admin/settings", data={"org_name": "SPIDQAH", "go_live_date": "2026-09-18"})
        assert cr.authorised_mobile_accounts() == ["Org MTN", "Org Airtel"]

    def test_close_page_offers_only_authorised_accounts_and_explains_the_personal_wallet(self, client, db, admin_user,
                                                                                         data_entry_user, alice):
        give(db, admin_user, alice, D1, 5_000)
        login(client, "dataentry1")
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert "No organisation Mobile Money account is registered" in html and 'name="mobile_money_org"' not in html
        assert "Ask an Admin" in html
        assert "Not counted." in html and "personal Mobile Money wallet" in html
        set_setting(cr.ORG_MM_ACCOUNTS_KEY, MM_ACCOUNT)
        db.session.commit()
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert 'name="mobile_money_org"' in html and f'<option value="{MM_ACCOUNT}"' in html
        client.get("/auth/logout")
        login(client, "admin1")
        set_setting(cr.ORG_MM_ACCOUNTS_KEY, "")
        db.session.commit()
        assert "/admin/settings" in client.get(f"/collections/session?date={D1.isoformat()}").data.decode()

    def test_saving_a_personal_wallet_through_the_page_warns_that_it_is_not_counted(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        login(client, "admin1")
        r = client.post(f"/collections/session?date={D1.isoformat()}", data={
            "physical_cash_counted": "0", "mobile_money_held": "10000", "reconciliation_date": D1.isoformat()},
            follow_redirects=True)
        assert b"still in a personal wallet" in r.data and b"not counted" in r.data.lower()
        assert cr.status_for(D1).pending

    def test_a_personal_wallet_creates_no_financial_record(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        before = money_state()
        reconcile(db, admin_user, D1, 0, mobile=10_000)
        assert money_state() == before


# ---------------------------------------------------------------------------------------------------------------
# 2. the Daily Reconciliation report
# ---------------------------------------------------------------------------------------------------------------

class TestDailyReconciliationReport:
    def full_day(self, db, admin_user, alice):
        """Collected 20,000: 5,000 cash, 6,000 organisation Mobile Money, 4,000 banked directly, 5,000 paid out."""
        give(db, admin_user, alice, D1, 20_000)
        give(db, admin_user, alice, date(2026, 10, 1), 50_000)
        deposit(db, admin_user, 4_000)
        mf.create_disbursement(D1, 5_000, "Fuel", admin_user, today=date(2026, 12, 8), payment_method="CASH",
                               sources=[mf.SourceSpec(MukululoSourceType.UNBANKED_CASH, 5_000)])
        db.session.commit()
        return reconcile(db, admin_user, D1, 5_000, org=6_000, banked=4_000, paid=5_000)

    def test_a_fully_reconciled_day_is_balanced_not_short(self, client, db, admin_user, alice, org_mm):
        assert self.full_day(db, admin_user, alice).status == "RECONCILED"
        login(client, "admin1")
        row = csv_row(client, D1)
        assert row["Status"] == "BALANCED" and row["Difference"] == "0"
        assert (row["Expected"], row["Physical Count"], row["Org Mobile Money"], row["Banked Directly"],
                row["Paid Out (Authorised)"], row["Accounted For"]) == ("20000", "5000", "6000", "4000", "5000", "20000")
        # the old cash-only figure on the Daily Close record itself is untouched
        assert CollectionSession.query.filter_by(date=D1).one().difference == -15_000
        html = client.get(f"{REPORT}?exact_date={D1.isoformat()}").data.decode()
        body = section(html, 'data-recon-date="2026-10-05"', "</div>\n  </div>")
        assert "Balanced" in body and "badge text-bg-danger" not in body
        counts = html.split('id="recon-counts"')[1]
        assert "Short days</div><div class=\"fw-semibold\">0<" in counts

    def test_personal_wallet_money_is_shown_separately_and_the_day_is_short(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000, "MOBILE_MONEY")
        reconcile(db, admin_user, D1, 0, mobile=10_000)
        login(client, "admin1")
        row = csv_row(client, D1)
        assert row["Status"] == "SHORT" and row["Difference"] == "-10000" and row["Accounted For"] == "0"
        assert row["Still In Personal Wallet (Not Counted)"] == "10000"
        html = client.get(f"{REPORT}?exact_date={D1.isoformat()}").data.decode()
        assert "In personal wallets (not counted)" in html and "UGX 10,000" in html

    def test_accepted_difference_is_labelled_and_stays_in_the_totals(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        cr.accept_variance(D1, admin_user, "Counting error confirmed with the treasurer")
        db.session.commit()
        login(client, "admin1")
        row = csv_row(client, D1)
        assert row["Status"] == "ACCEPTED" and row["Difference"] == "-1000"
        assert row["Accepted By"] and "treasurer" in row["Accepted Reason"]
        html = client.get(f"{REPORT}?exact_date={D1.isoformat()}").data.decode()
        assert "Accepted by Admin" in html and "Days accepted by Admin" in html
        counts = html.split('id="recon-counts"')[1]
        assert "UGX 1,000" in counts                                                  # still counted as a shortage
        assert "-UGX 1,000" in html.split('id="recon-flags"')[1]                      # and shown as the accepted difference
        grand = csv_rows(client, f"exact_date={D1.isoformat()}")[-1]
        assert grand[0] == "GRAND TOTAL" and grand[6] == "-1000"

    def test_a_changed_day_is_flagged_in_the_report(self, client, db, admin_user, alice, ben):
        t = give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 10_000)
        t.contributor_id = ben.id
        db.session.commit()
        login(client, "admin1")
        assert csv_row(client, D1)["Status"] == "CHANGED"
        assert "Changed after reconciling" in client.get(f"{REPORT}?exact_date={D1.isoformat()}").data.decode()

    def test_the_report_uses_live_figures_for_an_entry_added_after_the_close(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 10_000)
        give(db, admin_user, alice, D1, 2_000, t=CollectionType.FRIDAY)
        login(client, "admin1")
        row = csv_row(client, D1)
        assert row["Expected"] == "12000" and row["Friday"] == "2000"
        assert row["Difference"] == "-2000" and row["Status"] == "SHORT"

    def test_totals_cover_every_component_and_the_report_is_read_only(self, client, db, admin_user, alice, org_mm):
        self.full_day(db, admin_user, alice)
        login(client, "admin1")

        def state():
            return (money_state(), AuditLog.query.count(),
                    [(s.physical_cash_counted, s.mobile_money_org, s.banked_direct, s.paid_out, s.difference)
                     for s in CollectionSession.query.all()])

        before = state()
        rows = csv_rows(client, f"exact_date={D1.isoformat()}")
        assert rows[-1][11:16] == ["6000", "4000", "5000", "20000", "0"]
        for q in ("", "format=print", "format=csv"):
            assert client.get(f"{REPORT}?exact_date={D1.isoformat()}&{q}").status_code == 200
        assert before == state()
        printed = client.get(f"{REPORT}?exact_date={D1.isoformat()}&format=print").data.decode()
        assert "Total accounted for" in printed and "Accepted difference" in printed


# ---------------------------------------------------------------------------------------------------------------
# 3. material changes with an unchanged total
# ---------------------------------------------------------------------------------------------------------------

class TestMaterialChangesWithTheSameTotal:
    def edit(self, client, t, **over):
        data = {"contributor_name": t.contributor.name, "date": t.date.isoformat(), "collection_type": t.collection_type.value,
                "amount": str(t.amount), "note": t.note or "", "payment_method": t.payment_method or "", "reason": "Correction"}
        data.update(over)
        return client.post(f"/collections/transactions/{t.id}/edit", data=data)

    def reconciled_day(self, db, admin_user, alice):
        t = give(db, admin_user, alice, D1, 10_000, "CASH")
        assert reconcile(db, admin_user, D1, 10_000).status == "RECONCILED"
        assert cr.pending_count(LATER) == 0
        return t

    def test_a_different_contributor_with_the_same_amount(self, client, db, admin_user, alice, ben):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        assert self.edit(client, t, contributor_name=ben.name).status_code == 302
        [d] = cr.pending_days(LATER)
        assert d.status == "CHANGED" and d.changed and d.outstanding == 0 and d.date == D1
        assert cr.status_for(D1).pending

    def test_a_different_payment_method_with_the_same_amount(self, client, db, admin_user, alice):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        self.edit(client, t, payment_method="MOBILE_MONEY")
        assert [d.status for d in cr.pending_days(LATER)] == ["CHANGED"]

    def test_a_different_category_with_the_same_amount(self, client, db, admin_user, alice):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        self.edit(client, t, collection_type="FRIDAY")
        assert [d.status for d in cr.pending_days(LATER)] == ["CHANGED"]

    def test_a_replaced_transaction_with_the_same_amount_and_contributor(self, client, db, admin_user, alice):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        client.post(f"/collections/transactions/{t.id}/void", data={"reason": "Wrong entry", "confirm": "y"})
        give(db, admin_user, alice, D1, 10_000, "CASH")                            # re-entered identically: a NEW record
        [d] = cr.pending_days(LATER)
        assert d.status == "CHANGED" and d.total == 10_000 and d.outstanding == 0

    def test_moving_an_entry_to_another_date_flags_the_date_it_lands_on(self, client, db, admin_user, alice):
        t = self.reconciled_day(db, admin_user, alice)
        give(db, admin_user, alice, D2, 10_000)
        reconcile(db, admin_user, D2, 10_000)
        login(client, "admin1")
        self.edit(client, t, date=D2.isoformat())
        days = {d.date: d for d in cr.pending_days(LATER)}
        assert D2 in days and days[D2].total == 20_000

    def test_a_note_only_edit_is_not_a_material_change(self, client, db, admin_user, alice):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        self.edit(client, t, note="Receipt book page 4")
        assert cr.pending_count(LATER) == 0 and cr.status_for(D1).status == "RECONCILED"

    def test_reconciling_again_clears_the_change(self, client, db, admin_user, alice, ben):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        self.edit(client, t, contributor_name=ben.name)
        assert cr.pending_count(LATER) == 1
        assert reconcile(db, admin_user, D1, 10_000).status == "RECONCILED"
        assert cr.pending_count(LATER) == 0
        row = CollectionSession.query.filter_by(date=D1).one()
        assert row.reconciled_fingerprint == cr.fingerprint_for(D1)

    def test_the_dashboard_badge_includes_a_changed_day(self, client, db, admin_user, alice, ben):
        t = self.reconciled_day(db, admin_user, alice)
        login(client, "admin1")
        assert "close-badge" not in client.get("/").data.decode()
        self.edit(client, t, contributor_name=ben.name)
        assert re.search(r'id="close-badge"[^>]*>1<', client.get("/").data.decode())

    def test_a_close_saved_before_fingerprints_existed_is_not_falsely_flagged(self, db, admin_user, alice, ben):
        t = give(db, admin_user, alice, D1, 7_000)
        db.session.add(CollectionSession(date=D1, mukululo_system_total=7_000, friday_system_total=0, sunday_system_total=0,
                                         physical_cash_counted=7_000, difference=0, created_by_id=admin_user.id))
        db.session.commit()
        t.contributor_id = ben.id
        db.session.commit()
        assert cr.pending_count(LATER) == 0                                         # cannot be known; never invented
        give(db, admin_user, alice, D1, 1_000)
        assert cr.pending_count(LATER) == 1                                         # a changed total is still seen

    def test_detection_changes_no_financial_record(self, client, db, admin_user, alice, ben):
        self.reconciled_day(db, admin_user, alice)
        before = money_state()
        cr.pending_days(LATER), cr.pending_summary(LATER), cr.status_for(D1)
        assert money_state() == before and ContributionTransaction.query.count() == 1


# ---------------------------------------------------------------------------------------------------------------
# 4. accepted differences versus balanced closures
# ---------------------------------------------------------------------------------------------------------------

class TestAcceptedVersusBalanced:
    def accepted_day(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        cr.accept_variance(D1, admin_user, "Counting error confirmed with the treasurer")
        db.session.commit()

    def test_accepted_is_not_balanced_and_the_difference_is_preserved(self, db, admin_user, alice):
        self.accepted_day(db, admin_user, alice)
        st = cr.status_for(D1)
        assert st.status == "ACCEPTED" and st.accepted and not st.pending
        assert st.status != "RECONCILED" and st.label == "Difference accepted by Admin"
        assert st.outstanding == 1_000 and st.difference == -1_000 and st.accounted == 9_000
        row = CollectionSession.query.filter_by(date=D1).one()
        assert row.difference == -1_000 and row.variance_accepted_amount == -1_000
        assert row.variance_accepted_by_id == admin_user.id and row.variance_accepted_at is not None
        assert cr.pending_count(LATER) == 0                                         # no alarm, but ...
        [a] = cr.accepted_days()                                                    # ... never hidden
        assert a.date == D1 and a.difference == -1_000 and a.accepted_by

    def test_close_day_shows_the_accepted_difference_in_its_own_section_and_banner(self, client, db, admin_user, alice):
        self.accepted_day(db, admin_user, alice)
        give(db, admin_user, alice, D2, 5_000)
        reconcile(db, admin_user, D2, 5_000)                                        # a genuinely balanced day
        login(client, "admin1")
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        banner = section(html, 'id="day-status"', "</div>")
        assert 'data-status="ACCEPTED"' in banner and "not balanced" in banner and "UGX 1,000 short" in banner
        assert "treasurer" in banner
        assert "alert-secondary" in html[html.index('id="day-status"') - 60:html.index('id="day-status"')]
        card = html[html.index('id="accepted-card"'):]
        assert "Differences accepted by Admin" in card and "-UGX 1,000" in card and "treasurer" in card
        assert "not balanced" in card and "05 Oct 2026" in card
        html2 = client.get(f"/collections/session?date={D2.isoformat()}").data.decode()
        assert "alert-success" in html2[html2.index('id="day-status"') - 60:html2.index('id="day-status"')]
        assert 'data-status="RECONCILED"' in html2 and "Fully accounted for" in html2

    def test_acceptance_is_audited_and_its_history_survives_a_later_count(self, db, admin_user, alice):
        self.accepted_day(db, admin_user, alice)
        row = CollectionSession.query.filter_by(date=D1).one()
        logs = AuditLog.query.filter_by(entity_type="CollectionSession", entity_id=row.id).order_by(AuditLog.id).all()
        assert "Difference accepted" in logs[-1].reason and "treasurer" in logs[-1].reason
        assert '"variance_accepted_amount": -1000' in logs[-1].after_json
        reconcile(db, admin_user, D1, 9_500)                                         # a new count voids the acceptance ...
        db.session.refresh(row)
        assert row.variance_accepted_amount is None and row.variance_accepted_reason is None
        last = AuditLog.query.filter_by(entity_type="CollectionSession", entity_id=row.id).order_by(AuditLog.id.desc()).first()
        assert "treasurer" in last.before_json and '"variance_accepted_amount": -1000' in last.before_json   # ... but is kept
        assert cr.status_for(D1).status == "SHORT" and cr.pending_count(LATER) == 1

    def test_a_same_total_change_voids_the_acceptance_and_says_so(self, client, db, admin_user, alice, ben):
        t = give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        cr.accept_variance(D1, admin_user, "Counting error confirmed with the treasurer")
        t.contributor_id = ben.id
        db.session.commit()
        st = cr.status_for(D1)
        assert st.status == "SHORT" and st.acceptance_voided and st.pending
        login(client, "admin1")
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert "no longer applies" in html and "accepted-card" not in html

    def test_nothing_to_accept_on_a_balanced_day_and_a_changed_balanced_day_must_be_rechecked(self, db, admin_user, alice, ben):
        t = give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 10_000)
        with pytest.raises(cr.ReconcileError):
            cr.accept_variance(D1, admin_user, "There is nothing here")
        t.contributor_id = ben.id
        db.session.commit()
        with pytest.raises(cr.ReconcileError) as exc:
            cr.accept_variance(D1, admin_user, "Just make it go away")
        assert "check them" in str(exc.value) and cr.status_for(D1).status == "CHANGED"

    def test_accepting_through_the_page_records_who_and_when(self, client, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        login(client, "admin1")
        client.post(f"/collections/session?date={D1.isoformat()}", data={
            "action": "accept", "accept_reason": "Counting error confirmed", "reconciliation_date": D1.isoformat()})
        row = CollectionSession.query.filter_by(date=D1).one()
        assert row.variance_accepted_by_id == admin_user.id and row.variance_accepted_reason == "Counting error confirmed"
        html = client.get(f"/collections/session?date={D1.isoformat()}").data.decode()
        assert "Accepted by" in html

    def test_accepting_creates_no_financial_record(self, db, admin_user, alice):
        give(db, admin_user, alice, D1, 10_000)
        reconcile(db, admin_user, D1, 9_000)
        before = money_state()
        cr.accept_variance(D1, admin_user, "Counting error confirmed")
        db.session.commit()
        assert money_state() == before


# ---------------------------------------------------------------------------------------------------------------
# 5. today's unclosed collections
# ---------------------------------------------------------------------------------------------------------------

class TestTodaysCollections:
    def test_today_is_shown_separately_and_never_in_the_badge_or_pending_list(self, client, db, admin_user, alice):
        t = today_local()
        give(db, admin_user, alice, t, 4_000, "CASH")
        give(db, admin_user, alice, t, 1_000, "MOBILE_MONEY")
        give(db, admin_user, alice, D1, 3_000)
        login(client, "admin1")
        html = client.get("/collections/session").data.decode()
        today = section(html, 'id="today-card"', 'id="close-form-head"')
        assert "Today&rsquo;s collections" in today and 'id="today-total">UGX 5,000<' in today
        assert 'id="today-outstanding">UGX 5,000<' in today and "2 entries" in today and "Cash UGX 4,000" in today
        assert "Close today" in today and f"/collections/session?date={t.isoformat()}" in today
        table = section(html, 'id="pending-table"', "</table>")
        assert t.strftime("%d %b %Y") not in table and "05 Oct 2026" in table
        assert 'id="pending-outstanding">UGX 3,000<' in html                          # only the overdue date
        assert re.search(r'id="close-badge"[^>]*>1<', client.get("/").data.decode())  # D1 only: today is not overdue
        assert html.index("Pending Daily Closures") < html.index('id="today-card"') < html.index("Reconciliation date")

    def test_with_nothing_overdue_today_still_shows_and_the_badge_stays_hidden(self, client, db, admin_user, alice):
        give(db, admin_user, alice, today_local(), 4_000)
        login(client, "admin1")
        html = client.get("/collections/session").data.decode()
        assert "Pending Daily Closures" not in html and 'id="today-total">UGX 4,000<' in html
        assert "close-badge" not in client.get("/").data.decode()

    def test_no_collections_today_says_so(self, client, db, admin_user):
        login(client, "admin1")
        html = client.get("/collections/session").data.decode()
        assert 'id="today-none"' in html and "No collections recorded today yet." in html and "Close today" not in html

    def test_today_can_be_closed_early_and_shows_its_progress(self, client, db, admin_user, alice):
        t = today_local()
        give(db, admin_user, alice, t, 4_000)
        login(client, "admin1")
        client.post(f"/collections/session?date={t.isoformat()}", data={
            "physical_cash_counted": "1500", "reconciliation_date": t.isoformat()})
        html = client.get("/collections/session").data.decode()
        today = section(html, 'id="today-card"', 'id="close-form-head"')
        assert 'id="today-accounted">UGX 1,500<' in today and 'id="today-outstanding">UGX 2,500<' in today
        assert "Review today" in today
        assert "close-badge" not in client.get("/").data.decode()

    def test_an_unclosed_today_becomes_an_overdue_date_tomorrow(self, db, admin_user, alice):
        t = today_local()
        give(db, admin_user, alice, t, 4_000)
        assert cr.pending_count(t) == 0
        [d] = cr.pending_days(t + timedelta(days=1))
        assert d.date == t and d.outstanding == 4_000

    def test_the_kampala_day_decides_what_today_is(self, client, db, admin_user, alice, monkeypatch):
        import app.blueprints.collections.routes as routes
        give(db, admin_user, alice, D2, 6_000)
        monkeypatch.setattr(routes, "today_local", lambda: D2)
        monkeypatch.setattr(cr, "today_local", lambda: D2)
        login(client, "admin1")
        html = client.get("/collections/session").data.decode()
        today = section(html, 'id="today-card"', 'id="close-form-head"')
        assert 'id="today-total">UGX 6,000<' in today and "20 Oct 2026" in today
        assert "Pending Daily Closures" not in html                                  # D2 is "today", so it is not overdue yet

    def test_the_page_is_not_open_to_collectors(self, client, db, admin_user, collector_user, alice):
        login(client, "collector1")
        assert client.get("/collections/session").status_code == 403
