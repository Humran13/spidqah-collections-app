"""Mukululo Use / Disbursement: fund ledger separate from contributions.

Synthetic data only. Go-live (conftest) = 2026-09-18, so Oct/Nov/Dec 2026
collections are live transactions; Jan 2026 is a locked historical month.
"""
import io
import re
from datetime import date

import pytest
from pypdf import PdfReader

from app.models import (
    AuditLog,
    BankReconciliation,
    CollectionType,
    ContributionTransaction,
    Contributor,
    HistoricalBookEntry,
    HistoricalOfficialMonthlyTotal,
    MukululoDisbursement,
    MukululoDisbursementAllocation,
    MukululoSourceType,
    TransactionStatus,
)
from app.services import historical_book as hb
from app.services import mukululo_fund as mf
from app.services.mukululo_statement import build_statement_for
from tests.conftest import login
from tests.test_historical_book import TODAY, fingerprint as base_fingerprint, raw

TODAY_FUND = date(2026, 12, 8)
Y = (date(2026, 1, 1), date(2026, 12, 31))


@pytest.fixture()
def alice(db, admin_user):
    c = Contributor(name="ALICE TEST", name_normalized="ALICE TEST", created_by_id=admin_user.id)
    db.session.add(c)
    db.session.commit()
    return c


def give(db, admin_user, who, d, amount, t=CollectionType.MUKULULO, status=TransactionStatus.ACTIVE):
    row = ContributionTransaction(date=d, collection_type=t, contributor_id=who.id, amount=amount,
                                  created_by_id=admin_user.id, status=status)
    db.session.add(row)
    db.session.commit()
    return row


@pytest.fixture()
def fund(db, admin_user, alice):
    """The brief's example: Oct 700,000 / Nov 500,000 / Dec 300,000 collected."""
    give(db, admin_user, alice, date(2026, 10, 3), 700_000)
    give(db, admin_user, alice, date(2026, 11, 7), 500_000)
    give(db, admin_user, alice, date(2026, 12, 5), 300_000)
    return alice


def use(db, user, d, amount, purpose="Land payment", **kw):
    """Record a use. Allocation tests do not care about the payment source,
    so default to paying it from unbanked cash (the common case)."""
    kw.setdefault("sources", [mf.SourceSpec(MukululoSourceType.UNBANKED_CASH, amount)])
    row = mf.create_disbursement(d, amount, purpose, user, today=TODAY_FUND, **kw)
    db.session.commit()
    return row


def sig(d, amount, specs=None):
    """The signature the Add Use preview would hand back for these inputs."""
    specs = specs or [mf.SourceSpec(MukululoSourceType.UNBANKED_CASH, amount)]
    return mf.combined_signature(mf.plan_allocation(d, amount), mf.plan_sources(d, amount, specs))


def alloc(row):
    return [(a.source_year, a.source_month, a.amount) for a in row.allocations]


def fingerprint(client):
    """Accounting fingerprint minus the dashboard page (which is *meant* to show the new Used/Available lines)."""
    fp = base_fingerprint(client)
    fp.pop("dash", None)
    from app.models import BankAccount
    from app.services.banking import estimated_balance
    fp["est_balance"] = {a.id: estimated_balance(a) for a in BankAccount.query.all()}
    fp["recon_rows"] = [(r.id, r.estimated_balance_snapshot, r.difference) for r in BankReconciliation.query.all()]
    fp["close_page"] = re.sub(r'name="csrf-token" content="[^"]*"', "", client.get("/collections/session").data.decode()) \
        if client.get("/collections/session").status_code == 200 else None
    fp["bank_recon_report"] = re.sub(r'content="[^"]*"', "", client.get("/reports/bank-reconciliation").data.decode())
    return fp


# --- 4-8, 13, 24: the allocation algorithm ---------------------------------------------------------------------------------------

