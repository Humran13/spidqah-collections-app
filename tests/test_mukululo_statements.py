"""Mukululo contributor statements (single + AGM batch), targets, PDF, print.

Synthetic data only.
"""
import io
import re
from datetime import date, datetime

import pytest
from pypdf import PdfReader

from app.models import (
    AuditLog,
    CollectionType,
    ContributionTransaction,
    Contributor,
    ContributorAnnualMukululoTarget,
    HistoricalBookEntry,
    TransactionStatus,
    BookBatchStatus,
    HistoricalOfficialMonthlyTotal,
)
from app.services import historical_book as hb
from app.services.mukululo_statement import build_statements, build_statement_for, statement_period
from tests.conftest import login
from tests.test_historical_book import TODAY, add, fingerprint, raw

Y_START, Y_END = date(2026, 1, 1), date(2026, 12, 31)


@pytest.fixture()
def people(db, admin_user):
    out = {}
    for key, name in (("zed", "ZED SAMPLE"), ("alice", "ALICE TEST"), ("bob", "BOB & SONS"), ("idle", "IDLE PERSON")):
        c = Contributor(name=name, name_normalized=Contributor.normalize(name), created_by_id=admin_user.id)
        db.session.add(c)
        out[key] = c
    db.session.commit()
    return out


def txn(db, admin_user, who, d, amount, t=CollectionType.MUKULULO, status=TransactionStatus.ACTIVE, **kw):
    row = ContributionTransaction(date=d, collection_type=t, contributor_id=who.id, amount=amount,
                                  created_by_id=admin_user.id, status=status, **kw)
    db.session.add(row)
    db.session.commit()
    return row


def finalized_book(db, admin_user, who, items, name="Book batch"):
    """items: (date_str, type, amount) -> matched entries in a FINALIZED batch."""
    b = hb.create_batch(name, None, admin_user)
    for i, (d, t, amt) in enumerate(items):
        e = hb.add_single_entry(b, raw(row=str(i + 1), d=d, t=t, name=f"LBL {who.id} {i}", amount=str(amt),
                                       page=f"{name}-P"), admin_user, today=TODAY)
        hb.match_entry(e, who, admin_user, remember=False)
    hb.finalize_batch(b, admin_user, acknowledged=True)
    db.session.commit()
    return b


def lines(stmt):
    return [(l.date, l.amount, l.source) for l in stmt.lines]


# --- 21-28: what a statement contains -----------------------------------------------------------------------------

