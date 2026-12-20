"""Contributor-side historical book integration (synthetic data only).

An Admin's migration assignment is a confirmation: it appears in the
contributor's page, report, PDF and AGM statements immediately. Finalizing only
verifies completeness and closes the migration. Nothing here may move any
accounting figure or create a transaction.
"""
import html as htmllib
import io
import re
from datetime import date

import pytest
from pypdf import PdfReader

from app.extensions import db as _db
from app.models import (CollectionType, ContributionTransaction, HistoricalBookEntry, TransactionStatus)
from app.services import historical_book as hb
from app.services import mukululo_migration as mm
from app.services.mukululo_statement import PRINT_NOTE, build_statement_for, build_statements, migration_incomplete
from tests.conftest import login
from tests.test_historical_book import TODAY, raw
from tests.test_mukululo_migration import (ABBAS_AMOUNT, ABBAS_NAMES, ABBAS_ROWS, KATETE_NAMES, LIVE_ABBAS, Y, accounting,
                                           accounting_world, assign, assign_everything, book, people)  # noqa: F401


def page(client, c, **q):
    r = client.get(f"/contributors/{c.id}/historical-book", query_string=q)
    assert r.status_code == 200
    return htmllib.unescape(r.data.decode())


def pdf_text(client, url):
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(client.get(url).data)).pages)