class TestAllocation:
    def test_brief_example_spans_three_months_in_order(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000)
        assert alloc(row) == [(2026, 12, 300_000), (2026, 11, 500_000), (2026, 10, 200_000)]
        assert sum(a for _, _, a in alloc(row)) == row.amount            # 13: exactly the amount
        assert mf.available_balance() == 500_000
        avail_oct = 700_000 - mf.allocated_by_month()[(2026, 10)]
        assert avail_oct == 500_000                                       # "Remaining October balance"

    def test_current_month_is_used_first(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 200_000)
        assert alloc(row) == [(2026, 12, 200_000)]

    def test_earlier_months_are_used_backward_in_order(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 550_000)
        assert alloc(row) == [(2026, 12, 300_000), (2026, 11, 250_000)]

    def test_later_use_continues_from_what_is_left(self, db, admin_user, fund):
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        second = use(db, admin_user, date(2026, 12, 8), 400_000)
        assert alloc(second) == [(2026, 10, 400_000)]                     # Dec/Nov are spent; Oct has 500k left

    def test_future_months_are_never_allocated(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 11, 20), 800_000)
        assert alloc(row) == [(2026, 11, 500_000), (2026, 10, 300_000)]
        assert all((y, m) <= (2026, 11) for y, m, _ in alloc(row))

    def test_future_collections_are_not_spendable(self, db, admin_user, fund):
        # Dec's 300,000 exists in the system, but on 20 Nov it was not yet collected.
        with pytest.raises(mf.DisbursementError) as e:
            use(db, admin_user, date(2026, 11, 20), 1_300_000)
        assert "Available Mukululo is UGX 1,200,000. You cannot disburse UGX 1,300,000." in str(e.value)
        assert MukululoDisbursement.query.count() == 0

    def test_money_collected_later_in_the_same_month_is_not_spendable(self, db, admin_user, fund):
        # Dec collection is dated 5 Dec; a 3 Dec use cannot touch it.
        with pytest.raises(mf.DisbursementError):
            use(db, admin_user, date(2026, 12, 3), 1_300_000)
        row = use(db, admin_user, date(2026, 12, 3), 1_200_000)
        assert alloc(row) == [(2026, 11, 500_000), (2026, 10, 700_000)]

    def test_a_future_dated_use_is_rejected(self, db, admin_user, fund):
        with pytest.raises(mf.DisbursementError):
            mf.create_disbursement(date(2026, 12, 9), 1000, "x", admin_user, today=TODAY_FUND)

    def test_voided_and_uncollected_money_is_not_available(self, db, admin_user, alice, fund):
        give(db, admin_user, alice, date(2026, 12, 6), 999_999, status=TransactionStatus.VOID)
        assert mf.available_balance() == 1_500_000

    def test_historical_month_can_fund_a_use(self, db, admin_user, fund):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=2_000_000, locked=True,
                                                      created_by_id=admin_user.id))
        db.session.commit()
        row = use(db, admin_user, date(2026, 1, 20), 900_000)
        assert alloc(row) == [(2026, 1, 900_000)]
        assert mf.available_balance() == 1_500_000 + 2_000_000 - 900_000

    def test_preview_equals_saved_allocation(self, db, admin_user, fund):
        plan = mf.plan_allocation(date(2026, 12, 8), 1_000_000)
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000, expected_signature=sig(date(2026, 12, 8), 1_000_000))
        assert [(l.year, l.month, l.amount) for l in plan.lines] == alloc(row)

    def test_stale_preview_is_refused(self, db, admin_user, fund):
        stale = sig(date(2026, 12, 8), 1_000_000)
        use(db, admin_user, date(2026, 12, 8), 100_000)                    # balances move after the preview
        with pytest.raises(mf.DisbursementError) as e:
            use(db, admin_user, date(2026, 12, 8), 1_000_000, expected_signature=stale)
        assert "Balances changed" in str(e.value)
        assert MukululoDisbursement.query.count() == 1


# --- 9-12: blocking, never negative, gross vs available ------------------------------------------------------------------