class TestStatementContents:
    def test_includes_confirmed_historical_mukululo(self, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "MUKULULO", 10000)])
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert lines(st) == [(date(2026, 1, 4), 10000, "Historical book")] and st.total == 10000

    def test_includes_live_mukululo(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert lines(st) == [(date(2026, 10, 3), 5000, "Live entry")]

    def test_combines_both_chronologically(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        finalized_book(db, admin_user, people["alice"], [("2026-03-01", "MUKULULO", 2000), ("2026-01-04", "MUKULULO", 1000)])
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert [l.date for l in st.lines] == [date(2026, 1, 4), date(2026, 3, 1), date(2026, 10, 3)]
        assert st.total == 8000 and st.count == 3
        assert st.first_date == date(2026, 1, 4) and st.latest_date == date(2026, 10, 3)

    def test_book_entry_on_or_after_go_live_never_counts_even_if_force_finalized(self, db, admin_user, people):
        b = hb.create_batch("force", None, admin_user)
        e = hb.add_single_entry(b, raw(d="2026-10-05", name="X"), admin_user, today=TODAY)
        hb.match_entry(e, people["alice"], admin_user, remember=False)
        b.status = BookBatchStatus.FINALIZED          # bypass the guard on purpose
        txn(db, admin_user, people["alice"], date(2026, 10, 5), 10000)
        db.session.commit()
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert st.total == 10000 and [l.source for l in st.lines] == ["Live entry"]

    def test_excludes_friday_and_sunday_everywhere(self, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "FRIDAY", 111), ("2026-01-05", "SUNDAY", 222),
                                                         ("2026-01-06", "MUKULULO", 1000)])
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 333, t=CollectionType.FRIDAY)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 444, t=CollectionType.SUNDAY)
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert st.total == 1000 and st.count == 1

    def test_excludes_unmatched_historical_detail(self, db, admin_user, people):
        b = hb.create_batch("um", None, admin_user)
        hb.add_single_entry(b, raw(d="2026-01-04", name="NOBODY"), admin_user, today=TODAY)
        keep = hb.add_single_entry(b, raw(row="2", d="2026-01-05", name="SOMEBODY"), admin_user, today=TODAY)
        hb.match_entry(keep, people["alice"], admin_user, remember=False)
        hb.finalize_batch(b, admin_user, acknowledged=True)
        db.session.commit()
        stmts = build_statements(Y_START, Y_END)
        assert [s.contributor.name for s in stmts] == ["ALICE TEST"] and stmts[0].total == 10000

    def test_excludes_unfinalized_historical_detail(self, db, admin_user, people):
        b = hb.create_batch("draft", None, admin_user)
        e = hb.add_single_entry(b, raw(d="2026-01-04"), admin_user, today=TODAY)
        hb.match_entry(e, people["alice"], admin_user, remember=False)
        db.session.commit()
        assert build_statements(Y_START, Y_END) == []
        # and a reopened batch drops out again
        hb.finalize_batch(b, admin_user, acknowledged=True)
        db.session.commit()
        assert build_statement_for(people["alice"], Y_START, Y_END).total == 10000
        hb.reopen_batch(b, "fixing something", admin_user)
        db.session.commit()
        assert build_statement_for(people["alice"], Y_START, Y_END).total == 0

    def test_excludes_excluded_book_entries(self, db, admin_user, people):
        b = hb.create_batch("ex", None, admin_user)
        e1 = hb.add_single_entry(b, raw(d="2026-01-04", name="A"), admin_user, today=TODAY)
        e2 = hb.add_single_entry(b, raw(row="2", d="2026-01-05", name="B"), admin_user, today=TODAY)
        hb.match_entry(e1, people["alice"], admin_user, remember=False)
        hb.match_entry(e2, people["alice"], admin_user, remember=False)
        hb.set_excluded(e2, True, "repeated page", admin_user)
        hb.finalize_batch(b, admin_user, acknowledged=True)
        db.session.commit()
        assert build_statement_for(people["alice"], Y_START, Y_END).total == 10000

    def test_excludes_voided_live_transactions(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 9999, status=TransactionStatus.VOID)
        assert build_statement_for(people["alice"], Y_START, Y_END).total == 5000

    def test_reported_date_is_only_shown_when_genuinely_known(self, db, admin_user, people):
        b = hb.create_batch("rd", None, admin_user)
        e1 = hb.add_single_entry(b, raw(d="2026-01-04", name="A"), admin_user, today=TODAY)
        e2 = hb.add_single_entry(b, raw(row="2", d="2026-01-11", name="B", reported_date="2026-01-18"), admin_user, today=TODAY)
        for e in (e1, e2):
            hb.match_entry(e, people["alice"], admin_user, remember=False)
        hb.finalize_batch(b, admin_user, acknowledged=True)
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        st = build_statement_for(people["alice"], Y_START, Y_END)
        entered = {l.date: l.entered_on for l in st.lines}
        assert entered[date(2026, 1, 4)] is None                   # NOT the import date
        assert entered[date(2026, 1, 11)] == date(2026, 1, 18)
        assert entered[date(2026, 10, 3)] is not None              # live: the entry timestamp

    def test_period_filters_year_range_exact(self, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2025-12-30", "MUKULULO", 1000), ("2026-01-04", "MUKULULO", 2000)])
        assert build_statement_for(people["alice"], date(2026, 1, 1), date(2026, 12, 31)).total == 2000
        assert build_statement_for(people["alice"], date(2025, 1, 1), date(2025, 12, 31)).total == 1000
        assert build_statement_for(people["alice"], date(2025, 12, 1), date(2026, 1, 31)).total == 3000
        assert build_statement_for(people["alice"], date(2026, 1, 4), date(2026, 1, 4)).total == 2000

    def test_statement_period_defaults_and_is_not_hard_coded(self):
        s, e, args = statement_period({}, today=date(2027, 3, 3))
        assert (s, e) == (date(2027, 1, 1), date(2027, 12, 31))
        s, e, _ = statement_period({"year": "2025"}, today=date(2027, 3, 3))
        assert (s, e) == (date(2025, 1, 1), date(2025, 12, 31))
        s, e, _ = statement_period({"date_from": "2026-02-01", "date_to": "2026-05-09", "year": "2020"})
        assert (s, e) == (date(2026, 2, 1), date(2026, 5, 9))
        s, e, _ = statement_period({"exact_date": "2026-07-07", "date_from": "2026-02-01"})
        assert s == e == date(2026, 7, 7)


# --- Strict cutover rule ----------------------------------------------------------------------------------------------------------
# PRE-go-live: only finalized matched book entries. ON/AFTER go-live: active Mukululo transactions.
# (conftest go-live = 2026-09-18)

class TestStrictCutoverSource:
    def test_pre_go_live_transaction_is_excluded(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 1, 4), 10000, is_historical_backentry=True)
        txn(db, admin_user, people["alice"], date(2026, 9, 17), 3000)            # ordinary, last day before go-live
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert st.lines == [] and st.total == 0
        assert build_statements(Y_START, Y_END) == []                              # AGM batch agrees

    def test_finalized_matched_pre_go_live_book_entry_is_included(self, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-09-17", "MUKULULO", 7000)])
        assert lines(build_statement_for(people["alice"], Y_START, Y_END)) == [(date(2026, 9, 17), 7000, "Historical book")]

    def test_post_go_live_active_transaction_is_included_and_go_live_day_counts(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 9, 18), 1500)
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 99, status=TransactionStatus.VOID)
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert lines(st) == [(date(2026, 9, 18), 1500, "Live entry"), (date(2026, 10, 3), 5000, "Live entry")]

    def test_identical_back_entry_and_book_line_never_double_count_without_dedup(self, db, admin_user, people):
        # Same contributor/date/amount in both layers: the back-entry is simply never read.
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "MUKULULO", 10000)])
        txn(db, admin_user, people["alice"], date(2026, 1, 4), 10000, is_historical_backentry=True)
        txn(db, admin_user, people["alice"], date(2026, 2, 1), 4000, is_historical_backentry=True)   # no book twin
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert lines(st) == [(date(2026, 1, 4), 10000, "Historical book")]

    def test_friday_and_sunday_stay_excluded_on_both_sides_of_cutover(self, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "FRIDAY", 111), ("2026-01-05", "SUNDAY", 222)])
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 333, t=CollectionType.FRIDAY)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 444, t=CollectionType.SUNDAY)
        assert build_statement_for(people["alice"], Y_START, Y_END).total == 0

    def test_back_entry_rows_are_not_touched_and_official_totals_unchanged(self, client, db, admin_user, people):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=500, locked=True,
                                                      created_by_id=admin_user.id))
        db.session.commit()
        t = txn(db, admin_user, people["alice"], date(2026, 1, 4), 10000, is_historical_backentry=True)
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        login(client, "admin1")
        before = fingerprint(client)
        rows_before = [(r.id, r.date, r.amount, r.status, r.is_historical_backentry)
                       for r in ContributionTransaction.query.order_by(ContributionTransaction.id)]
        for url in (f"/reports/mukululo-statement/{people['alice'].id}?year=2026",
                    f"/reports/mukululo-statement/{people['alice'].id}/pdf?year=2026",
                    "/reports/agm-statements?year=2026&show=1", "/reports/agm-statements/pdf?year=2026"):
            assert client.get(url).status_code == 200, url
        assert fingerprint(client) == before
        assert [(r.id, r.date, r.amount, r.status, r.is_historical_backentry)
                for r in ContributionTransaction.query.order_by(ContributionTransaction.id)] == rows_before
        assert db.session.get(ContributionTransaction, t.id).status == TransactionStatus.ACTIVE
        assert HistoricalOfficialMonthlyTotal.query.one().mukululo_total == 500

    def test_individual_and_batch_pdf_and_html_use_the_same_strict_rule(self, client, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "MUKULULO", 11111)])
        txn(db, admin_user, people["alice"], date(2026, 2, 1), 22222, is_historical_backentry=True)   # must not appear
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 33333)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 55555, t=CollectionType.FRIDAY)       # must not appear
        login(client, "admin1")
        one = "\n".join(pdf_pages(client.get(f"/reports/mukululo-statement/{people['alice'].id}/pdf?year=2026")))
        batch = "\n".join(pdf_pages(client.get("/reports/agm-statements/pdf?year=2026")))
        html = client.get(f"/reports/mukululo-statement/{people['alice'].id}?year=2026").data.decode()
        for text in (one, batch, html):
            assert "11,111" in text and "33,333" in text and "44,444" in text      # 11,111 + 33,333 total
            assert "22,222" not in text and "55,555" not in text and "66,666" not in text


