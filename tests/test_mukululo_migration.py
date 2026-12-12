"""One-time Mukululo book-name -> contributor migration (attribution only).

Synthetic data only. Go-live (conftest) = 2026-09-18.

World: a Mukululo-only batch with raw spellings of several people, a second
batch holding Friday/Sunday lines (one carrying the SAME spelling "Abbas"), a
pre-go-live back-entered transaction mirroring one book line, and live
entries after go-live.
"""
import html as htmllib
import io
import re
from datetime import date

import openpyxl
import pytest
from pypdf import PdfReader

from app.models import (
    AuditLog,
    BankAccount,
    BankDeposit,
    BankReconciliation,
    BookBatchStatus,
    CollectionSession,
    CollectionType,
    ContributionTransaction,
    Contributor,
    ContributorAnnualMukululoTarget,
    FundType,
    HistoricalBookEntry,
    HistoricalOfficialMonthlyTotal,
    MukululoBookStaging,
    ReconciliationStatus,
    TransactionStatus,
)
from app.services import book_workbook as bw
from app.services import historical_book as hb
from app.services import mukululo_fund as mf
from app.services import mukululo_migration as mm
from app.services.banking import deposit_available
from app.services.mukululo_statement import book_names_for, build_statement_for
from tests.conftest import login
from tests.test_historical_book import TODAY, fingerprint as base_fingerprint, raw
from tests.test_mukululo_sources import fingerprint as src_fingerprint

Y = (date(2026, 1, 1), date(2026, 12, 31))
BASE = "/migration/mukululo"

MUK = [  # (raw spelling, date, amount)
    ("Abbas", "2026-01-02", 5000), ("Abbas", "2026-01-09", 5000), ("Abbas", "2026-01-23", 10000),
    ("ABBAS", "2026-04-12", 5000), ("ABBAS", "2026-08-16", 7000),
    ("Abbas M.", "2026-03-01", 5000), ("Abbas M.", "2026-03-08", 3000),
    ("A. Abbas", "2026-05-01", 2000),
    ("Mama Katete", "2026-02-06", 4000), ("Mama Katete", "2026-02-13", 4000), ("Katete", "2026-06-05", 1000),
    ("ABBAS TEST", "2026-07-01", 1500),          # spelled exactly like a system contributor - still not auto-matched
]
OTHER = [("Abbas", "2026-01-02", 3000, "FRIDAY"), ("Friday Only", "2026-01-09", 2000, "FRIDAY"),
         ("Sunday Only", "2026-01-11", 1000, "SUNDAY")]
ABBAS_NAMES = ["Abbas", "ABBAS", "Abbas M.", "A. Abbas"]       # 8 rows, UGX 42,000, 2 Jan - 16 Aug
ABBAS_ROWS, ABBAS_AMOUNT = 8, 42_000
KATETE_NAMES = ["Mama Katete", "Katete"]                        # 3 rows, UGX 9,000
LIVE_ABBAS = 20_000                                             # live Mukululo on 5 Oct 2026


@pytest.fixture()
def people(db, admin_user):
    out = {}
    for key, name in (("abbas", "ABBAS TEST"), ("katete", "HASASHA TEST (MAMA KATETE)"), ("bob", "BOB SAMPLE")):
        c = Contributor(name=name, name_normalized=Contributor.normalize(name), phone=None, created_by_id=admin_user.id)
        db.session.add(c)
        out[key] = c
    db.session.commit()
    return out


@pytest.fixture()
def book(db, admin_user, people):
    muk = hb.create_batch("Mukululo migration batch", "synthetic", admin_user)
    for i, (name, d, amt) in enumerate(MUK, start=1):
        extra = {"review_note": "Header says 23rd/Jan/25; inferred 2026"} if (name, d) == ("Abbas", "2026-01-23") else {}
        hb.add_single_entry(muk, raw(page="Book 2026", row=str(1000 + i), d=d, t="MUKULULO", name=name, amount=str(amt),
                                     raw_line=f"{name} - {amt // 1000}k", raw_date="2nd/jan/26", **extra), admin_user, today=TODAY)
    other = hb.create_batch("Friday and Sunday lines", "synthetic", admin_user)
    for i, (name, d, amt, t) in enumerate(OTHER, start=1):
        hb.add_single_entry(other, raw(page="Book 2026", row=str(2000 + i), d=d, t=t, name=name, amount=str(amt)),
                            admin_user, today=TODAY)
    for m in range(1, 10):
        db.session.add(HistoricalOfficialMonthlyTotal(year=2026, month=m, mukululo_total=100_000, friday_total=50_000,
                                                      sunday_total=40_000, locked=True, created_by_id=admin_user.id))
    # pre-go-live back-entry mirroring the 2 Jan book line (must never be counted beside the book), plus live entries
    for d, amt, t, back in ((date(2026, 1, 2), 5000, CollectionType.MUKULULO, True),
                            (date(2026, 10, 5), LIVE_ABBAS, CollectionType.MUKULULO, False),
                            (date(2026, 10, 9), 9000, CollectionType.FRIDAY, False),
                            (date(2026, 10, 11), 4000, CollectionType.SUNDAY, False)):
        db.session.add(ContributionTransaction(date=d, collection_type=t, contributor_id=people["abbas"].id, amount=amt,
                                               is_historical_backentry=back, status=TransactionStatus.ACTIVE,
                                               created_by_id=admin_user.id))
    db.session.commit()
    return muk


def assign(db, admin_user, names, contributor):
    plan = mm.plan_assign(names, contributor.id)
    mm.apply(plan, admin_user, expected=plan.signature())
    db.session.commit()
    return plan


def assign_everything(db, admin_user, people):
    assign(db, admin_user, ABBAS_NAMES, people["abbas"])
    assign(db, admin_user, KATETE_NAMES, people["katete"])
    assign(db, admin_user, ["ABBAS TEST"], people["bob"])


def entries_of(contributor):
    return HistoricalBookEntry.query.filter_by(contributor_id=contributor.id).order_by(HistoricalBookEntry.id).all()


def listed_names(client, **params):
    resp = client.get(BASE + "/", query_string=params)
    assert resp.status_code == 200
    return [htmllib.unescape(n) for n in re.findall(r'name="names" value="([^"]*)"', resp.data.decode())]


def snapshot_source(entry_ids=None):
    q = HistoricalBookEntry.query
    return [(e.id, e.batch_id, e.source_page, e.source_row, e.collection_date, e.collection_type.value, e.book_name,
             e.book_name_normalized, e.amount, e.reported_date, e.raw_line, e.raw_date, e.review_note, e.note,
             e.source_fingerprint, e.excluded) for e in q.order_by(HistoricalBookEntry.id).all()]


def audit_count(entity=None):
    q = AuditLog.query
    return (q.filter_by(entity_type=entity) if entity else q).count()


# --- 1-10: targeting ------------------------------------------------------------------------------------