class TestBalances:
    def test_exceeding_available_is_blocked_with_clear_message(self, db, admin_user, fund):
        with pytest.raises(mf.DisbursementError) as e:
            use(db, admin_user, date(2026, 12, 8), 1_600_000)
        assert str(e.value) == "Available Mukululo is UGX 1,500,000. You cannot disburse UGX 1,600,000."
        assert MukululoDisbursement.query.count() == 0 and MukululoDisbursementAllocation.query.count() == 0
        assert AuditLog.query.filter_by(entity_type="MukululoDisbursement").count() == 0

    def test_balance_never_goes_negative(self, db, admin_user, fund):
        for amount in (400_000, 600_000, 500_000):
            use(db, admin_user, date(2026, 12, 8), amount)
        assert mf.available_balance() == 0
        with pytest.raises(mf.DisbursementError):
            use(db, admin_user, date(2026, 12, 8), 1)
        collected = mf.collected_by_month()
        assert all(collected[k] - v >= 0 for k, v in mf.allocated_by_month().items())
        assert mf.available_balance() >= 0

    def test_nothing_collected_means_nothing_spendable(self, db, admin_user):
        with pytest.raises(mf.DisbursementError) as e:
            use(db, admin_user, date(2026, 12, 8), 1000)
        assert "Available Mukululo is UGX 0" in str(e.value)

    def test_amount_must_be_positive_whole(self, db, admin_user, fund):
        for bad in (0, -5):
            with pytest.raises(mf.DisbursementError):
                use(db, admin_user, date(2026, 12, 8), bad)

    def test_gross_is_unchanged_and_available_decreases(self, db, admin_user, fund):
        gross_before, by_month_before = mf.gross_collected(), mf.collected_by_month()
        s0 = mf.summary()
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        s1 = mf.summary()
        assert mf.gross_collected() == gross_before == 1_500_000 and mf.collected_by_month() == by_month_before
        assert (s0["used"], s1["used"]) == (0, 1_000_000)
        assert (s0["available"], s1["available"]) == (1_500_000, 500_000)

    def test_over_allocation_after_a_later_correction_is_surfaced_and_blocks_new_use(self, db, admin_user, alice, fund):
        use(db, admin_user, date(2026, 12, 8), 1_500_000)
        t = ContributionTransaction.query.filter_by(amount=300_000).one()
        t.status = TransactionStatus.VOID
        db.session.commit()
        assert mf.over_allocated_months() == [(2026, 12, 300_000, 0)]
        with pytest.raises(mf.DisbursementError):
            use(db, admin_user, date(2026, 12, 8), 1)


# --- 1-3, 14-19, 26: what a use must NEVER touch ------------------------------------------------------------------------------

class TestSeparationFromContributions:
    def test_no_contribution_is_created_or_changed(self, db, admin_user, fund):
        before = [(t.id, t.date, t.amount, t.status, t.contributor_id) for t in ContributionTransaction.query.order_by(ContributionTransaction.id)]
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000)
        assert [(t.id, t.date, t.amount, t.status, t.contributor_id)
                for t in ContributionTransaction.query.order_by(ContributionTransaction.id)] == before
        mf.void_disbursement(row, admin_user, "entered in error")
        db.session.commit()
        assert [(t.id, t.date, t.amount, t.status, t.contributor_id)
                for t in ContributionTransaction.query.order_by(ContributionTransaction.id)] == before   # 21

    def test_contributor_agm_total_and_count_unchanged(self, db, admin_user, fund, alice):
        st0 = build_statement_for(alice, *Y)
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        st1 = build_statement_for(alice, *Y)
        assert (st0.total, st0.count) == (st1.total, st1.count) == (1_500_000, 3)
        assert [(l.date, l.amount) for l in st0.lines] == [(l.date, l.amount) for l in st1.lines]

    def test_agm_html_and_pdf_stay_contribution_only(self, client, db, admin_user, fund, alice):
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        login(client, "admin1")
        html = client.get(f"/reports/mukululo-statement/{alice.id}?year=2026").data.decode()
        assert "1,500,000" in html and "500,000" in html
        assert "Land payment" not in html and "Available Mukululo" not in html
        for url in (f"/reports/mukululo-statement/{alice.id}/pdf?year=2026", "/reports/agm-statements/pdf?year=2026"):
            resp = client.get(url)
            text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(resp.data)).pages)
            assert "1,500,000" in text and "Land payment" not in text and "Available" not in text

    def test_historical_book_attribution_unchanged(self, db, admin_user, fund, alice):
        b = hb.create_batch("book", None, admin_user)
        e = hb.add_single_entry(b, raw(d="2026-01-04", name="A. SAMPLE", amount="12000"), admin_user, today=TODAY)
        hb.match_entry(e, alice, admin_user, remember=False)
        hb.finalize_batch(b, admin_user, acknowledged=True)
        db.session.commit()
        snap = lambda: [(x.id, x.contributor_id, x.amount, x.excluded, x.collection_date) for x in HistoricalBookEntry.query.all()]
        before, total_before = snap(), build_statement_for(alice, *Y).total
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        assert snap() == before and build_statement_for(alice, *Y).total == total_before == 1_512_000

    def test_historical_official_totals_unchanged(self, db, admin_user, fund):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=2_000_000, friday_total=7,
                                                      sunday_total=8, historical_issued_allocated=123, locked=True,
                                                      created_by_id=admin_user.id))
        db.session.commit()
        snap = lambda: [(r.year, r.month, r.mukululo_total, r.friday_total, r.sunday_total,
                         r.historical_issued_allocated, r.locked) for r in HistoricalOfficialMonthlyTotal.query.all()]
        before = snap()
        row = use(db, admin_user, date(2026, 1, 20), 900_000)
        mf.void_disbursement(row, admin_user, "undo")
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        db.session.commit()
        assert snap() == before

    def test_banking_daily_close_and_reconciliations_unchanged(self, client, db, admin_user, fund):
        login(client, "admin1")
        before = fingerprint(client)
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000)
        mid = fingerprint(client)
        mf.void_disbursement(row, admin_user, "undo")
        db.session.commit()
        after = fingerprint(client)
        # Paid from unbanked cash, so cash awaiting banking (and only that) moves; see test_mukululo_sources.py.
        cash_keys = ("awaiting", "pooled_awaiting", "awaiting_rpt")
        assert mid["awaiting"]["MUKULULO"] == before["awaiting"]["MUKULULO"] - 1_000_000
        strip = lambda fp: {k: v for k, v in fp.items() if k not in cash_keys}
        assert strip(mid) == strip(before)          # close, reconciliations, deposits, totals: untouched
        assert after == before                      # a void restores everything, awaiting included
        assert before["awaiting"]["MUKULULO"] == 1_500_000

    def test_viewing_pages_writes_nothing(self, client, db, admin_user, fund):
        use(db, admin_user, date(2026, 12, 8), 100_000)
        login(client, "admin1")
        before, audit = fingerprint(client), AuditLog.query.count()
        for url in ("/mukululo-use/", "/mukululo-use/new", "/mukululo-use/monthly?year=2026", "/mukululo-use/1", "/"):
            assert client.get(url).status_code == 200, url
        assert fingerprint(client) == before and AuditLog.query.count() == audit