# --- 29-31: optional annual target -------------------------------------------------------------------------------------------

class TestAnnualTarget:
    def _sheet(self, client, who, qs="year=2026"):
        html = client.get(f"/reports/mukululo-statement/{who.id}?{qs}").data.decode()
        return html[html.index('<section class="statement-sheet"'):html.index("</section>")]

    def test_no_target_hides_the_block_completely(self, client, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        login(client, "admin1")
        sheet = self._sheet(client, people["alice"])
        for word in ("Annual target", "Remaining", "Progress", "behind", "UGX 0 target"):
            assert word not in sheet

    def test_target_is_displayed_correctly(self, client, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 250_000)
        login(client, "admin1")
        resp = client.post(f"/contributors/{people['alice'].id}/target",
                           data={"year": 2026, "amount": "1,000,000", "note": "declared at AGM"})
        assert resp.status_code == 302
        sheet = self._sheet(client, people["alice"])
        assert "Annual target 2026" in sheet and "UGX 1,000,000" in sheet and "UGX 750,000" in sheet and "25%" in sheet
        st = build_statement_for(people["alice"], Y_START, Y_END)
        assert st.target["remaining"] == 750_000 and st.target["percent"] == 25

    def test_target_year_must_match_and_partial_cross_year_hides_it(self, client, db, admin_user, people):
        db.session.add(ContributorAnnualMukululoTarget(contributor_id=people["alice"].id, year=2026, amount=100,
                                                       created_by_id=admin_user.id))
        db.session.commit()
        assert build_statement_for(people["alice"], date(2025, 6, 1), date(2026, 6, 1)).target is None
        assert build_statement_for(people["alice"], date(2025, 1, 1), date(2025, 12, 31)).target is None
        assert build_statement_for(people["alice"], date(2026, 2, 1), date(2026, 3, 1)).target is not None

    def test_exceeded_target_never_shows_negative_remaining(self, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        db.session.add(ContributorAnnualMukululoTarget(contributor_id=people["alice"].id, year=2026, amount=1000,
                                                       created_by_id=admin_user.id))
        db.session.commit()
        t = build_statement_for(people["alice"], Y_START, Y_END).target
        assert t["remaining"] == 0 and t["percent"] == 500

    def test_target_has_zero_accounting_effect_and_is_audited(self, client, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        login(client, "admin1")
        before = fingerprint(client)
        client.post(f"/contributors/{people['alice'].id}/target", data={"year": 2026, "amount": "50000"})
        client.post(f"/contributors/{people['alice'].id}/target", data={"year": 2026, "amount": "60000"})
        client.get("/")                      # consume the "saved" flash so page text is comparable
        assert fingerprint(client) == before
        t = ContributorAnnualMukululoTarget.query.one()
        assert t.amount == 60000
        logs = AuditLog.query.filter_by(entity_type="ContributorAnnualMukululoTarget").all()
        assert len(logs) == 2
        client.post(f"/contributors/{people['alice'].id}/target/2026/remove")
        client.get("/")
        assert ContributorAnnualMukululoTarget.query.count() == 0
        assert fingerprint(client) == before

    def test_target_validation_and_permissions(self, client, db, admin_user, viewer_user, people):
        login(client, "viewer1")
        assert client.post(f"/contributors/{people['alice'].id}/target", data={"year": 2026, "amount": "5"}).status_code == 403
        client.get("/auth/logout")
        login(client, "admin1")
        client.post(f"/contributors/{people['alice'].id}/target", data={"year": 2026, "amount": "12.5"})
        client.post(f"/contributors/{people['alice'].id}/target", data={"year": 2026, "amount": "-4"})
        assert ContributorAnnualMukululoTarget.query.count() == 0


# --- 32-36: PDF + batch ----------------------------------------------------------------------------------------------------------

def pdf_pages(resp):
    assert resp.status_code == 200 and resp.mimetype == "application/pdf"
    assert resp.data.startswith(b"%PDF")
    return [p.extract_text() for p in PdfReader(io.BytesIO(resp.data)).pages]


class TestPdfAndBatch:
    @pytest.fixture()
    def data(self, db, admin_user, people):
        txn(db, admin_user, people["zed"], date(2026, 10, 3), 4000)
        txn(db, admin_user, people["alice"], date(2026, 10, 4), 5000)
        for i in range(70):                      # forces >1 page for BOB
            txn(db, admin_user, people["bob"], date(2026, 10, 1 + i % 28), 1000 + i)
        txn(db, admin_user, people["alice"], date(2026, 10, 5), 777, t=CollectionType.FRIDAY)
        return people

    def test_individual_pdf_renders(self, client, admin_user, data):
        login(client, "admin1")
        pages = pdf_pages(client.get(f"/reports/mukululo-statement/{data['alice'].id}/pdf?year=2026"))
        text = "\n".join(pages)
        assert len(pages) == 1
        assert "MUKULULO CONTRIBUTOR STATEMENT" in text and "ALICE TEST" in text and "UGX 5,000" in text
        assert "TOTAL MUKULULO" in text and "Page 1 of 1" in text
        assert "777" not in text                          # Friday excluded

    def test_batch_pdf_is_one_document_each_contributor_on_new_page(self, client, admin_user, data):
        login(client, "admin1")
        resp = client.get("/reports/agm-statements/pdf?year=2026")
        pages = pdf_pages(resp)
        assert "attachment" in resp.headers["Content-Disposition"]
        owners = []
        for p in pages:
            names = [n for n in ("ALICE TEST", "BOB & SONS", "ZED SAMPLE") if n in p]
            assert len(names) <= 1, "a page must never mix contributors"
            owners.append(names[0] if names else None)
        # BOB's continuation pages repeat the table header and keep his per-contributor page numbering
        first = {n: owners.index(n) for n in ("ALICE TEST", "BOB & SONS", "ZED SAMPLE")}
        assert first["ALICE TEST"] < first["BOB & SONS"] < first["ZED SAMPLE"]      # alphabetical
        assert len(pages) >= 4
        assert any("Contribution date" in p and "MUKULULO CONTRIBUTOR STATEMENT" not in p for p in pages)
        assert "Page 1 of" in pages[first["ZED SAMPLE"]]

    def test_batch_alphabetical_and_zero_option(self, client, db, admin_user, data):
        login(client, "admin1")
        html = client.get("/reports/agm-statements?year=2026").data.decode()
        order = [html.index(n) for n in ("ALICE TEST", "BOB &amp; SONS", "ZED SAMPLE")]
        assert order == sorted(order) and "IDLE PERSON" not in html
        html0 = client.get("/reports/agm-statements?year=2026&include_zero=1").data.decode()
        assert "IDLE PERSON" in html0
        assert "CHIKUMI 100" in html0                     # active contributors with no activity
        stmts = build_statements(Y_START, Y_END, include_zero=True)
        assert [s.contributor.name for s in stmts] == sorted([s.contributor.name for s in stmts], key=str.casefold)

    def test_batch_preview_has_one_sheet_per_contributor(self, client, admin_user, data):
        login(client, "admin1")
        html = client.get("/reports/agm-statements?year=2026&show=1").data.decode()
        assert html.count('<section class="statement-sheet"') == 3
        assert "Print all" in html and "Export PDF" in html

    def test_empty_batch_pdf_redirects_without_error(self, client, admin_user):
        login(client, "admin1")
        resp = client.get("/reports/agm-statements/pdf?year=2020")
        assert resp.status_code == 302

    def test_zero_activity_individual_statement_still_renders(self, client, admin_user, data):
        login(client, "admin1")
        pages = pdf_pages(client.get(f"/reports/mukululo-statement/{data['idle'].id}/pdf?year=2026"))
        assert "No Mukululo contributions recorded" in pages[0] and "UGX 0" in pages[0]

    def test_html_escaping_of_names_and_notes(self, client, db, admin_user, data):
        txn(db, admin_user, data["bob"], date(2026, 11, 1), 10, note="<script>alert(1)</script>")
        login(client, "admin1")
        html = client.get(f"/reports/mukululo-statement/{data['bob'].id}?year=2026").data.decode()
        assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
        pdf_pages(client.get(f"/reports/mukululo-statement/{data['bob'].id}/pdf?year=2026"))   # must not raise


# --- 37/39/42: UI entry points, print structure, read-only ---------------------------------------------------------------------

class TestViewReportAndPrint:
    def test_view_report_on_contributor_list_and_profile(self, client, db, admin_user, people):
        login(client, "admin1")
        listing = client.get("/contributors/").data.decode()
        assert listing.count("View report") >= 4
        assert f"/reports/mukululo-statement/{people['alice'].id}" in listing
        profile = client.get(f"/contributors/{people['alice'].id}?year=2026").data.decode()
        assert "View report" in profile and "Print" in profile and f"/reports/mukululo-statement/{people['alice'].id}" in profile

    def test_viewer_can_view_report_but_not_set_target(self, client, db, viewer_user, people):
        login(client, "viewer1")
        assert client.get(f"/reports/mukululo-statement/{people['alice'].id}").status_code == 200
        assert client.get("/reports/agm-statements").status_code == 200
        profile = client.get(f"/contributors/{people['alice'].id}").data.decode()
        assert "targetModal" not in profile

    def test_print_markup_hides_navigation_and_breaks_pages(self, client, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        login(client, "admin1")
        html = client.get("/reports/agm-statements?year=2026&show=1").data.decode()
        css = open("app/static/css/app.css", encoding="utf-8").read()
        assert 'class="app-bar no-print"' in html and 'class="tab-bar d-lg-none no-print"' in html
        assert "@media print" in css and "break-after: page" in css and "table-header-group" in css
        assert "size: A4" in css
        assert 'name="viewport"' in html                                   # mobile preview scales

    def test_viewing_printing_and_exporting_perform_no_financial_writes(self, client, db, admin_user, people):
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        finalized_book(db, admin_user, people["bob"], [("2026-01-04", "MUKULULO", 1000)])
        login(client, "admin1")
        before = fingerprint(client)
        audit_before = AuditLog.query.count()
        entries_before = [(e.id, e.contributor_id, e.amount) for e in HistoricalBookEntry.query.all()]
        for url in (f"/reports/mukululo-statement/{people['alice'].id}?year=2026",
                    f"/reports/mukululo-statement/{people['alice'].id}?year=2026&autoprint=1",
                    f"/reports/mukululo-statement/{people['alice'].id}/pdf?year=2026",
                    "/reports/agm-statements?year=2026", "/reports/agm-statements?year=2026&show=1",
                    "/reports/agm-statements/pdf?year=2026", "/reports/mukululo-statement",
                    f"/contributors/{people['alice'].id}", "/contributors/", "/historical/reconciliation"):
            assert client.get(url).status_code == 200, url
        assert fingerprint(client) == before
        assert AuditLog.query.count() == audit_before
        assert [(e.id, e.contributor_id, e.amount) for e in HistoricalBookEntry.query.all()] == entries_before

    def test_profile_headline_matches_statement_and_shows_book_detail(self, client, db, admin_user, people):
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "MUKULULO", 12000)])
        txn(db, admin_user, people["alice"], date(2026, 10, 3), 5000)
        login(client, "admin1")
        html = client.get(f"/contributors/{people['alice'].id}?year=2026").data.decode()
        assert "UGX 17,000" in html and "Historical book contributions" in html

    def test_entry_page_can_prefill_contributor_from_profile_add(self, client, db, admin_user, people):
        login(client, "admin1")
        html = client.get(f"/collections/entry?contributor_id={people['alice'].id}").data.decode()
        assert 'value="ALICE TEST"' in html and f'id="contributor-id" value="{people["alice"].id}"' in html

    def test_reports_index_lists_new_reports(self, client, admin_user):
        login(client, "admin1")
        html = client.get("/reports/").data.decode()
        for label in ("Mukululo Statements", "AGM Statements", "Historical Reconciliation", "Book Import",
                      "Daily Reconciliation", "Bank Reconciliation"):
            assert label in html

    def test_official_total_untouched_by_statement_activity(self, client, db, admin_user, people):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=500, locked=True,
                                                      created_by_id=admin_user.id))
        db.session.commit()
        finalized_book(db, admin_user, people["alice"], [("2026-01-04", "MUKULULO", 9999)])
        row = HistoricalOfficialMonthlyTotal.query.one()
        assert row.mukululo_total == 500