class TestVisibleAsSoonAsConfirmed:
    def test_assignment_counts_immediately_without_finalizing(self, db, admin_user, book, people):
        assert build_statement_for(people["abbas"], *Y).historical_total == 0
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        st = build_statement_for(people["abbas"], *Y)
        assert not mm.is_finalized()
        assert st.historical_total == ABBAS_AMOUNT and st.historical_count == ABBAS_ROWS
        assert st.live_total == LIVE_ABBAS and st.total == ABBAS_AMOUNT + LIVE_ABBAS

    def test_finalizing_does_not_change_what_is_visible(self, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        before = [(s.contributor.id, s.total, s.count) for s in build_statements(*Y)]
        mm.finalize(admin_user, True)
        db.session.commit()
        assert [(s.contributor.id, s.total, s.count) for s in build_statements(*Y)] == before

    def test_unassign_and_reassign_follow_straight_away(self, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        plan = mm.plan_change("reassign", "Abbas", people["abbas"].id, people["bob"].id)
        mm.apply(plan, admin_user, expected=plan.signature())
        db.session.commit()
        assert build_statement_for(people["bob"], *Y).historical_total > 0
        assert build_statement_for(people["abbas"], *Y).historical_total < ABBAS_AMOUNT
        plan = mm.plan_change("unassign", "Abbas", people["bob"].id)
        mm.apply(plan, admin_user, expected=plan.signature())
        db.session.commit()
        assert build_statement_for(people["bob"], *Y).historical_total == 0

    def test_unmatched_excluded_and_unconfirmed_draft_rows_never_count(self, db, admin_user, book, people):
        assign(db, admin_user, KATETE_NAMES, people["katete"])
        assert build_statement_for(people["abbas"], *Y).historical_total == 0          # unmatched names
        # a different draft batch matched the ordinary way is NOT confirmed
        other = hb.create_batch("Other draft", "synthetic", admin_user)
        hb.add_single_entry(other, raw(page="X", row="1", d="2026-03-01", t="MUKULULO", name="Zed", amount="7000"),
                            admin_user, today=TODAY)
        e = HistoricalBookEntry.query.filter_by(batch_id=other.id).one()
        hb.match_entry(e, people["bob"], admin_user, remember=False)
        db.session.commit()
        assert build_statement_for(people["bob"], *Y).historical_total == 0
        hb.set_excluded(e, True, "duplicate of book", admin_user)
        db.session.commit()
        assert build_statement_for(people["bob"], *Y).historical_total == 0

    def test_strict_go_live_boundary_and_no_double_count(self, db, admin_user, book, people):
        late = hb.add_single_entry(book, raw(page="Book 2026", row="3999", d="2026-10-01", t="MUKULULO",
                                             name="Abbas", amount="9000"), admin_user, today=date(2026, 12, 1))
        db.session.commit()
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        st = build_statement_for(people["abbas"], *Y)
        assert st.historical_total == ABBAS_AMOUNT                                      # the post-go-live book row is not read
        assert all(l.date < date(2026, 9, 18) for l in st.lines if l.source == "Historical book")
        assert sum(1 for l in st.lines if l.date == date(2026, 1, 2)) == 1              # the back-entry does not double up


class TestHistoricalBookPage:
    def test_button_on_every_profile_and_page_lists_rows_names_dates_amounts(self, client, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        login(client, "admin1")
        prof = client.get(f"/contributors/{people['abbas'].id}").data.decode()
        assert "Historical Book Contributions" in prof and f"/contributors/{people['abbas'].id}/historical-book" in prof
        empty = client.get(f"/contributors/{people['bob'].id}").data.decode()
        assert "Historical Book Contributions" in empty
        html = page(client, people["abbas"])
        for e in HistoricalBookEntry.query.filter_by(contributor_id=people["abbas"].id):
            assert e.collection_date.strftime("%d %b %Y") in html and f"UGX {e.amount:,}" in html and e.book_name in html
        assert html.count("<strong>ABBAS</strong>") >= 1

    def test_subtotals_combined_total_and_count(self, client, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        login(client, "admin1")
        html = page(client, people["abbas"], year=2026)
        assert f'id="hb-historical">UGX {ABBAS_AMOUNT:,}<' in html
        assert f'id="hb-live">UGX {LIVE_ABBAS:,}<' in html
        assert f'id="hb-combined">UGX {ABBAS_AMOUNT + LIVE_ABBAS:,}<' in html
        assert f"{ABBAS_ROWS} historical contributions" in html and f"{ABBAS_ROWS + 1} contributions in total" in html
        assert page(client, people["abbas"], year=2025).count("No confirmed historical book contributions") >= 1

    def test_admin_manage_link_only_while_open_and_only_for_admin(self, client, db, admin_user, data_entry_user, book, people):
        assign_everything(db, admin_user, people)
        login(client, "admin1")
        assert f"/migration/mukululo/assigned?c={people['abbas'].id}" in page(client, people["abbas"])
        mm.finalize(admin_user, True)
        db.session.commit()
        assert 'id="hb-manage"' not in page(client, people["abbas"])
        assert page(client, people["abbas"]).count("UGX") > 0                           # still readable afterwards
        client.get("/auth/logout")
        login(client, "dataentry1")
        html = page(client, people["abbas"])
        assert 'id="hb-manage"' not in html and 'id="hb-names"' not in html and "ABBAS</strong>" in html

    def test_read_only_no_transactions_no_audit_no_accounting_change(self, client, db, admin_user, accounting_world, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        login(client, "admin1")
        before, txns = accounting(client), ContributionTransaction.query.count()
        page(client, people["abbas"])
        client.get(f"/reports/mukululo-statement/{people['abbas'].id}?year=2026")
        assert accounting(client) == before and ContributionTransaction.query.count() == txns

    def test_back_button_returns_to_the_profile(self, client, db, admin_user, book, people):
        login(client, "admin1")
        html = page(client, people["abbas"])
        assert html.count('class="btn btn-outline-secondary btn-back"') == 1
        assert f'href="/contributors/{people["abbas"].id}"' in html

    def test_unknown_contributor_redirects(self, client, admin_user):
        login(client, "admin1")
        assert client.get("/contributors/9999/historical-book").status_code == 302


class TestProvisionalMarking:
    def test_marked_while_migration_incomplete_everywhere(self, client, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        assert migration_incomplete()
        login(client, "admin1")
        aid = people["abbas"].id
        for url in (f"/reports/mukululo-statement/{aid}?year=2026", "/reports/agm-statements?year=2026",
                    "/reports/agm-statements?year=2026&show=1", f"/contributors/{aid}?year=2026",
                    f"/contributors/{aid}/historical-book"):
            assert "PROVISIONAL" in client.get(url).data.decode(), url
        for url in (f"/reports/mukululo-statement/{aid}/pdf?year=2026", "/reports/agm-statements/pdf?year=2026"):
            text = " ".join(pdf_text(client, url).split())
            assert PRINT_NOTE in text, url                       # discreet note, not the warning box
            assert "PROVISIONAL" not in text, url
        # Printed HTML pages carry the discreet note; the warning box stays screen-only.
        html = client.get(f"/reports/mukululo-statement/{aid}?year=2026").data.decode()
        assert PRINT_NOTE in html and 'class="provisional-notice no-print"' in html
        assert build_statement_for(people["abbas"], *Y).provisional

    def test_not_marked_once_finalized(self, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        mm.finalize(admin_user, True)
        db.session.commit()
        login(client, "admin1")
        aid = people["abbas"].id
        assert not migration_incomplete()
        for url in (f"/reports/mukululo-statement/{aid}?year=2026", "/reports/agm-statements?year=2026&show=1",
                    f"/contributors/{aid}/historical-book"):
            assert "PROVISIONAL" not in client.get(url).data.decode(), url
        text = " ".join(pdf_text(client, f"/reports/mukululo-statement/{aid}/pdf?year=2026").split())
        assert "PROVISIONAL" not in text and PRINT_NOTE not in text
        assert PRINT_NOTE not in client.get(f"/reports/mukululo-statement/{aid}?year=2026").data.decode()

    def test_not_marked_when_switched_off_or_never_used(self, client, app, db, admin_user, people):
        assert not migration_incomplete()                                              # nothing imported
        login(client, "admin1")
        assert "PROVISIONAL" not in client.get(f"/reports/mukululo-statement/{people['abbas'].id}").data.decode()

    def test_not_marked_when_feature_disabled(self, client, app, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        app.config["MUKULULO_MIGRATION_ENABLED"] = False
        assert not migration_incomplete()
        login(client, "admin1")
        html = client.get(f"/contributors/{people['abbas'].id}/historical-book").data.decode()
        assert "PROVISIONAL" not in html and 'id="hb-manage"' not in html