# --- 20-22: void / audit -----------------------------------------------------------------------------------------------------------

class TestVoidAndAudit:
    def test_void_restores_balances_and_keeps_the_record(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000)
        assert mf.available_balance() == 500_000
        mf.void_disbursement(row, admin_user, "wrong payee")
        db.session.commit()
        assert mf.available_balance() == 1_500_000 and mf.allocated_by_month() == {}
        kept = db.session.get(MukululoDisbursement, row.id)
        assert kept.status == TransactionStatus.VOID and kept.voided_by_id == admin_user.id
        assert kept.voided_at is not None and kept.void_reason == "wrong payee" and len(kept.allocations) == 3
        # released money is spendable again, in the same order
        again = use(db, admin_user, date(2026, 12, 8), 1_000_000)
        assert alloc(again) == [(2026, 12, 300_000), (2026, 11, 500_000), (2026, 10, 200_000)]

    def test_void_needs_a_reason_and_works_once(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1000)
        with pytest.raises(mf.DisbursementError):
            mf.void_disbursement(row, admin_user, "  ")
        mf.void_disbursement(row, admin_user, "dup")
        with pytest.raises(mf.DisbursementError):
            mf.void_disbursement(row, admin_user, "dup again")

    def test_audit_records_creation_edit_and_reversal(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1_000_000, recipient="Seller", reference="REC-1")
        mf.update_details(row, admin_user, "Land - plot 4", "Seller", "REC-1", None)
        mf.void_disbursement(row, admin_user, "reversal test")
        db.session.commit()
        logs = AuditLog.query.filter_by(entity_type="MukululoDisbursement", entity_id=row.id).order_by(AuditLog.id).all()
        assert [l.action.value for l in logs] == ["CREATE", "EDIT", "VOID"]
        assert all(l.user_id == admin_user.id and l.timestamp for l in logs)
        assert '"amount": 1000000' in logs[0].after_json and "2026-10" in logs[0].after_json      # allocation recorded
        assert "Land payment" in logs[1].before_json and "Land - plot 4" in logs[1].after_json
        assert logs[2].reason == "reversal test" and '"status": "ACTIVE"' in logs[2].before_json

    def test_only_descriptive_fields_are_editable_and_voided_cannot_be_edited(self, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1000)
        mf.update_details(row, admin_user, "New", None, None, None)
        assert (row.amount, row.use_date, alloc(row)) == (1000, date(2026, 12, 8), [(2026, 12, 1000)])
        mf.void_disbursement(row, admin_user, "x")
        with pytest.raises(mf.DisbursementError):
            mf.update_details(row, admin_user, "Again", None, None, None)