class TestTargeting:
    def test_the_current_live_contributor_database_is_the_match_target_list(self, client, db, admin_user, book, people):
        login(client, "admin1")
        html = client.get(BASE + "/").data.decode()
        shown = {int(i) for i in re.findall(r'data-contributor="(\d+)"', html)}
        assert shown == {c.id for c in Contributor.query.filter_by(active=True, merged_into_id=None)}
        assert "ABBAS TEST" in html and "BOB SAMPLE" in html and "HASASHA TEST (MAMA KATETE)" in htmllib.unescape(html)

    def test_a_newly_created_contributor_is_immediately_a_match_target(self, client, db, admin_user, book):
        login(client, "admin1")
        assert "NEWLY ADDED PERSON" not in client.get(BASE + "/").data.decode()
        c = Contributor(name="NEWLY ADDED PERSON", name_normalized="NEWLY ADDED PERSON", created_by_id=admin_user.id)
        db.session.add(c)
        db.session.commit()
        page = client.get(BASE + "/").data.decode()
        assert "NEWLY ADDED PERSON" in page and f'data-contributor="{c.id}"' in page
        assign(db, admin_user, ["Katete"], c)                       # ... and can really be assigned to
        assert [e.book_name for e in entries_of(c)] == ["Katete"]

    def test_no_hard_coded_contributor_list_a_contributor_can_be_absent_or_renamed(self, client, db, admin_user, book, people):
        login(client, "admin1")
        people["bob"].active = False
        db.session.commit()
        page = client.get(BASE + "/").data.decode()
        assert "BOB SAMPLE" not in page and "ABBAS TEST" in page
        assert {c.id for c in mm.live_contributors()} == {c.id for c in Contributor.query.filter_by(active=True)}

    def test_only_mukululo_book_names_are_listed(self, client, db, admin_user, book):
        login(client, "admin1")
        assert set(listed_names(client)) == {n for n, _, _ in MUK}
        assert {g["name"] for g in mm.name_groups("all")} == {n for n, _, _ in MUK}

    def test_friday_names_never_appear(self, client, db, admin_user, book):
        login(client, "admin1")
        for f in ("unmatched", "matched", "all"):
            assert "Friday Only" not in client.get(BASE + "/", query_string={"f": f}).data.decode()
        assert "Friday Only" not in {g["name"] for g in mm.name_groups("all")}

    def test_sunday_names_never_appear(self, client, db, admin_user, book):
        login(client, "admin1")
        for f in ("unmatched", "matched", "all"):
            assert "Sunday Only" not in client.get(BASE + "/", query_string={"f": f}).data.decode()
        assert "Sunday Only" not in {g["name"] for g in mm.name_groups("all")}

    def test_a_non_mukululo_name_cannot_be_assigned_even_by_a_crafted_request(self, client, db, admin_user, book, people):
        login(client, "admin1")
        before = snapshot_source()
        for crafted in ("Friday Only", "Sunday Only"):
            resp = client.post(BASE + "/assign/preview", data={"names": [crafted], "c": people["bob"].id})
            assert resp.status_code == 302
            client.post(BASE + "/assign/confirm", data={"names": [crafted], "c": people["bob"].id, "sig": "1:1"})
        assert HistoricalBookEntry.query.filter(HistoricalBookEntry.contributor_id.isnot(None)).count() == 0
        assert snapshot_source() == before

    def test_the_same_spelling_in_friday_rows_is_never_touched(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        friday = HistoricalBookEntry.query.filter_by(book_name="Abbas", collection_type=CollectionType.FRIDAY).one()
        assert friday.contributor_id is None
        assert HistoricalBookEntry.query.filter_by(book_name="Abbas", collection_type=CollectionType.MUKULULO,
                                                   contributor_id=people["abbas"].id).count() == 3

    def test_raw_spellings_stay_exactly_as_recorded_and_are_listed_separately(self, db, admin_user, book, people):
        names = [g["name"] for g in mm.name_groups("all")]
        assert "Abbas" in names and "ABBAS" in names and "Abbas M." in names and "A. Abbas" in names   # not case-merged
        before = {e.id: e.book_name for e in HistoricalBookEntry.query.all()}
        assign_everything(db, admin_user, people)
        assert {e.id: e.book_name for e in HistoricalBookEntry.query.all()} == before

    def test_no_automatic_or_fuzzy_matching_ever(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        for other in ("ABBAS", "Abbas M.", "A. Abbas", "ABBAS TEST"):
            assert all(e.contributor_id is None for e in HistoricalBookEntry.query.filter_by(book_name=other))
        # a spelling identical to a contributor's name is still just an unmatched spelling
        assert "ABBAS TEST" in {g["name"] for g in mm.name_groups("unmatched")}

    def test_no_contributor_is_created_merged_renamed_or_deleted(self, db, admin_user, book, people):
        before = [(c.id, c.name, c.name_normalized, c.active, c.merged_into_id) for c in Contributor.query.order_by(Contributor.id)]
        assign_everything(db, admin_user, people)
        plan = mm.plan_change("reassign", "Abbas", people["abbas"].id, people["bob"].id)
        mm.apply(plan, admin_user)
        mm.apply(mm.plan_change("unassign", "Katete", people["katete"].id), admin_user)
        db.session.commit()
        assert [(c.id, c.name, c.name_normalized, c.active, c.merged_into_id) for c in Contributor.query.order_by(Contributor.id)] == before


# --- 11-20: assignment ----------------------------------------------------------------------------------

class TestAssignment:
    def test_one_name_can_be_assigned(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        assert len(entries_of(people["abbas"])) == 3

    def test_several_names_can_be_bulk_assigned_and_every_row_follows(self, db, admin_user, book, people):
        plan = assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        rows = entries_of(people["abbas"])
        assert len(rows) == plan.rows == ABBAS_ROWS
        assert {e.book_name for e in rows} == set(ABBAS_NAMES)
        assert all(e.collection_type == CollectionType.MUKULULO and e.match_source == "MIGRATION" for e in rows)
        assert sum(e.amount for e in rows) == plan.amount == ABBAS_AMOUNT

    def test_assigned_names_leave_the_default_unmatched_list_and_the_counter_updates(self, client, db, admin_user, book, people):
        login(client, "admin1")
        assert len(listed_names(client)) == 7 and mm.progress()["names_unmatched"] == 7
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        names = listed_names(client)
        assert len(names) == 3 and not set(ABBAS_NAMES) & set(names)
        p = mm.progress()
        assert (p["names_total"], p["names_matched"], p["names_unmatched"]) == (7, 4, 3)
        assert (p["rows_matched"], p["rows_unmatched"]) == (ABBAS_ROWS, len(MUK) - ABBAS_ROWS)
        html = client.get(BASE + "/").data.decode()
        assert 'id="unmatched-names">3<' in html
        assert set(listed_names(client, f="matched")) == set()          # matched rows have no checkbox, they are shown for review
        assert all(n in client.get(BASE + "/", query_string={"f": "matched"}).data.decode() for n in ABBAS_NAMES)

    def test_counts_totals_and_first_last_dates_are_correct(self, db, admin_user, book, people):
        by_name = {g["name"]: g for g in mm.name_groups("all")}
        g = by_name["Abbas"]
        assert (g["rows"], g["amount"], g["first"], g["last"], g["flagged"]) == (3, 20_000, date(2026, 1, 2), date(2026, 1, 23), 1)
        p0 = mm.progress()
        assert (p0["rows_total"], p0["amount_total"]) == (len(MUK), sum(a for _, _, a in MUK))
        plan = assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        assert (plan.rows, plan.amount) == (ABBAS_ROWS, ABBAS_AMOUNT)
        assert min(i["first"] for i in plan.items) == date(2026, 1, 2) and max(i["last"] for i in plan.items) == date(2026, 8, 16)
        p = mm.progress()
        assert (p["amount_attributed"], p["amount_unmatched"]) == (ABBAS_AMOUNT, p0["amount_total"] - ABBAS_AMOUNT)

    def test_assignment_stores_who_when_and_what_in_the_audit_trail(self, db, admin_user, book, people):
        n0 = audit_count()
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        e = entries_of(people["abbas"])[0]
        assert e.matched_by_id == admin_user.id and e.matched_at is not None
        per_entry = AuditLog.query.filter_by(entity_type="HistoricalBookEntry").all()
        assert sum(1 for a in per_entry if "MIGRATION_ASSIGN" in (a.after_json or "")) == ABBAS_ROWS
        decisions = AuditLog.query.filter_by(entity_type=mm.ENTITY).all()
        assert len(decisions) == 4 and all(a.user_id == admin_user.id and a.timestamp for a in decisions)
        assert {re.search(r'"book_name": "([^"]+)"', a.after_json).group(1) for a in decisions} == set(ABBAS_NAMES)
        assert audit_count() > n0

    def test_the_preview_writes_nothing_and_only_confirm_saves(self, client, db, admin_user, book, people):
        login(client, "admin1")
        before, n = snapshot_source(), audit_count()
        resp = client.post(BASE + "/assign/preview", data={"names": ABBAS_NAMES, "c": people["abbas"].id})
        html = resp.data.decode()
        assert resp.status_code == 200 and "ABBAS TEST" in html and 'id="confirm-rows">8<' in html and "UGX 42,000" in html
        assert all(n_ in html for n_ in ABBAS_NAMES)
        assert HistoricalBookEntry.query.filter(HistoricalBookEntry.contributor_id.isnot(None)).count() == 0 and audit_count() == n
        sig = re.search(r'name="sig" value="([^"]+)"', html).group(1)
        resp = client.post(BASE + "/assign/confirm", data={"names": ABBAS_NAMES, "c": people["abbas"].id, "sig": sig})
        assert resp.status_code == 302 and len(entries_of(people["abbas"])) == ABBAS_ROWS
        # only attribution columns moved
        assert [r[:12] for r in snapshot_source()] == [r[:12] for r in before]

    def test_a_stale_preview_is_refused(self, client, db, admin_user, book, people):
        plan = mm.plan_assign(["Abbas"], people["abbas"].id)
        sig = plan.signature()
        assign(db, admin_user, ["Abbas"], people["bob"])           # someone else already assigned it
        with pytest.raises(mm.MigrationError):
            mm.apply(plan, admin_user, expected=sig)

    def test_only_current_active_contributors_can_receive_a_name(self, db, admin_user, book, people):
        people["bob"].active = False
        db.session.commit()
        with pytest.raises(mm.MigrationError):
            mm.plan_assign(["Katete"], people["bob"].id)
        people["katete"].merged_into_id = people["abbas"].id
        db.session.commit()
        with pytest.raises(mm.MigrationError):
            mm.plan_assign(["Katete"], people["katete"].id)
        with pytest.raises(mm.MigrationError):
            mm.plan_assign(["Katete"], 99999)
        with pytest.raises(mm.MigrationError):
            mm.plan_assign([], people["abbas"].id)

    def test_listing_filters_search_and_sorting(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        assert [g["name"] for g in mm.name_groups("matched")] == ["Abbas"]
        assert "Abbas" not in [g["name"] for g in mm.name_groups("unmatched")]
        assert "Abbas" in [g["name"] for g in mm.name_groups("all")]
        assert {g["name"] for g in mm.name_groups("all", q="katete")} == {"Mama Katete", "Katete"}
        by_amount = [g["amount"] for g in mm.name_groups("all", sort="amount", desc=True)]
        assert by_amount == sorted(by_amount, reverse=True)
        by_rows = [g["rows"] for g in mm.name_groups("all", sort="rows", desc=True)]
        assert by_rows == sorted(by_rows, reverse=True)
        first = [g["first"] for g in mm.name_groups("all", sort="first")]
        last = [g["last"] for g in mm.name_groups("all", sort="last")]
        assert first == sorted(first) and last == sorted(last)
        names = [g["name"] for g in mm.name_groups("all", sort="name")]
        assert names == sorted(names, key=lambda n: (n.casefold(), n))

    def test_expanding_a_name_shows_every_contribution_with_full_source_detail(self, client, db, admin_user, book):
        login(client, "admin1")
        html = htmllib.unescape(client.get(BASE + "/names/detail", query_string={"name": "Abbas"}).data.decode())
        assert html.count('class="mig-line"') == 3                                              # the 3 Mukululo rows only
        assert "02 Jan 2026" in html and "UGX 5,000" in html and "Abbas - 5k" in html           # raw line kept
        assert "Book 2026" in html and "row 1001" in html and "Mukululo migration batch" in html and "2nd/jan/26" in html
        assert "Header says 23rd/Jan/25" in html and "Unmatched" in html
        assert "UGX 3,000" not in html                                                          # the Friday 'Abbas' line


# --- 21-29: corrections ---------------------------------------------------------------------------------

class TestCorrections:
    def test_a_matched_name_can_be_unassigned_and_returns_to_unmatched(self, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        plan = mm.plan_change("unassign", "Abbas M.", people["abbas"].id)
        assert (plan.rows, plan.amount) == (2, 8000)
        mm.apply(plan, admin_user)
        db.session.commit()
        assert "Abbas M." in [g["name"] for g in mm.name_groups("unmatched")]
        assert mm.progress()["names_unmatched"] == 3 + 1
        assert {e.book_name for e in entries_of(people["abbas"])} == {"Abbas", "ABBAS", "A. Abbas"}

    def test_unassigning_removes_only_the_attribution_never_the_financial_record(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        before = {e.id: (e.amount, e.collection_date, e.book_name, e.excluded, e.batch_id) for e in HistoricalBookEntry.query.all()}
        mm.apply(mm.plan_change("unassign", "Abbas", people["abbas"].id), admin_user)
        db.session.commit()
        e = HistoricalBookEntry.query.filter_by(book_name="Abbas", collection_type=CollectionType.MUKULULO).all()
        assert len(e) == 3 and all(x.contributor_id is None and x.match_source is None and x.matched_at is None for x in e)
        assert {x.id: (x.amount, x.collection_date, x.book_name, x.excluded, x.batch_id) for x in HistoricalBookEntry.query.all()} == before

    def test_a_name_can_be_reassigned_and_every_row_moves(self, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        mm.apply(mm.plan_change("reassign", "Abbas M.", people["abbas"].id, people["bob"].id), admin_user)
        db.session.commit()
        moved = entries_of(people["bob"])
        assert {e.book_name for e in moved} == {"Abbas M."} and len(moved) == 2
        assert "Abbas M." not in {e.book_name for e in entries_of(people["abbas"])}
        assert len(entries_of(people["abbas"])) == ABBAS_ROWS - 2

    def test_reassignment_unassignment_and_assignment_history_is_audited(self, client, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas M."], people["abbas"])
        mm.apply(mm.plan_change("reassign", "Abbas M.", people["abbas"].id, people["bob"].id), admin_user)
        mm.apply(mm.plan_change("unassign", "Abbas M.", people["bob"].id), admin_user)
        db.session.commit()
        events = [(a.after_json, a.before_json) for a in AuditLog.query.filter_by(entity_type=mm.ENTITY).order_by(AuditLog.id)]
        assert [re.search(r'"event": "(\w+)"', a).group(1) for a, _ in events] == ["ASSIGN", "REASSIGN", "UNASSIGN"]
        assert '"contributor": "ABBAS TEST"' in events[1][1] and '"contributor": "BOB SAMPLE"' in events[1][0]    # from -> to
        assert '"contributor": "BOB SAMPLE"' in events[2][1]
        row_events = [a.after_json for a in AuditLog.query.filter_by(entity_type="HistoricalBookEntry")]
        assert sum("MIGRATION_REASSIGN" in a for a in row_events) == 2 and sum("MIGRATION_UNASSIGN" in a for a in row_events) == 2
        login(client, "admin1")
        page = client.get(BASE + "/history").data.decode()
        assert "REASSIGN" in page and "UNASSIGN" in page and "BOB SAMPLE" in page

    def test_amounts_dates_and_official_totals_are_unchanged_by_every_correction(self, client, db, admin_user, book, people):
        login(client, "admin1")
        source0, fp0 = snapshot_source(), base_fingerprint(client)
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        mm.apply(mm.plan_change("reassign", "Abbas", people["abbas"].id, people["bob"].id), admin_user)
        mm.apply(mm.plan_change("unassign", "ABBAS", people["abbas"].id), admin_user)
        db.session.commit()
        assert [r[:13] for r in snapshot_source()] == [r[:13] for r in source0]       # every source field intact
        assert base_fingerprint(client) == fp0                                          # official totals etc.

    def test_unassign_and_reassign_validate(self, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        with pytest.raises(mm.MigrationError):
            mm.plan_change("unassign", "Abbas", people["bob"].id)               # not currently theirs
        with pytest.raises(mm.MigrationError):
            mm.plan_change("reassign", "Abbas", people["abbas"].id, people["abbas"].id)
        with pytest.raises(mm.MigrationError):
            mm.plan_change("reassign", "Abbas", people["abbas"].id, None)
        with pytest.raises(mm.MigrationError):
            mm.plan_change("delete", "Abbas", people["abbas"].id)

    def test_http_unassign_and_reassign_need_a_confirmed_preview(self, client, db, admin_user, book, people):
        assign(db, admin_user, ["Abbas M."], people["abbas"])
        login(client, "admin1")
        resp = client.post(BASE + "/change/preview", data={"action": "reassign", "name": "Abbas M.", "from_id": people["abbas"].id,
                                                           "to_id": people["bob"].id})
        html = resp.data.decode()
        assert "ABBAS TEST" in html and "BOB SAMPLE" in html and "Abbas M." in html and 'id="confirm-rows">2<' in html and "UGX 8,000" in html
        assert len(entries_of(people["abbas"])) == 2                            # preview saved nothing
        sig = re.search(r'name="sig" value="([^"]+)"', html).group(1)
        client.post(BASE + "/change/confirm", data={"action": "reassign", "name": "Abbas M.", "from_id": people["abbas"].id,
                                                    "to_id": people["bob"].id, "sig": sig})
        assert len(entries_of(people["bob"])) == 2
        assert b"Reassign" in client.get(BASE + "/assigned").data
        assert b"Abbas M." in client.get(BASE + "/change", query_string={"name": "Abbas M.", "from_id": people["bob"].id}).data


# --- 30-44: contributor reports --------------------------------------------------------------------------

class TestContributorReports:
    @pytest.fixture()
    def done(self, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        mm.finalize(admin_user, True)
        db.session.commit()
        return people

    def test_profile_lists_every_attributed_line_with_real_dates_amounts_and_raw_names(self, client, db, admin_user, done):
        login(client, "admin1")
        html = htmllib.unescape(client.get(f"/contributors/{done['abbas'].id}?year=2026").data.decode())
        section = html[html.index('id="mukululo-history"'):html.index('id="historical-book-names"')]
        for name, d, amt in MUK[:8]:                                  # the 8 Abbas lines
            day = date.fromisoformat(d).strftime("%d %b %Y")
            assert day in section and f"UGX {amt:,}" in section and name in section, (name, d)
        assert section.count("Historical book") >= 8 and "Live entry" in section

    def test_historical_subtotal_live_subtotal_and_the_combined_total(self, client, db, admin_user, done):
        st = build_statement_for(done["abbas"], *Y)
        hist = [l for l in st.lines if l.source == "Historical book"]
        assert len(hist) == ABBAS_ROWS and st.historical_total == sum(l.amount for l in hist) == ABBAS_AMOUNT
        assert st.live_total == LIVE_ABBAS and st.total == ABBAS_AMOUNT + LIVE_ABBAS == 62_000
        assert st.historical_total + st.live_total == st.total and st.count == ABBAS_ROWS + 1
        assert (st.first_date, st.latest_date) == (date(2026, 1, 2), date(2026, 10, 5))
        login(client, "admin1")
        html = client.get(f"/contributors/{done['abbas'].id}?year=2026").data.decode()
        assert 'id="mukululo-total">UGX 62,000<' in html and 'id="mukululo-historical">UGX 42,000<' in html and 'id="mukululo-live">UGX 20,000<' in html

    def test_strict_cutover_no_pre_go_live_double_count_and_nothing_after_go_live_from_the_book(self, db, admin_user, done):
        # the pre-go-live back-entered 5,000 on 2 Jan mirrors a book line: it must not be added
        st = build_statement_for(done["abbas"], *Y)
        assert sum(1 for l in st.lines if l.date == date(2026, 1, 2)) == 1
        assert all(l.source == "Historical book" for l in st.lines if l.date < date(2026, 9, 18))
        assert all(l.source == "Live entry" for l in st.lines if l.date >= date(2026, 9, 18))
        assert st.total == 62_000

    def test_friday_and_sunday_never_appear_in_the_mukululo_history_or_totals(self, client, db, admin_user, done):
        login(client, "admin1")
        html = client.get(f"/contributors/{done['abbas'].id}?year=2026&src=live").data.decode()
        section = html[html.index('id="mukululo-history"'):html.index('id="historical-book-names"')]
        assert "UGX 9,000" not in section and "UGX 4,000" not in section and "UGX 3,000" not in section
        st = build_statement_for(done["abbas"], *Y)
        assert 9_000 not in [l.amount for l in st.lines] and 4_000 not in [l.amount for l in st.lines]
        stmt_html = client.get(f"/reports/mukululo-statement/{done['abbas'].id}?year=2026").data.decode()
        assert "Friday" not in stmt_html.split("<tbody>")[1] and "Sunday" not in stmt_html.split("<tbody>")[1]

    def test_display_filters_change_the_list_never_the_totals(self, client, db, admin_user, done):
        login(client, "admin1")
        url = f"/contributors/{done['abbas'].id}?year=2026"
        h_all, h_hist, h_live = (client.get(url + s).data.decode() for s in ("", "&src=historical", "&src=live"))
        rows = lambda h: h[h.index('id="mukululo-history"'):h.index('id="historical-book-names"')].count("<tr><td")
        assert rows(h_all) == 9 and rows(h_hist) == 8 and rows(h_live) == 1
        assert all('id="mukululo-total">UGX 62,000<' in h for h in (h_all, h_hist, h_live))

    def test_target_and_remaining_still_work_and_none_is_invented(self, client, db, admin_user, done):
        login(client, "admin1")
        assert "None declared" in client.get(f"/contributors/{done['abbas'].id}?year=2026").data.decode()
        db.session.add(ContributorAnnualMukululoTarget(contributor_id=done["abbas"].id, year=2026, amount=100_000,
                                                       created_by_id=admin_user.id))
        db.session.commit()
        html = client.get(f"/contributors/{done['abbas'].id}?year=2026").data.decode()
        assert "UGX 100,000" in html and "UGX 38,000 left" in html and "62% reached" in html
        assert build_statement_for(done["abbas"], *Y).target["remaining"] == 38_000

    def test_historical_book_names_show_under_the_right_contributor_for_admin_only(self, client, db, admin_user, viewer_user, data_entry_user, done):
        names = book_names_for(done["abbas"].id)
        assert [(n["name"], n["rows"], n["amount"]) for n in names] == [
            ("A. Abbas", 1, 2000), ("Abbas", 3, 20_000), ("Abbas M.", 2, 8000), ("ABBAS", 2, 12_000)] or \
            {n["name"] for n in names} == set(ABBAS_NAMES)
        assert {n["name"] for n in book_names_for(done["katete"].id)} == set(KATETE_NAMES)
        login(client, "admin1")
        html = client.get(f"/contributors/{done['abbas'].id}").data.decode()
        assert 'id="historical-book-names"' in html and all(n in html for n in ABBAS_NAMES) and "Mama Katete" not in html
        client.get("/auth/logout")
        for u in ("viewer1", "dataentry1"):
            login(client, u)
            page = client.get(f"/contributors/{done['abbas'].id}?year=2026")
            assert page.status_code == 200 and b"historical-book-names" not in page.data and b"Historical book names" not in page.data
            client.get("/auth/logout")

    def test_agm_html_statement_is_correct(self, client, db, admin_user, done):
        login(client, "admin1")
        html = client.get(f"/reports/mukululo-statement/{done['abbas'].id}?year=2026").data.decode()
        assert "UGX 62,000" in html and "Book name: Abbas" in html and "Book name: A. Abbas" in html
        assert "Historical book contributions (8)" in html and "UGX 42,000" in html and "Live entries (1)" in html and "UGX 20,000" in html
        agm = client.get("/reports/agm-statements?year=2026").data.decode()
        assert "ABBAS TEST" in agm and "UGX 62,000" in agm

    def test_agm_pdf_statement_is_correct(self, client, db, admin_user, done):
        login(client, "admin1")
        for url in (f"/reports/mukululo-statement/{done['abbas'].id}/pdf?year=2026", "/reports/agm-statements/pdf?year=2026"):
            text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(client.get(url).data)).pages)
            assert "ABBAS TEST" in text and "62,000" in text and "42,000" in text and "20,000" in text
            assert "Book name: Abbas" in text and "Historical book contributions (8)" in text
            assert "9,000" not in text.split("ABBAS TEST")[1].split("BOB SAMPLE")[0]          # no Friday amount

    def test_printed_statement_rows_reconcile_to_the_totals(self, client, db, admin_user, done):
        st = build_statement_for(done["abbas"], *Y)
        assert sum(l.amount for l in st.lines) == st.total == st.historical_total + st.live_total
        assert st.lines == sorted(st.lines, key=lambda l: (l.date, l.entered_on or date.min))      # chronological print order
        login(client, "admin1")
        html = client.get(f"/reports/mukululo-statement/{done['abbas'].id}?year=2026").data.decode()
        body = html.split("<tbody>")[1].split("</tbody>")[0]
        shown = [int(x.replace(",", "")) for x in re.findall(r'<td class="num">UGX ([\d,]+)</td>', body)]
        assert sum(shown) == st.total and len(shown) == st.count

    def test_confirmed_assignments_count_before_finalization_and_nothing_pending_is_flagged(self, client, db, admin_user, book, people):
        # An Admin assignment is a confirmation: it shows in the reports at once (finalizing only closes the migration).
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        st = build_statement_for(people["abbas"], *Y)
        assert st.historical_total == ABBAS_AMOUNT and st.total == ABBAS_AMOUNT + LIVE_ABBAS
        login(client, "admin1")
        html = client.get(f"/contributors/{people['abbas'].id}?year=2026").data.decode()
        assert 'id="pending-book-note"' not in html and "awaiting finalization" not in html

    def test_unmatched_book_rows_never_appear_on_any_statement(self, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        assign(db, admin_user, KATETE_NAMES, people["katete"])
        db.session.commit()
        b = hb.finalize_batch(book, admin_user, acknowledged=True)                 # finalized with 'ABBAS TEST' unmatched
        db.session.commit()
        assert build_statement_for(people["bob"], *Y).total == 0
        assert build_statement_for(people["abbas"], *Y).total == 62_000


# --- 45-54: accounting safety ------------------------------------------------------------------------------

@pytest.fixture()
def accounting_world(db, admin_user, book, people):
    acc = BankAccount.query.filter_by(fund_type=FundType.MUKULULO).one()
    db.session.add(BankDeposit(deposit_date=date(2026, 10, 20), fund=FundType.MUKULULO, bank_account_id=acc.id, amount=10_000,
                               created_by_id=admin_user.id))
    db.session.add(BankReconciliation(bank_account_id=acc.id, balance_date=date(2026, 10, 21), actual_balance=10_000,
                                      estimated_balance_snapshot=10_000, difference=0, status=ReconciliationStatus.RECONCILED,
                                      created_by_id=admin_user.id))
    db.session.add(CollectionSession(date=date(2026, 10, 5), mukululo_system_total=LIVE_ABBAS, friday_system_total=0,
                                     sunday_system_total=0, physical_cash_counted=LIVE_ABBAS, difference=0, created_by_id=admin_user.id))
    db.session.commit()
    mf.create_disbursement(date(2026, 10, 25), 5_000, "Test use", admin_user, today=date(2026, 12, 8),
                           sources=[mf.SourceSpec(mf.MukululoSourceType.UNBANKED_CASH, 5_000)])
    db.session.commit()


def accounting(client):
    fp = src_fingerprint(client)
    fp["fund_available"] = mf.available_balance()
    fp["deposit_capacity"] = deposit_available(FundType.MUKULULO, date(2026, 12, 9))
    fp["use_unbanked"] = mf.unbanked_cash_available(date(2026, 12, 8))
    fp["friday_sunday"] = {k: v for k, v in fp["official_months"].items() if k[2] in ("FRIDAY", "SUNDAY")}
    fp["friday_sunday_txn"] = [(t.id, t.amount) for t in ContributionTransaction.query.filter(
        ContributionTransaction.collection_type != CollectionType.MUKULULO)]
    return fp


class TestAccountingSafety:
    @pytest.mark.parametrize("step", ["assign", "bulk", "reassign", "unassign", "everything_then_finalize"])
    def test_attribution_changes_never_move_any_accounting_figure(self, client, db, admin_user, accounting_world, people, step):
        login(client, "admin1")
        before = accounting(client)
        if step == "assign":
            assign(db, admin_user, ["Abbas"], people["abbas"])
        elif step == "bulk":
            assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        elif step == "reassign":
            assign(db, admin_user, ABBAS_NAMES, people["abbas"])
            mm.apply(mm.plan_change("reassign", "Abbas", people["abbas"].id, people["bob"].id), admin_user)
        elif step == "unassign":
            assign(db, admin_user, ABBAS_NAMES, people["abbas"])
            mm.apply(mm.plan_change("unassign", "ABBAS", people["abbas"].id), admin_user)
        else:
            assign_everything(db, admin_user, people)
            mm.finalize(admin_user, True)
        db.session.commit()
        after = accounting(client)
        # official historical total, gross collected, cash awaiting banking, deposit capacity, Mukululo use, bank
        # reconciliation, Daily Close, Daily Reconciliation, Friday & Sunday totals: all identical
        assert after == before
        assert before["fund_available"] == mf.available_balance()

    def test_the_migration_code_has_no_path_into_accounting(self):
        import ast
        import app.blueprints.mukululo_migration.routes as routes
        import app.services.book_workbook as wb
        import app.services.mukululo_migration as svc
        banned_models = {"ContributionTransaction", "BankDeposit", "BankAdjustment", "BankReconciliation", "BankAccount",
                         "HistoricalOfficialMonthlyTotal", "HistoricalCashMovement", "MukululoDisbursement", "CollectionSession"}
        banned_modules = ("totals", "banking", "pooled_cash", "mukululo_fund", "mukululo_cash", "daily_close",
                          "daily_reconciliation", "reports")
        for mod in (svc, routes, wb):
            tree = ast.parse(open(mod.__file__, encoding="utf-8").read())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    assert not banned_models & {a.name for a in node.names}, (mod.__name__, node.module)
                    leaf = (node.module or "").split(".")[-1]
                    assert leaf not in banned_modules and not any(a.name in banned_modules for a in node.names), (mod.__name__, node.module)

    def test_importing_the_workbook_creates_no_transaction_and_changes_no_total(self, client, db, admin_user, accounting_world):
        login(client, "admin1")
        before = accounting(client)
        data = bw.read_workbook(make_workbook([row(1, "2026-02-02", "MUKULULO", "Someone New", 5000)]))
        bw.import_data(data, admin_user)
        db.session.commit()
        assert accounting(client) == before


# --- 55-64: finalization ----------------------------------------------------------------------------------

class TestFinalization:
    def test_cannot_finalize_while_names_are_unresolved(self, client, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        v = mm.verification()
        assert v["names_unmatched"] == 3 and v["blockers"] and not v["can_finalize"]
        with pytest.raises(mm.MigrationError) as e:
            mm.finalize(admin_user, True)
        assert "unmatched" in str(e.value)
        login(client, "admin1")
        resp = client.post(BASE + "/finalize", data={"confirm": "y"}, follow_redirects=True)
        assert b"Not ready to finalize" in resp.data and book.status == BookBatchStatus.DRAFT
        assert not mm.is_finalized() and b'id="finalize-btn"' not in resp.data

    def test_an_excluded_review_row_may_be_left_out_explicitly_and_is_explained(self, db, admin_user, book, people):
        assign(db, admin_user, ABBAS_NAMES + KATETE_NAMES, people["abbas"])
        stray = HistoricalBookEntry.query.filter_by(book_name="ABBAS TEST").one()
        hb.set_excluded(stray, True, "Illegible in the book - not attributable", admin_user)
        db.session.commit()
        v = mm.verification()
        assert not v["blockers"] and v["excluded_rows"] == 1 and v["excluded_amount"] == 1500
        assert any("excluded Mukululo row" in n for n in v["notes"])
        mm.finalize(admin_user, True)
        db.session.commit()
        assert HistoricalBookEntry.query.filter_by(book_name="ABBAS TEST").one().contributor_id is None

    def test_final_verification_totals_reconcile(self, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        v = mm.verification()
        total = sum(a for _, _, a in MUK)
        assert (v["names_total"], v["names_matched"], v["names_unmatched"]) == (7, 7, 0)
        assert (v["rows_total"], v["rows_matched"], v["rows_unmatched"]) == (len(MUK), len(MUK), 0)
        assert (v["amount_total"], v["amount_attributed"], v["difference"]) == (total, total, 0)
        assert v["can_finalize"] and not v["blockers"]
        assert sum(e.amount for e in HistoricalBookEntry.query.filter_by(collection_type=CollectionType.MUKULULO)
                   .filter(HistoricalBookEntry.contributor_id.isnot(None))) == v["amount_attributed"]
        assert any("Official Mukululo totals" in n for n in v["notes"])        # the unattributed official remainder is explained
        login(client, "admin1")
        page = client.get(BASE + "/finalize").data.decode()
        assert 'id="v-unmatched-names">0<' in page and 'id="v-difference">UGX 0<' in page

    @pytest.mark.parametrize("user", ["dataentry1", "viewer1", "collector1"])
    def test_only_admin_can_finalize_or_open_any_migration_screen(self, client, db, admin_user, data_entry_user, viewer_user,
                                                                  collector_user, book, people, user):
        assign_everything(db, admin_user, people)
        login(client, user)
        for url in ("/", "/names/detail?name=Abbas", "/assigned", "/history", "/finalize", "/import", "/change?name=Abbas&from_id=1"):
            assert client.get(BASE + url).status_code == 403, url
        before = snapshot_source()
        for url, data in (("/finalize", {"confirm": "y"}), ("/assign/preview", {"names": ["Katete"], "c": people["bob"].id}),
                          ("/assign/confirm", {"names": ["Katete"], "c": people["bob"].id}), ("/change/preview", {}),
                          ("/change/confirm", {}), ("/import", {}), ("/import/confirm", {"payload": "{}"})):
            assert client.post(BASE + url, data=data).status_code == 403, url
        assert not mm.is_finalized() and snapshot_source() == before

    def test_anonymous_users_are_turned_away(self, client, db, book):
        assert client.get(BASE + "/").status_code in (401, 302)
        assert client.post(BASE + "/finalize", data={"confirm": "y"}).status_code in (401, 302)

    def test_finalizing_requires_explicit_confirmation(self, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        with pytest.raises(mm.MigrationError):
            mm.finalize(admin_user, False)
        login(client, "admin1")
        resp = client.post(BASE + "/finalize", data={"note": "x"}, follow_redirects=True)
        assert b"Tick the confirmation" in resp.data and not mm.is_finalized()
        assert b'id="finalize-btn"' in client.get(BASE + "/finalize").data
        assert client.post(BASE + "/finalize", data={"confirm": "y"}).status_code == 302 and mm.is_finalized()

    def test_finalization_preserves_all_history_and_makes_the_migration_read_only(self, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        entries, source, n_audit = HistoricalBookEntry.query.count(), snapshot_source(), audit_count(mm.ENTITY)
        mm.finalize(admin_user, True, "done")
        db.session.commit()
        assert mm.is_finalized() and mm.finalized_at() is not None
        assert HistoricalBookEntry.query.count() == entries
        assert [r[:12] for r in snapshot_source()] == [r[:12] for r in source]
        assert audit_count(mm.ENTITY) == n_audit + 1                                      # + the FINALIZE record
        assert db.session.get(type(book), book.id).status == BookBatchStatus.FINALIZED
        assert len(mm.assigned_groups()) == 7                                             # every attributed name preserved
        with pytest.raises(mm.MigrationError):
            mm.plan_assign(["Katete"], people["bob"].id)
        with pytest.raises(mm.MigrationError):
            mm.plan_change("unassign", "Abbas", people["abbas"].id)
        with pytest.raises(mm.MigrationError):
            mm.finalize(admin_user, True)
        login(client, "admin1")
        page = client.get(BASE + "/").data.decode()
        assert "finalized</strong> and read-only" in page and 'name="names"' not in page and "Assign Selected Names" not in page
        assert b"finalized-banner" in client.get(BASE + "/finalize").data and b"Unassign" not in client.get(BASE + "/assigned").data

    def test_contributor_reports_work_after_finalization_and_after_the_screen_is_disabled(self, app, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        mm.finalize(admin_user, True)
        db.session.commit()
        login(client, "admin1")
        page = f"/contributors/{people['abbas'].id}?year=2026"
        stmt = f"/reports/mukululo-statement/{people['abbas'].id}?year=2026"
        ok = lambda: ("UGX 62,000" in client.get(page).data.decode() and "UGX 62,000" in client.get(stmt).data.decode()
                      and b"Book name: Abbas" in client.get(stmt).data
                      and client.get(f"/reports/mukululo-statement/{people['abbas'].id}/pdf?year=2026").status_code == 200)
        assert ok()
        assert 'href="/migration/mukululo/"' in client.get("/admin/").data.decode()
        app.config["MUKULULO_MIGRATION_ENABLED"] = False                                  # switch the temporary screen off
        for url in ("/", "/assigned", "/history", "/finalize", "/import", "/names/detail?name=Abbas"):
            assert client.get(BASE + url).status_code == 404, url
        assert client.post(BASE + "/finalize", data={"confirm": "y"}).status_code == 404
        assert "/migration/mukululo/" not in client.get("/admin/").data.decode()
        assert ok()                                                                       # reports, names and totals unaffected
        assert {n["name"] for n in book_names_for(people["abbas"].id)} == set(ABBAS_NAMES)
        assert audit_count(mm.ENTITY) >= 8                                                # the audit data is still there
        assert "ABBAS TEST" in client.get(f"/contributors/{people['abbas'].id}").data.decode()

    def test_normal_live_mukululo_entry_still_works_after_finalization(self, client, db, admin_user, book, people):
        assign_everything(db, admin_user, people)
        mm.finalize(admin_user, True)
        db.session.commit()
        login(client, "admin1")
        resp = client.post("/collections/api/save-entry", json={"date": "2026-11-02", "collection_type": "MUKULULO",
                                                                "contributor_id": people["abbas"].id, "amount": "6,000"})
        assert resp.status_code == 200 and resp.get_json()["ok"]
        st = build_statement_for(people["abbas"], *Y)
        assert st.live_total == LIVE_ABBAS + 6000 and st.historical_total == ABBAS_AMOUNT and st.total == 68_000

    def test_batches_that_also_hold_friday_or_sunday_lines_block_a_mukululo_finalize(self, db, admin_user, book, people):
        hb.add_single_entry(book, raw(page="Book 2026", row="9999", d="2026-02-02", t="FRIDAY", name="Mixed Friday", amount="1000"),
                            admin_user, today=TODAY)
        assign_everything(db, admin_user, people)
        v = mm.verification()
        assert any("Friday/Sunday" in b for b in v["blockers"]) and not v["can_finalize"]

    def test_possible_duplicates_and_cutover_rows_still_block_like_the_existing_rules(self, db, admin_user, book, people):
        hb.add_single_entry(book, raw(page="Book 2026", row="9998", d="2026-01-02", t="MUKULULO", name="Abbas", amount="5000"),
                            admin_user, today=TODAY)                           # same date/name/amount as an existing row
        assign_everything(db, admin_user, people)
        v = mm.verification()
        assert any("possible duplicate" in b for b in v["blockers"]) and not v["can_finalize"]


# --- importing the reviewed workbook (real file shape, synthetic content) -----------------------------------

HDR = ("Source Line", "Raw Date", "Collection Date", "Type", "Book Name", "Amount (UGX)", "Raw Book Line", "Review Notes",
       "Import?", "System Contributor Match", "Match Confirmed?")


def row(line, d, t, name, amount, raw_line=None, review=None, flag="YES", raw_date="2nd/jan/26"):
    return (line, raw_date, date.fromisoformat(d), t, name, amount, raw_line or f"{name} - {amount}", review, flag, None, None)


def make_workbook(rows, sheet="Book Entries"):
    wb = openpyxl.Workbook()
    wb.active.title = "README"
    wb.active.append(["Synthetic workbook"])
    ws = wb.create_sheet(sheet)
    ws.append(HDR)
    for r in rows:
        ws.append(r)
    extra = wb.create_sheet("Mukululo Names")
    extra.append(["Book Name (exact spelling)", "Occurrences"])
    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    return bio


WORKBOOK_ROWS = [
    row(10, "2026-01-02", "MUKULULO", "Zed A", 5000, review="Header says 2nd/Jan/25; inferred 2026"),
    row(11, "2026-01-09", "MUKULULO", "Zed A", 5000),
    row(12, "2026-01-09", "MUKULULO", "ZED A", 2000),
    row(13, "2026-01-16", "MUKULULO", "Yara B", 7000),
    row(14, "2026-01-16", "FRIDAY", "Yara B", 3000),
    row(15, "2026-01-18", "SUNDAY", "Sun Only", 1000),
    row(16, "2026-01-23", "MUKULULO", "Dup Row", 250000, review="Possible duplicate exact repeated row", flag="NO"),
    row(17, "2026-02-06", "MUKULULO", "Nobody Sure", None, review="Amount unclear/missing", flag="REVIEW"),
    row(18, "2026-02-13", "OTHER", "Odd", 100),
]


class TestWorkbookImport:
    def test_reads_only_mukululo_and_reports_what_it_found(self):
        data = bw.read_workbook(make_workbook(WORKBOOK_ROWS))
        assert data.sheets == ["README", "Book Entries", "Mukululo Names"] and data.rows_in_sheet == 9
        assert data.other_type_rows == {"FRIDAY": 1, "SUNDAY": 1, "OTHER": 1}
        assert len(data.rows) == 5 and len(data.no_amount) == 1 and data.no_amount[0]["source_line"] == "17"
        assert data.raw_names == {"Zed A", "ZED A", "Yara B", "Dup Row", "Nobody Sure"}   # exact spellings, case kept
        assert data.names_needing_amount_only == {"Nobody Sure"}
        assert data.excluded == {"16": "Possible duplicate exact repeated row"}
        assert set(data.columns_used) >= {"source_line", "collection_date", "type", "book_name", "amount", "raw_line"}

    def test_rejects_a_file_that_is_not_the_expected_workbook(self):
        with pytest.raises(bw.WorkbookError):
            bw.read_workbook(io.BytesIO(b"not an xlsx"))
        with pytest.raises(bw.WorkbookError):
            bw.read_workbook(make_workbook([], sheet="Something Else"))

    def test_import_keeps_every_source_detail_creates_no_contributor_and_is_idempotent(self, db, admin_user, people):
        n_contrib = Contributor.query.count()
        data = bw.read_workbook(make_workbook(WORKBOOK_ROWS))
        s1 = bw.import_data(data, admin_user)
        db.session.commit()
        assert s1["added"] == 5 and s1["excluded_now"] == 1
        e = HistoricalBookEntry.query.filter_by(source_row="10").one()
        assert (e.book_name, e.amount, e.collection_date, e.raw_line, e.raw_date, e.source_page) == (
            "Zed A", 5000, date(2026, 1, 2), "Zed A - 5000", "2nd/jan/26", "Book 2026")
        assert e.review_note.startswith("Header says 2nd/Jan/25") and e.contributor_id is None and e.collection_type == CollectionType.MUKULULO
        dup = HistoricalBookEntry.query.filter_by(source_row="16").one()
        assert dup.excluded and "Possible duplicate" in dup.excluded_reason
        assert HistoricalBookEntry.query.filter(HistoricalBookEntry.collection_type != CollectionType.MUKULULO).count() == 0
        assert Contributor.query.count() == n_contrib and ContributionTransaction.query.count() == 0
        before = snapshot_source()
        s2 = bw.import_data(bw.read_workbook(make_workbook(WORKBOOK_ROWS)), admin_user)      # again: nothing new
        db.session.commit()
        assert s2["added"] == 0 and s2["skipped"] == 5 and snapshot_source() == before
        assert {g["name"] for g in mm.name_groups("all")} == {"Zed A", "ZED A", "Yara B"}        # the excluded row is not a match target

    def test_cli_dry_run_then_commit_is_idempotent(self, app, db, admin_user, tmp_path):
        path = tmp_path / "book.xlsx"
        path.write_bytes(make_workbook(WORKBOOK_ROWS).getvalue())
        runner = app.test_cli_runner()
        out = runner.invoke(args=["import-mukululo-book", str(path)])
        assert out.exit_code == 0 and "DRY RUN" in out.output and "Raw Mukululo names : 5" in out.output
        assert "NEEDS AMOUNT: line 17" in out.output and HistoricalBookEntry.query.count() == 0 and MukululoBookStaging.query.count() == 0
        assert runner.invoke(args=["import-mukululo-book", str(path), "--commit"]).exit_code == 1      # needs an Admin
        assert HistoricalBookEntry.query.count() == 0
        out = runner.invoke(args=["import-mukululo-book", str(path), "--commit", "--admin-username", "admin1"])
        assert out.exit_code == 0 and "IMPORTED: 5 new row(s)" in out.output and HistoricalBookEntry.query.count() == 5
        out = runner.invoke(args=["import-mukululo-book", str(path), "--commit", "--admin-username", "admin1"])
        assert "IMPORTED: 0 new row(s), 5 skipped" in out.output and HistoricalBookEntry.query.count() == 5

    def test_admin_ui_import_previews_then_imports(self, client, db, admin_user, data_entry_user):
        login(client, "dataentry1")
        assert client.get(BASE + "/import").status_code == 403
        client.get("/auth/logout")
        login(client, "admin1")
        resp = client.post(BASE + "/import", data={"file": (make_workbook(WORKBOOK_ROWS), "book.xlsx")},
                           content_type="multipart/form-data")
        html = resp.data.decode()
        assert resp.status_code == 200 and "import-preview" in html and "Book Entries" in html and "1 Mukululo row(s) have no readable amount" in html
        assert HistoricalBookEntry.query.count() == 0
        payload = htmllib.unescape(re.search(r'name="payload" value="([^"]*)"', html).group(1))
        assert client.post(BASE + "/import/confirm", data={"payload": payload}).status_code == 302
        assert HistoricalBookEntry.query.count() == 5
        assert "Zed A" in client.get(BASE + "/").data.decode()


# --- Needs Amount: rows whose amount could not be read (kept, never invented, never counted) -------------------

NEEDS_ROWS = [
    row(3001, "2026-02-20", "MUKULULO", "lOsT  Name", None, raw_line="lOsT Name - ??", review="Amount unclear/missing", flag="REVIEW",
        raw_date="20th/feb/26"),
    row(3002, "2026-03-20", "MUKULULO", "Abbas", None, raw_line="Abbas - smudged", review="Amount unclear/missing", flag="REVIEW"),
    row(3003, "2026-03-27", "FRIDAY", "Friday Missing", None, review="Amount unclear/missing"),
    row(3004, "2026-03-29", "SUNDAY", "Sunday Missing", None, review="Amount unclear/missing"),
]


@pytest.fixture()
def waiting(db, admin_user, book):
    """The synthetic workbook's amount-less rows imported through the real importer."""
    data = bw.read_workbook(make_workbook(NEEDS_ROWS))
    summary = bw.import_data(data, admin_user)
    db.session.commit()
    return summary


def staged(line):
    return MukululoBookStaging.query.filter_by(source_row=str(line)).one()


def resolve(client, line, amount, confirm="y"):
    data = {"amount": amount}
    if confirm:
        data["confirm"] = confirm
    return client.post(f"{BASE}/needs-amount/{staged(line).id}/resolve", data=data, follow_redirects=False)


class TestNeedsAmount:
    # 1-3: preserved, not counted, raw names intact
    def test_missing_amount_rows_are_preserved_in_staging_with_every_source_detail(self, db, admin_user, book, waiting):
        assert waiting["staged"] == 2 and MukululoBookStaging.query.count() == 2
        r = staged(3001)
        assert (r.status, r.amount, r.entry_id) == ("NEEDS_AMOUNT", None, None)
        assert (r.source_page, r.collection_date, r.raw_date, r.raw_line, r.review_note) == (
            "Book 2026", date(2026, 2, 20), "20th/feb/26", "lOsT Name - ??", "Amount unclear/missing")
        assert HistoricalBookEntry.query.filter_by(source_row="3001").count() == 0        # not a historical entry (no amount)

    def test_they_do_not_affect_any_total_before_resolution(self, client, db, admin_user, accounting_world, people, waiting):
        login(client, "admin1")
        base = mm.progress()
        assert (base["rows_total"], base["amount_total"], base["unresolved_rows"]) == (len(MUK), sum(a for _, _, a in MUK), 2)
        assert "lOsT Name" not in {g["name"] for g in mm.name_groups("all")}               # not in the matching pool yet
        assert (db.session.query(db.func.sum(HistoricalBookEntry.amount))
                .filter(HistoricalBookEntry.collection_type == CollectionType.MUKULULO).scalar()) == sum(a for _, _, a in MUK)
        st = build_statement_for(people["abbas"], *Y)
        assert st.historical_total == 0 and st.total == LIVE_ABBAS                         # nothing attributed, nothing added

    def test_the_raw_name_is_preserved_exactly_as_transcribed(self, client, db, admin_user, waiting):
        assert staged(3001).book_name == "lOsT Name"                                       # case kept, only whitespace collapsed
        login(client, "admin1")
        html = client.get(BASE + "/needs-amount").data.decode()
        assert "lOsT Name" in html and "20th/feb/26" in html and "lOsT Name - ??" in html and "Amount unclear/missing" in html
        assert "source line 3001" in html and "20 Feb 2026" in html

    def test_reimporting_the_workbook_adds_no_second_staging_row(self, db, admin_user, waiting):
        again = bw.import_data(bw.read_workbook(make_workbook(NEEDS_ROWS)), admin_user)
        db.session.commit()
        assert again["staged"] == 0 and again["staged_existing"] == 2 and MukululoBookStaging.query.count() == 2

    # 4-5: Admin enters the amount, row becomes a normal historical Mukululo entry
    def test_admin_enters_the_real_amount_and_the_row_becomes_a_normal_historical_entry(self, client, db, admin_user, people, waiting):
        login(client, "admin1")
        n_contrib, n_txn = Contributor.query.count(), ContributionTransaction.query.count()
        assert resolve(client, 3001, "25,000").status_code == 302
        r = staged(3001)
        assert (r.status, r.amount, r.resolved_by_id) == ("RESOLVED", 25_000, admin_user.id) and r.resolved_at
        e = db.session.get(HistoricalBookEntry, r.entry_id)
        assert (e.collection_type, e.book_name, e.amount, e.collection_date, e.source_page, e.source_row) == (
            CollectionType.MUKULULO, "lOsT Name", 25_000, date(2026, 2, 20), "Book 2026", "3001")
        assert (e.raw_line, e.raw_date, e.review_note) == ("lOsT Name - ??", "20th/feb/26", "Amount unclear/missing")
        assert e.contributor_id is None and e.match_source is None and not e.excluded      # NOT matched automatically
        assert e.batch.name == bw.DEFAULT_BATCH_NAME and e.batch.status == BookBatchStatus.DRAFT
        assert Contributor.query.count() == n_contrib and ContributionTransaction.query.count() == n_txn

    @pytest.mark.parametrize("amount", ["", "abc", "0", "-5", "1.5", "12 000x"])
    def test_an_invalid_amount_is_refused_and_nothing_changes(self, client, db, admin_user, waiting, amount):
        login(client, "admin1")
        resp = resolve(client, 3001, amount)
        assert resp.status_code == 302 and staged(3001).status == "NEEDS_AMOUNT" and staged(3001).amount is None
        assert HistoricalBookEntry.query.filter_by(source_row="3001").count() == 0

    def test_the_confirmation_is_required(self, client, db, admin_user, waiting):
        login(client, "admin1")
        resolve(client, 3001, "5000", confirm=None)
        assert staged(3001).status == "NEEDS_AMOUNT" and HistoricalBookEntry.query.filter_by(source_row="3001").count() == 0

    def test_a_resolved_row_cannot_be_resolved_twice(self, client, db, admin_user, waiting):
        mm.resolve_amount(staged(3001).id, "5000", admin_user, True)
        db.session.commit()
        with pytest.raises(mm.MigrationError):
            mm.resolve_amount(staged(3001).id, "9000", admin_user, True)
        assert HistoricalBookEntry.query.filter_by(source_row="3001").one().amount == 5000
        assert bw.import_data(bw.read_workbook(make_workbook(NEEDS_ROWS)), admin_user)["staged"] == 0   # not re-staged
        db.session.commit()
        assert HistoricalBookEntry.query.filter_by(source_row="3001").count() == 1

    # 6-8: joins the normal workflow, can be assigned, shows on the contributor report
    def test_the_resolved_name_appears_in_the_normal_unmatched_pool(self, client, db, admin_user, people, waiting):
        login(client, "admin1")
        assert "lOsT Name" not in listed_names(client)
        mm.resolve_amount(staged(3001).id, "25000", admin_user, True)
        db.session.commit()
        assert "lOsT Name" in listed_names(client) and mm.progress()["names_unmatched"] == 8
        assert mm.progress()["unresolved_rows"] == 1

    def test_a_resolved_row_under_an_already_matched_name_is_not_auto_matched(self, db, admin_user, people, waiting):
        assign(db, admin_user, ["Abbas"], people["abbas"])
        mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        db.session.commit()
        new = HistoricalBookEntry.query.filter_by(source_row="3002").one()
        assert new.contributor_id is None                                                  # the Admin still decides
        g = next(g for g in mm.name_groups("unmatched") if g["name"] == "Abbas")
        assert (g["unmatched_rows"], g["unmatched_amount"], g["matched_rows"]) == (1, 4000, 3)

    def test_it_can_be_assigned_to_an_existing_live_contributor_and_the_report_shows_date_and_amount(
            self, client, db, admin_user, people, waiting):
        mm.resolve_amount(staged(3001).id, "25000", admin_user, True)
        mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        db.session.commit()
        n = Contributor.query.count()
        assign(db, admin_user, ["lOsT Name"], people["bob"])
        assign(db, admin_user, ABBAS_NAMES, people["abbas"])
        assign(db, admin_user, KATETE_NAMES, people["katete"])
        assign(db, admin_user, ["ABBAS TEST"], people["abbas"])
        assert Contributor.query.count() == n
        mm.finalize(admin_user, True)
        db.session.commit()
        st = build_statement_for(people["bob"], *Y)
        line = [l for l in st.lines if l.book_name == "lOsT Name"]
        assert len(line) == 1 and (line[0].date, line[0].amount) == (date(2026, 2, 20), 25_000)
        assert st.historical_total == 25_000
        login(client, "admin1")
        html = client.get(f"/contributors/{people['bob'].id}").data.decode()
        assert "20 Feb 2026" in html and "25,000" in html and "lOsT Name" in html

    # 9-11: finalization rule, exclusion, audit
    def test_finalization_is_blocked_while_unresolved_rows_remain_even_at_zero_unmatched_names(self, client, db, admin_user, people, waiting):
        assign_everything(db, admin_user, people)
        v = mm.verification()
        assert v["names_unmatched"] == 0 and v["unresolved_rows"] == 2 and not v["can_finalize"]
        assert any("still need an amount" in b and "3001" in b for b in v["blockers"])
        with pytest.raises(mm.MigrationError):
            mm.finalize(admin_user, True)
        login(client, "admin1")
        page = client.post(BASE + "/finalize", data={"confirm": "y"}, follow_redirects=True).data.decode()
        assert "still need an amount" in page and not mm.is_finalized() and 'id="finalize-btn"' not in page
        assert 'id="v-unresolved-rows"' in page and "lOsT Name" in page                    # listed clearly

    def test_admin_can_explicitly_exclude_an_unrecoverable_row_with_a_reason(self, client, db, admin_user, people, waiting):
        login(client, "admin1")
        url = f"{BASE}/needs-amount/{staged(3001).id}/exclude"
        for bad in ({"reason": "", "confirm": "y"}, {"reason": "ok", "confirm": "y"}, {"reason": "Page torn, unreadable", }):
            client.post(url, data=bad)
            assert staged(3001).status == "NEEDS_AMOUNT"                                   # reason + confirmation both required
        assert client.post(url, data={"reason": "Page torn, unreadable", "confirm": "y"}).status_code == 302
        r = staged(3001)
        assert (r.status, r.exclusion_reason, r.excluded_by_id, r.amount, r.entry_id) == (
            "EXCLUDED", "Page torn, unreadable", admin_user.id, None, None) and r.excluded_at
        assert HistoricalBookEntry.query.filter_by(source_row="3001").count() == 0         # never counted, never an entry
        assert "lOsT Name" not in {g["name"] for g in mm.name_groups("all")}
        mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        db.session.commit()
        assign_everything(db, admin_user, people)
        v = mm.verification()
        assert v["unresolved_rows"] == 0 and v["excluded_unresolved_rows"] == 1
        # the row stays visible on the verification screen after exclusion
        page = client.get(BASE + "/finalize").data.decode()
        assert "Page torn, unreadable" in page and 'id="v-excluded-list"' in page

    def test_exclusion_and_resolution_are_audited_and_stay_in_the_history(self, client, db, admin_user, people, waiting):
        login(client, "admin1")
        mm.exclude_unresolved(staged(3001).id, "Page torn, unreadable", admin_user, True)
        mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        db.session.commit()
        events = {}
        for a in AuditLog.query.filter_by(entity_type=mm.ENTITY_STAGING).all():
            events.setdefault(__import__("json").loads(a.after_json)["event"], []).append(a)
        assert set(events) == {"STAGED_NO_AMOUNT", "EXCLUDE_UNRESOLVED", "RESOLVE_AMOUNT"}
        ex = events["EXCLUDE_UNRESOLVED"][0]
        assert ex.reason == "Page torn, unreadable" and ex.user_id == admin_user.id and ex.entity_id == staged(3001).id
        rs = events["RESOLVE_AMOUNT"][0]
        assert '"amount": 4000' in rs.after_json and rs.user_id == admin_user.id and rs.timestamp
        assert AuditLog.query.filter_by(entity_type=hb.ENTITY_ENTRY, entity_id=staged(3002).entry_id).count() >= 1
        page = client.get(BASE + "/history").data.decode()
        assert "EXCLUDE_UNRESOLVED" in page and "Page torn, unreadable" in page and "RESOLVE_AMOUNT" in page

    def test_an_excluded_row_can_be_restored_and_it_is_audited(self, db, admin_user, waiting):
        mm.exclude_unresolved(staged(3001).id, "Page torn, unreadable", admin_user, True)
        mm.restore_unresolved(staged(3001).id, admin_user)
        db.session.commit()
        r = staged(3001)
        assert r.status == "NEEDS_AMOUNT" and r.exclusion_reason is None
        assert AuditLog.query.filter_by(entity_type=mm.ENTITY_STAGING, entity_id=r.id).count() == 3

    # 12: Mukululo only
    def test_friday_and_sunday_rows_without_an_amount_never_enter_the_workflow(self, client, db, admin_user, waiting):
        assert {r.book_name for r in MukululoBookStaging.query.all()} == {"lOsT Name", "Abbas"}
        assert bw.read_workbook(make_workbook(NEEDS_ROWS)).other_type_rows == {"FRIDAY": 1, "SUNDAY": 1}
        login(client, "admin1")
        for url in ("/needs-amount", "/needs-amount?f=all", "/", "/finalize"):
            page = client.get(BASE + url).data.decode()
            assert "Friday Missing" not in page and "Sunday Missing" not in page

    # 13-14: accounting and cutover untouched
    @pytest.mark.parametrize("step", ["stage", "resolve", "exclude", "assign", "finalize"])
    def test_official_historical_and_agm_cutover_figures_never_move(self, client, db, admin_user, accounting_world, people, book, step):
        login(client, "admin1")
        before = accounting(client)
        stmts = lambda: {k: (s.historical_total, s.live_total, s.total, len(s.lines))
                         for k, c in people.items() for s in [build_statement_for(c, *Y)]}
        stmt_before = stmts()
        bw.import_data(bw.read_workbook(make_workbook(NEEDS_ROWS)), admin_user)
        if step in ("resolve", "assign", "finalize"):
            mm.resolve_amount(staged(3001).id, "25000", admin_user, True)
            mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        if step == "exclude":
            mm.exclude_unresolved(staged(3001).id, "Page torn, unreadable", admin_user, True)
        if step in ("assign", "finalize"):
            assign(db, admin_user, ["lOsT Name"], people["bob"])
        if step == "finalize":
            assign(db, admin_user, ABBAS_NAMES, people["abbas"])
            assign(db, admin_user, KATETE_NAMES, people["katete"])
            assign(db, admin_user, ["ABBAS TEST"], people["abbas"])
            mm.finalize(admin_user, True)
        db.session.commit()
        assert accounting(client) == before                                              # official totals, banking, use, Daily Close...
        after = stmts()
        if step in ("stage", "resolve", "exclude"):
            assert after == stmt_before                                                  # nothing attributed yet: nothing is counted
        elif step == "assign":                                                           # a confirmed assignment counts at once, once
            assert after["bob"] == (25_000, 0, 25_000, 1) and after["abbas"] == stmt_before["abbas"]
        else:                                                                            # finalized: exactly the attributed rows, once
            assert after["bob"][0] == 25_000 and after["abbas"][1] == LIVE_ABBAS         # live untouched; no double count
            assert after["abbas"][2] == after["abbas"][0] + after["abbas"][1]

    # permissions, read-only
    @pytest.mark.parametrize("user", ["dataentry1", "viewer1", "collector1"])
    def test_only_admin_can_see_or_change_needs_amount(self, client, db, admin_user, data_entry_user, viewer_user, collector_user, waiting, user):
        login(client, user)
        rid = staged(3001).id
        assert client.get(BASE + "/needs-amount").status_code == 403
        assert client.get(f"{BASE}/needs-amount/{rid}").status_code == 403
        for action, data in (("resolve", {"amount": "5000", "confirm": "y"}), ("exclude", {"reason": "Page torn, unreadable", "confirm": "y"}),
                             ("restore", {})):
            assert client.post(f"{BASE}/needs-amount/{rid}/{action}", data=data).status_code == 403
        assert staged(3001).status == "NEEDS_AMOUNT"

    def test_a_finalized_migration_is_read_only_for_needs_amount(self, db, admin_user, people, waiting):
        mm.resolve_amount(staged(3001).id, "25000", admin_user, True)
        mm.exclude_unresolved(staged(3002).id, "Page torn, unreadable", admin_user, True)
        assign_everything(db, admin_user, people)
        assign(db, admin_user, ["lOsT Name"], people["bob"])
        mm.finalize(admin_user, True)
        db.session.commit()
        with pytest.raises(mm.MigrationError):
            mm.restore_unresolved(staged(3002).id, admin_user)
        with pytest.raises(mm.MigrationError):
            mm.exclude_unresolved(staged(3002).id, "Another reason", admin_user, True)

    def test_the_verification_screen_shows_every_required_count(self, client, db, admin_user, people, waiting):
        login(client, "admin1")
        mm.resolve_amount(staged(3002).id, "4000", admin_user, True)
        mm.exclude_unresolved(staged(3001).id, "Page torn, unreadable", admin_user, True)
        assign_everything(db, admin_user, people)                   # includes the newly resolved Abbas row
        v = mm.verification()
        assert (v["source_rows"], v["rows_total"], v["excluded_rows"], v["unresolved_rows"], v["excluded_unresolved_rows"]) == (
            len(MUK) + 1 + 1, len(MUK) + 1, 0, 0, 1)
        assert v["official_remainder"] == v["official_total"] - v["official_attributed"] and v["can_finalize"]
        page = client.get(BASE + "/finalize").data.decode()
        for marker in ("v-source-rows", "v-valid-rows", "v-excluded-rows", "v-unresolved-rows", "v-excluded-unresolved",
                       "v-unmatched-names", "v-official", "v-remainder"):
            assert f'id="{marker}"' in page

    def test_the_existing_repeated_row_keeps_its_duplicate_handling(self, db, admin_user, book, waiting):
        data = bw.read_workbook(make_workbook(WORKBOOK_ROWS + NEEDS_ROWS))
        bw.import_data(data, admin_user)
        db.session.commit()
        dup = HistoricalBookEntry.query.filter_by(source_row="16").one()
        assert dup.excluded and dup.amount == 250_000 and "Possible duplicate" in dup.excluded_reason and dup.contributor_id is None
        assert MukululoBookStaging.query.filter_by(source_row="16").count() == 0           # an excluded duplicate is not "unresolved"

    def test_the_staging_table_cannot_hold_a_zero_or_negative_amount(self, db, admin_user, waiting):
        from sqlalchemy.exc import IntegrityError
        staged(3001).amount = 0
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
