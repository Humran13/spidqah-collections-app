"""Historical book detail: non-posting attribution layer.

Synthetic data only. Nothing here may resemble real contributors/amounts.
"""
import io
import json
import re
from datetime import date

import pytest

from app.extensions import db as _db
from app.models import (
    AuditLog,
    BankAccount,
    BankAdjustment,
    BankDeposit,
    BankReconciliation,
    BookBatchStatus,
    CollectionSession,
    CollectionType,
    ContributionTransaction,
    Contributor,
    FundType,
    HistoricalBookAlias,
    HistoricalBookEntry,
    HistoricalCashMovement,
    HistoricalOfficialMonthlyTotal,
    UserRole,
)
from app.services import historical_book as hb
from app.services.banking import awaiting_banking
from app.services.pooled_cash import overall_awaiting_banking
from app.services.totals import collected_fund_total_all_time, month_official_total
from tests.conftest import login, make_user

TODAY = date(2026, 12, 8)          # fixed "today" for service-level validation
GO_LIVE = date(2026, 9, 18)        # set by conftest


@pytest.fixture()
def people(db, admin_user):
    out = {}
    for key, name in (("ann", "ANN SYNTHETIC"), ("anne", "ANNE SYNTHETIC"), ("bob", "BOB SAMPLE")):
        c = Contributor(name=name, name_normalized=Contributor.normalize(name), created_by_id=admin_user.id)
        db.session.add(c)
        out[key] = c
    db.session.commit()
    return out


@pytest.fixture()
def official(db, admin_user):
    row = HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=1_000_000, friday_total=300_000,
                                         sunday_total=200_000, locked=True, created_by_id=admin_user.id)
    db.session.add(row)
    db.session.commit()
    return row


@pytest.fixture()
def batch(db, admin_user):
    b = hb.create_batch("Synthetic batch", "test", admin_user)
    db.session.commit()
    return b


def raw(page="S1", row="1", d="2026-01-04", t="MUKULULO", name="EXAMPLE A", amount="10000", **kw):
    r = {"source_page": page, "source_row": row, "collection_date": d, "collection_type": t,
         "book_name": name, "amount": amount, "reported_date": "", "note": ""}
    r.update(kw)
    return r


def add(batch, admin_user, **kw):
    return hb.add_single_entry(batch, raw(**kw), admin_user, today=TODAY)


def fingerprint(client=None):
    """Every accounting figure the historical layer must never touch."""
    fp = {
        "txns": [(t.id, t.date, t.collection_type.value, t.contributor_id, t.amount, t.status.value)
                 for t in ContributionTransaction.query.order_by(ContributionTransaction.id)],
        "official": [(r.year, r.month, r.mukululo_total, r.friday_total, r.sunday_total,
                      r.historical_issued_allocated, r.locked) for r in HistoricalOfficialMonthlyTotal.query.all()],
        "cash": HistoricalCashMovement.query.count(),
        "deposits": [(d.id, d.amount, d.fund.value) for d in BankDeposit.query.all()],
        "adjustments": BankAdjustment.query.count(),
        "recons": BankReconciliation.query.count(),
        "sessions": [(s.date, s.mukululo_system_total, s.friday_system_total, s.sunday_system_total,
                      s.physical_cash_counted) for s in CollectionSession.query.all()],
        "accounts": [(a.id, a.opening_balance) for a in BankAccount.query.all()],
        "official_months": {(y, m, ct.value): month_official_total(y, m, ct)
                            for y in (2026,) for m in range(1, 13) for ct in CollectionType},
        "collected": {f.value: collected_fund_total_all_time(f) for f in FundType},
        "awaiting": {f.value: awaiting_banking(f) for f in FundType},
        "pooled_awaiting": overall_awaiting_banking(),
    }
    if client is not None:
        for key, url in (("dash", "/"), ("daily_recon", "/reports/daily-reconciliation?format=csv&year=2026"),
                         ("monthly", "/reports/monthly?format=csv&year=2026"),
                         ("awaiting_rpt", "/reports/awaiting-banking")):
            html = client.get(url).data.decode()
            fp[key] = re.sub(r'content="[^"]*csrf[^"]*"|name="csrf-token" content="[^"]*"', "", html)
    return fp