# --- monthly reporting + dashboard ----------------------------------------------------------------------------------------------

class TestReportingAndDashboard:
    def test_monthly_report_keeps_use_month_and_funding_months_apart(self, db, admin_user, fund):
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        rows = {r["month"]: r for r in mf.monthly_report(2026)}
        assert (rows[10]["opening"], rows[10]["collected"], rows[10]["used"], rows[10]["closing"]) == (0, 700_000, 0, 700_000)
        assert (rows[11]["opening"], rows[11]["collected"], rows[11]["used"], rows[11]["closing"]) == (700_000, 500_000, 0, 1_200_000)
        assert (rows[12]["opening"], rows[12]["collected"], rows[12]["used"], rows[12]["closing"]) == (1_200_000, 300_000, 1_000_000, 500_000)
        assert (rows[10]["funded"], rows[11]["funded"], rows[12]["funded"]) == (200_000, 500_000, 300_000)   # 'Nov' is not rewritten as a Dec use
        assert rows[12]["closing"] == mf.available_balance()

    def test_monthly_report_carries_opening_across_years(self, db, admin_user, fund):
        use(db, admin_user, date(2026, 12, 8), 100_000)
        rows = mf.monthly_report(2027)
        assert rows[0]["opening"] == 1_400_000 and rows[11]["closing"] == 1_400_000

    def test_dashboard_shows_available_without_redefining_collected(self, client, db, admin_user, fund):
        use(db, admin_user, date(2026, 12, 8), 1_000_000)
        login(client, "admin1")
        html = client.get("/?year=2026&month=12").data.decode()
        assert "Available Mukululo" in html and "UGX 500,000" in html          # 1,500,000 - 1,000,000
        mukululo_card = html[html.index('stat-label">Mukululo<'):]
        assert "UGX 300,000" in mukululo_card[:600]                              # still December's gross collected
        assert "Used (all time)" in html and "UGX 1,000,000" in html

    def test_dashboard_hides_fund_lines_from_collector(self, client, db, collector_user, fund):
        login(client, "collector1")
        assert "Available Mukululo" not in client.get("/").data.decode()


# --- 23: permissions ------------------------------------------------------------------------------------------------------------------

class TestPermissions:
    def post_use(self, client, d="2026-12-08", amount="1000", action="save", sig=""):
        return client.post("/mukululo-use/new", data={"use_date": d, "amount": amount, "purpose": "Land payment", "payment_method": "CASH",
                                                      "paid_from": "UNBANKED", "action": action, "plan_signature": sig})

    def test_collector_has_no_access(self, client, db, collector_user, fund):
        login(client, "collector1")
        for url in ("/mukululo-use/", "/mukululo-use/new", "/mukululo-use/monthly"):
            assert client.get(url).status_code == 403
        assert self.post_use(client).status_code == 403
        assert MukululoDisbursement.query.count() == 0

    def test_viewer_is_read_only(self, client, db, admin_user, viewer_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1000)
        login(client, "viewer1")
        for url in ("/mukululo-use/", "/mukululo-use/monthly", f"/mukululo-use/{row.id}"):
            assert client.get(url).status_code == 200
        assert client.get("/mukululo-use/new").status_code == 403
        assert self.post_use(client).status_code == 403
        assert client.post(f"/mukululo-use/{row.id}/void", data={"reason": "x"}).status_code == 403
        assert client.post(f"/mukululo-use/{row.id}/edit", data={"purpose": "x"}).status_code == 403
        detail = client.get(f"/mukululo-use/{row.id}").data.decode()
        assert "Void" not in detail.replace("Voided", "") and "Edit details" not in detail

    def test_data_entry_can_create_but_not_void_or_edit(self, client, db, admin_user, data_entry_user, fund):
        login(client, "dataentry1")
        assert client.get("/mukululo-use/new").status_code == 200
        resp = self.post_use(client, action="preview")
        assert resp.status_code == 200 and b"Review before confirming" in resp.data
        sig = re.search(r'name="plan_signature" value="([0-9a-f]+)"', resp.data.decode()).group(1)
        assert self.post_use(client, sig=sig).status_code == 302
        row = MukululoDisbursement.query.one()
        assert row.created_by_id == data_entry_user.id
        assert client.post(f"/mukululo-use/{row.id}/void", data={"reason": "x"}).status_code == 403
        assert client.post(f"/mukululo-use/{row.id}/edit", data={"purpose": "x"}).status_code == 403
        assert db.session.get(MukululoDisbursement, row.id).status == TransactionStatus.ACTIVE

    def test_anonymous_is_refused(self, client, fund):
        assert client.get("/mukululo-use/").status_code in (302, 401)
        assert client.post("/mukululo-use/new", data={}).status_code in (302, 401)

    def test_admin_can_void_and_edit(self, client, db, admin_user, fund):
        row = use(db, admin_user, date(2026, 12, 8), 1000)
        login(client, "admin1")
        assert client.post(f"/mukululo-use/{row.id}/edit", data={"purpose": "Edited"}).status_code == 302
        assert client.post(f"/mukululo-use/{row.id}/void", data={"reason": "mistake"}).status_code == 302
        db.session.expire_all()
        assert row.purpose == "Edited" and row.status == TransactionStatus.VOID


# --- browser-flow level (HTTP) ------------------------------------------------------------------------------------------------------

class TestFlow:
    def test_preview_then_confirm_saves_exactly_the_previewed_allocation(self, client, db, admin_user, fund):
        login(client, "admin1")
        data = {"use_date": "2026-12-08", "amount": "1,000,000", "purpose": "Land payment", "payment_method": "CASH", "recipient": "Seller",
                "reference": "R1", "note": "", "paid_from": "UNBANKED", "action": "preview"}
        html = client.post("/mukululo-use/new", data=data).data.decode()
        assert "Review before confirming" in html and "December 2026" in html and "UGX 500,000" in html
        assert "Remaining available after use" in html
        assert MukululoDisbursement.query.count() == 0                      # preview saves nothing
        data.update(action="save", plan_signature=re.search(r'name="plan_signature" value="([0-9a-f]+)"', html).group(1))
        assert client.post("/mukululo-use/new", data=data).status_code == 302
        row = MukululoDisbursement.query.one()
        assert alloc(row) == [(2026, 12, 300_000), (2026, 11, 500_000), (2026, 10, 200_000)]
        page = client.get(f"/mukululo-use/{row.id}").data.decode()
        assert "Fund allocation" in page and "Payment source" in page and "October 2026" in page and "Audit trail" in page

    def test_insufficient_balance_blocks_save_in_the_ui(self, client, db, admin_user, fund):
        login(client, "admin1")
        resp = client.post("/mukululo-use/new", data={"use_date": "2026-12-08", "amount": "1,600,000", "purpose": "Land", "payment_method": "CASH",
                                                      "paid_from": "UNBANKED", "action": "save", "plan_signature": "x"})
        text = resp.data.decode()
        assert "Available Mukululo is UGX 1,500,000. You cannot disburse UGX 1,600,000." in text
        assert "Confirm disbursement" not in text and MukululoDisbursement.query.count() == 0

    def test_stale_confirmation_is_rejected_and_reshown(self, client, db, admin_user, fund):
        login(client, "admin1")
        data = {"use_date": "2026-12-08", "amount": "1,000,000", "purpose": "Land", "payment_method": "CASH", "paid_from": "UNBANKED", "action": "save", "plan_signature": "stale"}
        resp = client.post("/mukululo-use/new", data=data)
        assert resp.status_code == 200 and b"Balances changed" in resp.data and b"Confirm disbursement" in resp.data
        assert MukululoDisbursement.query.count() == 0

    def test_future_date_and_bad_amount_rejected(self, client, db, admin_user, fund):
        login(client, "admin1")
        for d, a in (("2999-01-01", "1000"), ("2026-12-08", "12.5"), ("2026-12-08", "0"), ("not-a-date", "1000")):
            resp = client.post("/mukululo-use/new", data={"use_date": d, "amount": a, "purpose": "x", "action": "save"})
            assert resp.status_code == 200 and MukululoDisbursement.query.count() == 0

    def test_nav_links_exist(self, client, db, admin_user):
        login(client, "admin1")
        assert "/mukululo-use/" in client.get("/banking/").data.decode()
        assert "/mukululo-use/" in client.get("/reports/").data.decode()