def login_admin(client):
    login(client, "admin1")


# --- 1/2/6: entries exist unmatched; no auto / fuzzy matching ------------------------------------------

class TestNoAutomaticMatching:
    def test_entry_exists_without_contributor(self, db, admin_user, batch):
        e = add(batch, admin_user)
        db.session.commit()
        assert e.contributor_id is None and not e.is_matched

    def test_exact_name_equal_to_contributor_is_still_not_auto_matched(self, db, admin_user, batch, people):
        e = add(batch, admin_user, name="ANN SYNTHETIC")
        db.session.commit()
        assert e.contributor_id is None

    def test_similar_names_do_not_auto_match(self, db, admin_user, batch, people):
        hb.match_entry(add(batch, admin_user, row="1", name="ANN S"), people["ann"], admin_user, remember=True)
        e2 = add(batch, admin_user, row="2", name="ANN SYNTHETI")     # near-identical text
        e3 = add(batch, admin_user, row="3", name="ANNE S")
        db.session.commit()
        assert e2.contributor_id is None and e3.contributor_id is None
        assert hb.alias_suggestions([e2, e3]) == {}          # no fuzzy suggestion either

    def test_import_never_creates_contributors(self, db, admin_user, batch):
        before = Contributor.query.count()
        hb.commit_import(batch, [raw(row=str(i), name=f"NOBODY {i}") for i in range(5)], admin_user, today=TODAY)
        db.session.commit()
        assert Contributor.query.count() == before

    def test_normalisation_is_case_and_whitespace_only(self):
        assert hb.normalize_book_name("  ann   s ") == "ANN S"
        assert hb.normalize_book_name("ANN S") != hb.normalize_book_name("ANN SY")


# --- 3/4/5/41: manual matching, change, alias, audit -----------------------------------------------

class TestManualMatching:
    def test_admin_matches_entry(self, db, admin_user, batch, people):
        e = add(batch, admin_user)
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        db.session.commit()
        assert e.contributor_id == people["ann"].id and e.match_source == "MANUAL"
        assert e.matched_by_id == admin_user.id

    def test_match_can_be_changed_and_is_audited(self, db, admin_user, batch, people):
        e = add(batch, admin_user)
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.match_entry(e, people["anne"], admin_user, remember=False)
        db.session.commit()
        assert e.contributor_id == people["anne"].id
        logs = AuditLog.query.filter_by(entity_type="HistoricalBookEntry", entity_id=e.id).all()
        matches = [json.loads(l.after_json) for l in logs if l.after_json and '"MATCH"' in l.after_json]
        assert [m["contributor_id"] for m in matches] == [people["ann"].id, people["anne"].id]
        second = [l for l in logs if l.after_json and f'"contributor_id": {people["anne"].id}' in l.after_json][0]
        assert json.loads(second.before_json)["contributor_id"] == people["ann"].id
        assert second.user_id == admin_user.id and second.timestamp is not None

    def test_unmatch_is_audited(self, db, admin_user, batch, people):
        e = add(batch, admin_user)
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.unmatch_entry(e, admin_user)
        db.session.commit()
        assert e.contributor_id is None
        assert any('"UNMATCH"' in (l.after_json or "") for l in AuditLog.query.filter_by(entity_type="HistoricalBookEntry"))

    def test_cannot_match_inactive_or_merged_contributor(self, db, admin_user, batch, people):
        e = add(batch, admin_user)
        people["bob"].active = False
        db.session.commit()
        with pytest.raises(hb.HistoricalBookError):
            hb.match_entry(e, people["bob"], admin_user)

    def test_confirmed_alias_is_remembered_as_suggestion_only(self, db, admin_user, batch, people):
        e1 = add(batch, admin_user, row="1", name="Ann  s")
        hb.match_entry(e1, people["ann"], admin_user, remember=True)
        e2 = add(batch, admin_user, row="2", name="ANN S")      # same text, different case/spacing
        db.session.commit()
        alias = HistoricalBookAlias.query.one()
        assert alias.contributor_id == people["ann"].id
        assert e2.contributor_id is None                        # NOT silently attributed
        assert hb.alias_suggestions([e2])[e2.id].id == alias.id
        hb.confirm_alias_suggestion(e2, admin_user)
        db.session.commit()
        assert e2.contributor_id == people["ann"].id and e2.match_source == "ALIAS"

    def test_apply_same_matches_only_exact_same_name(self, db, admin_user, batch, people):
        e1 = add(batch, admin_user, row="1", name="TWIN")
        e2 = add(batch, admin_user, row="2", name="TWIN", d="2026-01-11")
        e3 = add(batch, admin_user, row="3", name="TWINS")
        n = hb.match_entry(e1, people["ann"], admin_user, remember=False, apply_same=True)
        db.session.commit()
        assert n == 2 and e2.contributor_id == people["ann"].id and e3.contributor_id is None

    def test_alias_edit_repoints_only_draft_alias_matches_and_audits(self, db, admin_user, batch, people):
        e1 = add(batch, admin_user, row="1", name="LBL")
        hb.match_entry(e1, people["ann"], admin_user, remember=True)
        e2 = add(batch, admin_user, row="2", name="LBL", d="2026-01-11")
        hb.confirm_alias_suggestion(e2, admin_user)
        alias = HistoricalBookAlias.query.one()
        moved = hb.update_alias(alias, people["bob"], admin_user, repoint=True)
        db.session.commit()
        assert moved == 1
        assert e1.contributor_id == people["ann"].id            # hand-matched row untouched
        assert e2.contributor_id == people["bob"].id            # alias-matched draft row followed
        assert any(l.entity_type == "HistoricalBookAlias" for l in AuditLog.query.all())

    def test_alias_removal_keeps_existing_attribution(self, db, admin_user, batch, people):
        e = add(batch, admin_user, name="LBL")
        hb.match_entry(e, people["ann"], admin_user, remember=True)
        hb.delete_alias(HistoricalBookAlias.query.one(), admin_user)
        db.session.commit()
        assert HistoricalBookAlias.query.count() == 0 and e.contributor_id == people["ann"].id

    def test_editing_book_name_clears_stale_match(self, db, admin_user, batch, people):
        e = add(batch, admin_user, name="OLD NAME")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.update_entry(e, raw(name="NEW NAME"), admin_user, today=TODAY)
        db.session.commit()
        assert e.contributor_id is None


# --- 7-11: non-posting guarantee --------------------------------------------------------------------------------

class TestFinancialIntegrity:
    def test_import_match_finalize_leave_every_accounting_figure_unchanged(self, client, db, admin_user, batch,
                                                                           people, official):
        # Some live activity + a deposit + a daily close so there is something to compare against.
        bank = BankAccount.query.filter_by(fund_type=FundType.MUKULULO).first()
        db.session.add_all([
            ContributionTransaction(date=date(2026, 9, 20), collection_type=CollectionType.MUKULULO,
                                    contributor_id=people["bob"].id, amount=7000, created_by_id=admin_user.id),
            BankDeposit(deposit_date=date(2026, 9, 21), fund=FundType.MUKULULO, bank_account_id=bank.id,
                        amount=3000, created_by_id=admin_user.id),
            CollectionSession(date=date(2026, 9, 20), mukululo_system_total=7000, physical_cash_counted=7000,
                              created_by_id=admin_user.id),
        ])
        db.session.commit()
        login_admin(client)
        before = fingerprint(client)

        rows = [raw(row=str(i), name=f"NAME {i}", amount=str(1000 * (i + 1)), t=t)
                for i, t in enumerate(["MUKULULO", "FRIDAY", "SUNDAY", "MUKULULO"])]
        hb.commit_import(batch, rows, admin_user, today=TODAY)
        db.session.commit()
        for e in HistoricalBookEntry.query.all():
            hb.match_entry(e, people["ann"], admin_user, remember=True)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()

        assert fingerprint(client) == before

    def test_import_creates_no_contribution_transaction(self, db, admin_user, batch):
        n = ContributionTransaction.query.count()
        hb.commit_import(batch, [raw(row=str(i), name=f"N{i}") for i in range(4)], admin_user, today=TODAY)
        db.session.commit()
        assert ContributionTransaction.query.count() == n and HistoricalBookEntry.query.count() == 4

    def test_book_entries_are_not_read_by_accounting_modules(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parent.parent / "app"
        for rel in ("services/totals.py", "services/banking.py", "services/daily_close.py",
                    "services/daily_reconciliation.py", "services/pooled_cash.py"):
            text = (root / rel).read_text(encoding="utf-8")
            assert "HistoricalBook" not in text and "historical_book" not in text, rel


# --- 12/13: duplicates -----------------------------------------------------------------------------------------------

class TestDuplicateProtection:
    def test_same_source_record_cannot_be_imported_twice(self, db, admin_user, batch):
        rows = [raw(row="1"), raw(row="2", name="OTHER")]
        first = hb.commit_import(batch, rows, admin_user, today=TODAY)
        second = hb.commit_import(batch, rows, admin_user, today=TODAY)
        db.session.commit()
        assert first["added"] == 2 and second["added"] == 0 and second["skipped"] == 2
        assert HistoricalBookEntry.query.count() == 2

    def test_reimport_into_another_batch_is_also_blocked(self, db, admin_user, batch):
        hb.commit_import(batch, [raw(row="1")], admin_user, today=TODAY)
        other = hb.create_batch("Second", None, admin_user)
        res = hb.commit_import(other, [raw(row="1")], admin_user, today=TODAY)
        db.session.commit()
        assert res["added"] == 0 and res["skipped"] == 1

    def test_same_content_from_different_source_is_flagged_not_removed(self, db, admin_user, batch):
        a = add(batch, admin_user, page="P1", row="1")
        b = add(batch, admin_user, page="P2", row="9")            # same date/type/name/amount
        db.session.commit()
        assert HistoricalBookEntry.query.count() == 2             # nothing silently deleted
        flags = hb.entry_flags([a, b])
        assert "POSSIBLE_DUPLICATE" in flags[a.id] and "POSSIBLE_DUPLICATE" in flags[b.id]

    def test_possible_duplicate_blocks_finalize_until_admin_decides(self, db, admin_user, batch):
        a = add(batch, admin_user, page="P1", row="1")
        b = add(batch, admin_user, page="P2", row="9")
        db.session.commit()
        assert any("duplicate" in x for x in hb.finalize_check(batch)["blockers"])
        hb.mark_duplicate_reviewed(a, admin_user)
        hb.mark_duplicate_reviewed(b, admin_user)
        db.session.commit()
        assert not hb.finalize_check(batch)["blockers"]

    def test_excluding_one_resolves_the_pair(self, db, admin_user, batch):
        add(batch, admin_user, page="P1", row="1")
        b = add(batch, admin_user, page="P2", row="9")
        hb.set_excluded(b, True, "repeated page", admin_user)
        db.session.commit()
        assert not hb.finalize_check(batch)["blockers"]

    def test_blank_row_identical_lines_in_one_file_are_both_kept_and_flagged(self, db, admin_user, batch):
        rows = [raw(row=""), raw(row="")]
        res = hb.commit_import(batch, rows, admin_user, today=TODAY)
        again = hb.commit_import(batch, rows, admin_user, today=TODAY)
        db.session.commit()
        assert res["added"] == 2 and again["added"] == 0 and res["possible_duplicates"] == 2

    def test_invalid_rows_are_reported_and_not_imported(self, db, admin_user, batch):
        rows = [raw(amount="12.50"), raw(t="MONDAY", row="2"), raw(d="08/01/2026", row="3"),
                raw(d="2030-01-01", row="4"), raw(name="", row="5"), raw(amount="-5", row="6"),
                raw(row="7", name="GOOD")]
        res = hb.commit_import(batch, rows, admin_user, today=TODAY)
        db.session.commit()
        assert res["errors"] == 6 and res["added"] == 1


# --- 14-18: reconciliation ------------------------------------------------------------------------------------------------

class TestReconciliation:
    def _rec(self, year=2026):
        return {(r["month"], r["type"]): r for r in hb.reconcile(year=year)}

    def test_each_collection_type_reconciles_separately(self, db, admin_user, batch, people, official):
        for i, (t, amt) in enumerate((("MUKULULO", 600_000), ("FRIDAY", 300_000), ("SUNDAY", 50_000))):
            e = add(batch, admin_user, row=str(i), name=f"N{i}", t=t, amount=str(amt))
            hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        rec = self._rec()
        assert rec[(1, CollectionType.MUKULULO)]["attributed"] == 600_000
        assert rec[(1, CollectionType.MUKULULO)]["difference"] == 400_000
        assert rec[(1, CollectionType.FRIDAY)]["status"] == "RECONCILED"
        assert rec[(1, CollectionType.SUNDAY)]["difference"] == 150_000
        assert rec[(1, CollectionType.SUNDAY)]["status"] == "PARTIAL"

    def test_non_zero_difference_is_preserved_and_official_total_untouched(self, db, admin_user, batch, people, official):
        e = add(batch, admin_user, amount="970000")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        check = hb.finalize_check(batch)
        assert check["needs_ack"]
        with pytest.raises(hb.HistoricalBookError):
            hb.finalize_batch(batch, admin_user, acknowledged=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True, note="30,000 unattributed")
        db.session.commit()
        row = self._rec()[(1, CollectionType.MUKULULO)]
        assert row["official"] == 1_000_000 and row["attributed"] == 970_000 and row["difference"] == 30_000
        _db.session.refresh(official)
        assert official.mukululo_total == 1_000_000

    def test_no_contributor_is_invented_for_unattributed_money(self, db, admin_user, batch, people, official):
        before = Contributor.query.count()
        e = add(batch, admin_user, amount="500000")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        assert Contributor.query.count() == before
        assert db.session.query(_db.func.sum(HistoricalBookEntry.amount)).scalar() == 500_000   # not topped up to 1,000,000

    def test_unmatched_entries_are_counted_but_never_attributed(self, db, admin_user, batch, people, official):
        add(batch, admin_user, row="1", amount="100000")
        m = add(batch, admin_user, row="2", name="MATCHED", amount="200000")
        hb.match_entry(m, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        row = self._rec()[(1, CollectionType.MUKULULO)]
        assert row["attributed"] == 200_000 and row["unmatched_n"] == 1 and row["unmatched_amount"] == 100_000
        assert row["status"] == "REVIEW"

    def test_draft_matches_do_not_count_as_attributed(self, db, admin_user, batch, people, official):
        e = add(batch, admin_user, amount="400000")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        db.session.commit()
        row = self._rec()[(1, CollectionType.MUKULULO)]
        assert row["attributed"] == 0 and row["pending"] == 400_000

    def test_over_attribution_is_review_not_error(self, db, admin_user, batch, people, official):
        e = add(batch, admin_user, amount="1200000")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        assert self._rec()[(1, CollectionType.MUKULULO)]["status"] == "REVIEW"


# --- 19/20: cutover ------------------------------------------------------------------------------------------------------------------------

class TestCutover:
    def test_pre_go_live_batch_can_be_finalized(self, db, admin_user, batch, people, official):
        e = add(batch, admin_user, d="2026-09-17")
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        assert batch.status == BookBatchStatus.FINALIZED and batch.finalized_by_id == admin_user.id

    def test_on_or_after_go_live_is_flagged_and_blocks_finalize(self, db, admin_user, batch):
        e = add(batch, admin_user, d="2026-09-18")
        db.session.commit()
        assert "CUTOVER" in hb.entry_flags([e])[e.id]
        with pytest.raises(hb.HistoricalBookError):
            hb.finalize_batch(batch, admin_user, acknowledged=True)

    def test_excluding_the_overlap_allows_finalize(self, db, admin_user, batch, people):
        e = add(batch, admin_user, row="1", d="2026-10-02")
        ok = add(batch, admin_user, row="2", d="2026-01-02", name="OKAY")
        hb.match_entry(ok, people["ann"], admin_user, remember=False)
        hb.set_excluded(e, True, "overlaps live period", admin_user)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        assert batch.is_finalized

    def test_finalized_batch_cannot_be_edited_without_reopen(self, db, admin_user, batch, people):
        e = add(batch, admin_user)
        hb.match_entry(e, people["ann"], admin_user, remember=False)
        hb.finalize_batch(batch, admin_user, acknowledged=True)
        db.session.commit()
        with pytest.raises(hb.HistoricalBookError):
            hb.unmatch_entry(e, admin_user)
        with pytest.raises(hb.HistoricalBookError):
            hb.reopen_batch(batch, "no", admin_user)           # reason too short
        hb.reopen_batch(batch, "Correcting a match", admin_user)
        hb.unmatch_entry(e, admin_user)
        db.session.commit()
        assert e.contributor_id is None
        assert any(l.reason == "Correcting a match" for l in AuditLog.query.all())


# --- 40: permissions -------------------------------------------------------------------------------------------------------------------------

class TestPermissions:
    @pytest.fixture()
    def entry(self, db, admin_user, batch):
        e = add(batch, admin_user)
        db.session.commit()
        return e

    def test_collector_has_no_access(self, client, db, collector_user, batch, entry):
        login(client, "collector1")
        for url in ("/historical/", f"/historical/batches/{batch.id}", "/historical/reconciliation",
                    "/historical/aliases"):
            assert client.get(url).status_code == 403
        assert client.post(f"/historical/entries/{entry.id}/match", data={"contributor_id": 1}).status_code == 403

    def test_viewer_is_read_only_reconciliation_only(self, client, db, viewer_user, batch, entry, people):
        login(client, "viewer1")
        assert client.get("/historical/reconciliation").status_code == 200
        assert client.get("/historical/").status_code == 403
        assert client.get(f"/historical/batches/{batch.id}").status_code == 403
        assert client.post(f"/historical/entries/{entry.id}/match", data={"contributor_id": people["ann"].id}).status_code == 403
        assert client.post(f"/historical/batches/{batch.id}/finalize").status_code == 403

    def test_data_entry_can_transcribe_but_not_match_or_finalize(self, client, db, data_entry_user, batch, entry, people):
        login(client, "dataentry1")
        assert client.get(f"/historical/batches/{batch.id}").status_code == 200
        resp = client.post(f"/historical/batches/{batch.id}/entries/new", data=raw(row="55", name="BY DE"))
        assert resp.status_code in (200, 302)
        assert HistoricalBookEntry.query.filter_by(book_name="BY DE").count() == 1
        assert client.post(f"/historical/entries/{entry.id}/match", data={"contributor_id": people["ann"].id}).status_code == 403
        assert client.post(f"/historical/entries/{entry.id}/exclude", data={"reason": "xx yy"}).status_code == 403
        assert client.post(f"/historical/batches/{batch.id}/finalize", data={"ack": "1"}).status_code == 403
        assert client.post(f"/historical/batches/{batch.id}/reopen", data={"reason": "xxxxxx"}).status_code == 403
        assert client.get("/historical/aliases").status_code == 403
        assert client.get("/historical/contributor-search?q=a").status_code == 403
        db.session.refresh(entry)
        assert entry.contributor_id is None

    def test_admin_match_through_route_is_audited_and_changes_no_totals(self, client, db, admin_user, batch, entry, people, official):
        login_admin(client)
        before = fingerprint(client)
        resp = client.post(f"/historical/entries/{entry.id}/match",
                           data={"contributor_id": people["ann"].id, "remember": "1"}, follow_redirects=True)
        assert resp.status_code == 200
        db.session.refresh(entry)
        assert entry.contributor_id == people["ann"].id
        assert HistoricalBookAlias.query.count() == 1
        assert AuditLog.query.filter_by(entity_type="HistoricalBookEntry", entity_id=entry.id).count() >= 1
        assert fingerprint(client) == before

    def test_contributor_search_is_plain_substring_not_fuzzy(self, client, db, admin_user, people):
        login_admin(client)
        names = [r["name"] for r in client.get("/historical/contributor-search?q=ann").get_json()]
        assert "ANN SYNTHETIC" in names and "ANNE SYNTHETIC" in names and "BOB SAMPLE" not in names
        assert client.get("/historical/contributor-search?q=anm").get_json() == []

    def test_csv_upload_preview_then_confirm_via_routes(self, client, db, admin_user, batch):
        login_admin(client)
        csv_text = ("source_page,source_row,collection_date,collection_type,book_name,amount,reported_date,note\n"
                    "S9,1,2026-01-04,MUKULULO,UP A,5000,,\nS9,2,2026-01-04,FRIDAY,UP B,7000,2026-01-09,x\n")
        resp = client.post(f"/historical/batches/{batch.id}/import",
                           data={"file": (io.BytesIO(csv_text.encode()), "rows.csv")}, content_type="multipart/form-data")
        html = resp.data.decode()
        assert resp.status_code == 200 and "Import 2 rows" in html
        assert HistoricalBookEntry.query.count() == 0                      # preview writes nothing
        payload = re.search(r'name="payload" value="([^"]*)"', html).group(1)
        import html as htmllib
        resp = client.post(f"/historical/batches/{batch.id}/import/confirm", data={"payload": htmllib.unescape(payload)})
        assert resp.status_code == 302 and HistoricalBookEntry.query.count() == 2
        e = HistoricalBookEntry.query.filter_by(book_name="UP B").one()
        assert e.reported_date == date(2026, 1, 9) and e.collection_type == CollectionType.FRIDAY and e.amount == 7000

    def test_template_download_has_headers_only_synthetic(self, client, admin_user):
        login_admin(client)
        body = client.get("/historical/template.csv").data.decode()
        assert body.splitlines()[0] == "source_page,source_row,collection_date,collection_type,book_name,amount,reported_date,note"
        assert "EXAMPLE NAME" in body

    def test_mobile_match_screen_markup(self, client, db, admin_user, batch, entry):
        login_admin(client)
        html = client.get(f"/historical/batches/{batch.id}").data.decode()
        assert 'id="matchModal"' in html and "modal-dialog-scrollable" in html
        assert "Match to contributor" in html and "Book name" in html
        assert 'name="viewport"' in html and "historical_match.js" in html


# --- migration-level sanity: new tables only ----------------------------------------------------------------------------------------------------

def test_book_entry_amount_must_be_positive(db, admin_user, batch):
    with pytest.raises(hb.HistoricalBookError):
        hb.add_single_entry(batch, raw(amount="0"), admin_user, today=TODAY)


def test_merging_contributors_moves_historical_references(client, db, admin_user, batch, people):
    e = add(batch, admin_user)
    hb.match_entry(e, people["ann"], admin_user, remember=True)
    db.session.commit()
    login_admin(client)
    client.post("/admin/contributors/merge", data={"source_id": people["ann"].id, "target_id": people["anne"].id})
    db.session.refresh(e)
    assert e.contributor_id == people["anne"].id
    assert HistoricalBookAlias.query.one().contributor_id == people["anne"].id
