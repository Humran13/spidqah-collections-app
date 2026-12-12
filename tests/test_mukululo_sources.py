"""Mukululo Use: PAYMENT SOURCE (where the physical money came from).

Separate from the FUND ALLOCATION (which collection months fund the use).
Synthetic data only. Go-live (conftest) = 2026-09-18.

World used by most tests (see ``world``): live Mukululo collections of
Oct 700,000 / Nov 500,000 / Dec 300,000 (1,500,000 gross), and 600,000 of it
banked into the Mukululo bank account on 1 Dec, so 900,000 is still unbanked
cash. A use is recorded on 8 Dec.
"""
import io
import re
from datetime import date

import pytest
from pypdf import PdfReader

from app.models import (
    AdjustmentDirection,
    AuditLog,
    BankAccount,
    BankAdjustment,
    BankDeposit,
    BankReconciliation,
    CashMovementType,
    CollectionType,
    CollectionSession,
    FundType,
    HistoricalCashMovement,
    HistoricalOfficialMonthlyTotal,
    MukululoDisbursement,
    MukululoDisbursementSource,
    MukululoSourceType as T,
    ReconciliationStatus,
    TransactionStatus,
)
from app.services import mukululo_fund as mf
from app.services.banking import awaiting_banking, deposit_available, deposit_hard_limit, estimated_balance
from app.services.mukululo_statement import build_statement_for
from app.services.pooled_cash import (
    month_adjusted_remaining,
    overall_awaiting_banking,
    pooled_historical_issued_all_time,
)
from app.services.totals import collected_fund_total_all_time
from tests.conftest import login
from tests.test_historical_book import fingerprint as base_fingerprint
from tests.test_mukululo_fund import (  # noqa: F401  (fixtures are used by name)
    TODAY_FUND, Y, alice, alloc, fund, give,
)

D = date(2026, 12, 8)
CASH_KEYS = ("awaiting", "pooled_awaiting", "awaiting_rpt")


def unbanked(n):
    return mf.SourceSpec(T.UNBANKED_CASH, n)


def banked(n, account):
    return mf.SourceSpec(T.BANKED_FUNDS, n, bank_account_id=account.id)


def recorded(n, movement):
    return mf.SourceSpec(T.PREBANK_RECORDED, n, cash_movement_id=movement.id)


def mukululo_account():
    return BankAccount.query.filter_by(fund_type=FundType.MUKULULO).one()


def deposit(db, user, d, amount, fund_type=FundType.MUKULULO, account=None):
    acc = account or mukululo_account()
    db.session.add(BankDeposit(deposit_date=d, fund=fund_type, bank_account_id=acc.id, amount=amount,
                               created_by_id=user.id))
    db.session.commit()


def record(db, user, amount, specs, d=D, purpose="Land payment", **kw):
    row = mf.create_disbursement(d, amount, purpose, user, today=TODAY_FUND, sources=specs, **kw)
    db.session.commit()
    return row


def void(db, user, row, reason="entered in error"):
    mf.void_disbursement(row, user, reason, today=TODAY_FUND)
    db.session.commit()


@pytest.fixture()
def world(db, admin_user, fund):
    """1,500,000 collected; 600,000 banked on 1 Dec; 900,000 unbanked cash."""
    deposit(db, admin_user, date(2026, 12, 1), 600_000)
    return fund


@pytest.fixture()
def movement(db, admin_user):
    """A historical pre-bank cash movement (synthetic): 400,000 issued out of the pooled cash."""
    row = HistoricalOfficialMonthlyTotal(year=2026, month=1, mukululo_total=2_000_000, friday_total=100_000,
                                         sunday_total=50_000, historical_issued_allocated=400_000, locked=True,
                                         created_by_id=admin_user.id)
    mv = HistoricalCashMovement(movement_date=date(2026, 3, 2), movement_type=CashMovementType.ISSUED, amount=400_000,
                                description="Synthetic pre-bank issue", created_by_id=admin_user.id)
    db.session.add_all([row, mv])
    db.session.commit()
    return mv


def fingerprint(client):
    fp = base_fingerprint(client)
    fp.pop("dash", None)
    fp["est_balance"] = {a.id: estimated_balance(a) for a in BankAccount.query.all()}
    fp["recon_rows"] = [(r.id, r.estimated_balance_snapshot, r.difference) for r in BankReconciliation.query.all()]
    fp["movements"] = [(m.id, m.movement_date, m.amount, m.status.value, m.description)
                       for m in HistoricalCashMovement.query.all()]
    fp["bank_recon_report"] = re.sub(r'content="[^"]*"', "", client.get("/reports/bank-reconciliation").data.decode())
    return fp


def strip(fp, *keys):
    return {k: v for k, v in fp.items() if k not in keys}


# --- 1-4: UNBANKED cash use --------------------------------------------------------------------------------------------------------

class TestUnbankedCashUse:
    def test_reduces_available_mukululo_and_cash_awaiting_banking_together(self, db, admin_user, world):
        assert (mf.available_balance(), awaiting_banking(FundType.MUKULULO)) == (1_500_000, 900_000)
        month_before = month_adjusted_remaining(2026, 12)
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        assert month_adjusted_remaining(2026, 12) == month_before - 200_000          # banking monthly view agrees
        assert mf.available_balance() == 1_300_000
        assert awaiting_banking(FundType.MUKULULO) == 700_000
        assert overall_awaiting_banking() == 700_000
        assert row.source_amount(T.UNBANKED_CASH) == 200_000

    def test_the_brief_example_500k_collected_200k_used(self, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        assert (awaiting_banking(FundType.MUKULULO), mf.gross_collected()) == (500_000, 500_000)
        record(db, admin_user, 200_000, [unbanked(200_000)])
        s = mf.summary()
        assert (s["gross"], s["used"], s["available"]) == (500_000, 200_000, 300_000)
        assert awaiting_banking(FundType.MUKULULO) == 300_000
        assert overall_awaiting_banking() == 300_000          # not "500,000 awaiting banking"

    def test_gross_collected_and_contributions_are_unchanged(self, db, admin_user, world, alice):
        st0 = build_statement_for(alice, *Y)
        gross = collected_fund_total_all_time(FundType.MUKULULO)
        record(db, admin_user, 200_000, [unbanked(200_000)])
        assert collected_fund_total_all_time(FundType.MUKULULO) == gross == mf.gross_collected() == 1_500_000
        st1 = build_statement_for(alice, *Y)
        assert (st0.total, st0.count) == (st1.total, st1.count) == (1_500_000, 3)

    def test_cash_used_cannot_be_deposited_again(self, client, db, admin_user, world):
        record(db, admin_user, 200_000, [unbanked(200_000)])          # 900,000 -> 700,000 unbanked
        login(client, "admin1")
        acc = mukululo_account()
        data = {"deposit_date": "2026-12-09", "fund": "MUKULULO", "bank_account_id": acc.id, "amount": "800,000"}
        resp = client.post("/banking/deposits/new", data=data)
        assert b"Only UGX 700,000 of Mukululo cash is currently available to bank" in resp.data
        assert BankDeposit.query.filter_by(amount=800_000).count() == 0
        data["amount"] = "700,000"
        assert client.post("/banking/deposits/new", data=data).status_code == 302
        assert awaiting_banking(FundType.MUKULULO) == 0

    def test_a_backdated_deposit_cannot_bank_cash_that_was_already_spent(self, client, db, admin_user, world):
        record(db, admin_user, 200_000, [unbanked(200_000)])          # use dated 8 Dec
        login(client, "admin1")
        data = {"deposit_date": "2026-12-02", "fund": "MUKULULO", "bank_account_id": mukululo_account().id,
                "amount": "800,000"}
        resp = client.post("/banking/deposits/new", data=data)
        assert b"of Mukululo cash is currently available to bank" in resp.data and BankDeposit.query.filter_by(amount=800_000).count() == 0

    def test_cannot_pay_more_unbanked_cash_than_exists(self, db, admin_user, world):
        with pytest.raises(mf.DisbursementError) as e:
            record(db, admin_user, 1_000_000, [unbanked(1_000_000)])   # fund has 1.5M, but only 900k is unbanked
        assert "Unbanked Mukululo cash available is UGX 900,000" in str(e.value)
        assert MukululoDisbursement.query.count() == 0

    def test_friday_sunday_cash_is_never_treated_as_mukululo_cash(self, db, admin_user, alice, world):
        give(db, admin_user, alice, date(2026, 12, 6), 5_000_000, t=CollectionType.FRIDAY)
        assert unbanked_avail() == 900_000
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 950_000, [unbanked(950_000)])

    def test_daily_close_and_bank_figures_unchanged(self, client, db, admin_user, world):
        db.session.add(CollectionSession(date=date(2026, 12, 5), mukululo_system_total=300_000, friday_system_total=0,
                                         sunday_system_total=0, physical_cash_counted=300_000, difference=0,
                                         created_by_id=admin_user.id))
        db.session.commit()
        login(client, "admin1")
        before = fingerprint(client)
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        mid = fingerprint(client)
        void(db, admin_user, row)
        after = fingerprint(client)
        assert strip(mid, *CASH_KEYS) == strip(before, *CASH_KEYS)     # close, deposits, recon, estimates: untouched
        assert mid["awaiting"]["MUKULULO"] == before["awaiting"]["MUKULULO"] - 200_000
        assert after == before


def unbanked_avail(d=D):
    return mf.unbanked_cash_available(d)


# --- 5-7: BANKED funds use ---------------------------------------------------------------------------------------------------------

class TestBankedFundsUse:
    def test_does_not_reduce_cash_awaiting_banking_but_reduces_available_fund(self, db, admin_user, world):
        before = (awaiting_banking(FundType.MUKULULO), overall_awaiting_banking())
        record(db, admin_user, 150_000, [banked(150_000, mukululo_account())])
        assert (awaiting_banking(FundType.MUKULULO), overall_awaiting_banking()) == before
        assert mf.available_balance() == 1_350_000

    def test_posts_a_normal_bank_adjustment_and_reduces_the_account_estimate(self, db, admin_user, world):
        acc = mukululo_account()
        assert estimated_balance(acc) == 600_000
        row = record(db, admin_user, 150_000, [banked(150_000, acc)])
        adj = BankAdjustment.query.one()
        assert (adj.direction, adj.amount, adj.bank_account_id, adj.date) == (AdjustmentDirection.DECREASE, 150_000, acc.id, D)
        assert f"Mukululo use #{row.id}" in adj.reason
        assert estimated_balance(acc) == 450_000
        assert row.sources[0].bank_adjustment_id == adj.id
        assert BankDeposit.query.count() == 1                  # no parallel ledger, no fake deposit

    def test_bank_reconciliation_matches_the_real_balance_after_the_payment(self, client, db, admin_user, world):
        acc = mukululo_account()
        record(db, admin_user, 150_000, [banked(150_000, acc)])
        login(client, "admin1")
        # the bank statement now shows 450,000 (600,000 deposited - 150,000 paid out)
        resp = client.post("/banking/reconciliation/new", data={
            "bank_account_id": acc.id, "balance_date": "2026-12-08", "actual_balance": "450,000"})
        assert resp.status_code == 302
        r = BankReconciliation.query.one()
        assert (r.estimated_balance_snapshot, r.difference, r.status) == (450_000, 0, ReconciliationStatus.RECONCILED)

    def test_cannot_pay_more_than_the_banked_mukululo_or_the_account_holds(self, db, admin_user, world):
        acc = mukululo_account()
        with pytest.raises(mf.DisbursementError) as e:
            record(db, admin_user, 700_000, [banked(700_000, acc)])
        assert "Banked Mukululo available is UGX 600,000" in str(e.value)
        db.session.add(BankAdjustment(bank_account_id=acc.id, date=date(2026, 12, 2), amount=500_000,
                                      direction=AdjustmentDirection.DECREASE, reason="synthetic fee",
                                      created_by_id=admin_user.id))
        db.session.commit()                                    # account now holds only 100,000
        with pytest.raises(mf.DisbursementError) as e:
            record(db, admin_user, 150_000, [banked(150_000, acc)])
        assert "estimated balance of UGX 100,000" in str(e.value)

    def test_a_source_must_be_chosen_and_an_account_is_never_guessed(self, db, admin_user, world):
        for specs in (None, [], ):
            with pytest.raises(mf.DisbursementError):
                record(db, admin_user, 1_000, specs)
        with pytest.raises(mf.DisbursementError):
            mf.specs_from_choice("BANKED", 1_000)              # no account chosen
        with pytest.raises(mf.DisbursementError):
            mf.specs_from_choice("", 1_000)
        assert MukululoDisbursement.query.count() == 0


# --- 8-9: allocation and payment source are independent --------------------------------------------------------------------------

class TestAllocationVersusSource:
    @pytest.mark.parametrize("kind", ["unbanked", "banked", "recorded", "split"])
    def test_month_allocation_is_identical_whatever_the_source(self, db, admin_user, world, movement, kind):
        acc = mukululo_account()
        specs = {"unbanked": [unbanked(500_000)], "banked": [banked(500_000, acc)],
                 "recorded": [recorded(400_000, movement)], "split": [unbanked(200_000), banked(300_000, acc)]}[kind]
        amount = sum(x.amount for x in specs)
        row = record(db, admin_user, amount, specs)
        expected = {500_000: [(2026, 12, 300_000), (2026, 11, 200_000)],
                    400_000: [(2026, 12, 300_000), (2026, 11, 100_000)]}[amount]
        assert alloc(row) == expected
        assert sum(a.amount for a in row.allocations) == row.amount == sum(s.amount for s in row.sources)

    def test_one_payment_source_can_fund_several_months_and_vice_versa(self, db, admin_user, world):
        row = record(db, admin_user, 800_000, [unbanked(800_000)])
        assert alloc(row) == [(2026, 12, 300_000), (2026, 11, 500_000)]          # 2 months, 1 source
        assert len(row.sources) == 1 and row.sources[0].amount == 800_000
        row2 = record(db, admin_user, 100_000, [unbanked(40_000), banked(60_000, mukululo_account())])
        assert len(row2.sources) == 2 and sum(a.amount for a in row2.allocations) == 100_000   # 2 sources

    def test_allocation_rows_do_not_change_when_the_source_is_voided(self, db, admin_user, world):
        row = record(db, admin_user, 500_000, [banked(500_000, mukululo_account())])
        kept = alloc(row)
        void(db, admin_user, row)
        assert alloc(row) == kept and row.status == TransactionStatus.VOID


# --- 10-11: void / reversal ----------------------------------------------------------------------------------------------------------

class TestVoidReversesBothSides:
    def test_void_of_unbanked_use_restores_available_fund_and_cash_awaiting_banking(self, db, admin_user, world):
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        assert (mf.available_balance(), awaiting_banking(FundType.MUKULULO)) == (1_300_000, 700_000)
        void(db, admin_user, row)
        assert (mf.available_balance(), awaiting_banking(FundType.MUKULULO), overall_awaiting_banking()) == (1_500_000, 900_000, 900_000)
        assert MukululoDisbursement.query.count() == 1 and MukululoDisbursementSource.query.count() == 1   # kept

    def test_void_of_banked_use_reverses_the_bank_adjustment_and_the_fund(self, db, admin_user, world):
        acc = mukululo_account()
        row = record(db, admin_user, 150_000, [banked(150_000, acc)])
        void(db, admin_user, row, "wrong account")
        assert mf.available_balance() == 1_500_000
        assert estimated_balance(acc) == 600_000
        decrease, increase = BankAdjustment.query.order_by(BankAdjustment.id).all()
        assert (decrease.direction, increase.direction) == (AdjustmentDirection.DECREASE, AdjustmentDirection.INCREASE)
        assert decrease.amount == increase.amount == 150_000 and "wrong account" in increase.reason
        assert row.sources[0].reversal_adjustment_id == increase.id            # linked, nothing deleted
        assert awaiting_banking(FundType.MUKULULO) == 900_000                   # never touched

    def test_void_is_audited_for_both_effects_and_works_once(self, db, admin_user, world):
        row = record(db, admin_user, 100_000, [unbanked(40_000), banked(60_000, mukululo_account())])
        void(db, admin_user, row)
        audits = AuditLog.query.filter_by(entity_type="MukululoDisbursement", entity_id=row.id).all()
        assert {a.action.value for a in audits} == {"CREATE", "VOID"}
        v = [a for a in audits if a.action.value == "VOID"][0]
        assert "40000" in str(v.after_json) and "reversal_adjustment_id" in str(v.after_json)
        assert AuditLog.query.filter_by(entity_type="BankAdjustment").count() == 2   # decrease + reversal
        with pytest.raises(mf.DisbursementError):
            void(db, admin_user, row)
        assert BankAdjustment.query.count() == 2                                    # no second reversal

    def test_restored_cash_can_be_spent_or_banked_again(self, db, admin_user, world):
        row = record(db, admin_user, 900_000, [unbanked(900_000)])
        assert awaiting_banking(FundType.MUKULULO) == 0
        void(db, admin_user, row)
        again = record(db, admin_user, 900_000, [unbanked(900_000)])
        assert again.id != row.id and awaiting_banking(FundType.MUKULULO) == 0


# --- split ----------------------------------------------------------------------------------------------------------------------------

class TestMixedSource:
    def test_split_unbanked_and_banked_each_apply_their_own_effect(self, db, admin_user, world):
        acc = mukululo_account()
        row = record(db, admin_user, 1_000_000, [unbanked(300_000), banked(700_000, acc)][::1]) if False else \
            record(db, admin_user, 500_000, [unbanked(300_000), banked(200_000, acc)])
        assert awaiting_banking(FundType.MUKULULO) == 600_000                 # only the unbanked part
        assert estimated_balance(acc) == 400_000                              # only the banked part
        assert mf.available_balance() == 1_000_000
        assert {s.source_type: s.amount for s in row.sources} == {T.UNBANKED_CASH: 300_000, T.BANKED_FUNDS: 200_000}
        void(db, admin_user, row)
        assert (awaiting_banking(FundType.MUKULULO), estimated_balance(acc), mf.available_balance()) == (900_000, 600_000, 1_500_000)

    def test_sources_must_add_up_and_each_type_appears_once(self, db, admin_user, world):
        acc = mukululo_account()
        for specs in ([unbanked(100_000), banked(50_000, acc)], [unbanked(50_000), unbanked(50_000)]):
            with pytest.raises(mf.DisbursementError):
                record(db, admin_user, 100_000, specs)
        with pytest.raises(mf.DisbursementError):
            mf.specs_from_choice("SPLIT", 100_000, unbanked_part=100_000, bank_account_id=acc.id)
        with pytest.raises(mf.DisbursementError):
            mf.specs_from_choice("SPLIT", 100_000, unbanked_part=None, bank_account_id=acc.id)
        assert MukululoDisbursement.query.count() == 0 and BankAdjustment.query.count() == 0

    def test_a_failed_second_leg_leaves_no_partial_first_leg(self, db, admin_user, world):
        acc = mukululo_account()
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 800_000, [unbanked(100_000), banked(700_000, acc)])   # bank holds only 600k
        db.session.rollback()
        assert MukululoDisbursement.query.count() == 0 and BankAdjustment.query.count() == 0
        assert awaiting_banking(FundType.MUKULULO) == 900_000


# --- 12-13: HistoricalCashMovement integration ---------------------------------------------------------------------------------------

class TestHistoricalCashMovementLink:
    def test_linked_use_reduces_the_fund_but_does_not_deduct_cash_awaiting_banking_again(self, client, db, admin_user, world, movement):
        login(client, "admin1")
        before = fingerprint(client)
        aw = (awaiting_banking(FundType.MUKULULO), overall_awaiting_banking(), pooled_historical_issued_all_time())
        row = record(db, admin_user, 400_000, [recorded(400_000, movement)])
        assert mf.available_balance() == mf.gross_collected() - 400_000
        assert (awaiting_banking(FundType.MUKULULO), overall_awaiting_banking(), pooled_historical_issued_all_time()) == aw
        assert aw[2] == 400_000                                                  # the historical deduction is still there, once
        after = fingerprint(client)
        assert after == before                                                    # nothing in cash/bank/official totals moved
        assert row.sources[0].cash_movement_id == movement.id

    def test_the_historical_movement_and_its_allocation_are_never_modified(self, db, admin_user, world, movement):
        snap = lambda: ((movement.movement_date, movement.amount, movement.status, movement.description),
                        [(r.year, r.month, r.mukululo_total, r.historical_issued_allocated, r.locked)
                         for r in HistoricalOfficialMonthlyTotal.query.all()])
        before = snap()
        row = record(db, admin_user, 400_000, [recorded(400_000, movement)])
        assert snap() == before
        void(db, admin_user, row)
        assert snap() == before and HistoricalCashMovement.query.count() == 1

    def test_void_of_a_linked_use_restores_only_the_fund_and_frees_the_link(self, db, admin_user, world, movement):
        aw = overall_awaiting_banking()
        row = record(db, admin_user, 400_000, [recorded(400_000, movement)])
        void(db, admin_user, row)
        assert overall_awaiting_banking() == aw and BankAdjustment.query.count() == 0
        assert [m.id for m, rem in mf.unlinked_movements()] == [movement.id]     # linkable again

    def test_one_movement_cannot_be_linked_to_two_uses(self, db, admin_user, world, movement):
        record(db, admin_user, 250_000, [recorded(250_000, movement)])
        with pytest.raises(mf.DisbursementError) as e:
            record(db, admin_user, 200_000, [recorded(200_000, movement)])        # only 150,000 left
        assert "Only UGX 150,000" in str(e.value) and "twice" in str(e.value)
        record(db, admin_user, 150_000, [recorded(150_000, movement)])           # the exact remainder is fine
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 1, [recorded(1, movement)])
        assert mf.unlinked_movements() == []

    def test_a_voided_or_unknown_movement_cannot_be_linked(self, db, admin_user, world, movement):
        movement.status = TransactionStatus.VOID
        db.session.commit()
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 100_000, [recorded(100_000, movement)])
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 100_000, [mf.SourceSpec(T.PREBANK_RECORDED, 100_000, cash_movement_id=9999)])

    def test_the_same_payment_cannot_also_be_taken_as_unbanked_cash_by_accident(self, db, admin_user, world, movement):
        with pytest.raises(mf.DisbursementError) as e:
            record(db, admin_user, 400_000, [unbanked(400_000)])                  # same amount as the unlinked movement
        assert "may be this same payment" in str(e.value) and "Already recorded as historical pre-bank cash" in str(e.value)
        assert MukululoDisbursement.query.count() == 0

    def test_a_deliberate_different_payment_is_allowed_when_confirmed(self, db, admin_user, world, movement):
        before = awaiting_banking(FundType.MUKULULO)
        record(db, admin_user, 400_000, [unbanked(400_000)], confirm_distinct=True)
        assert awaiting_banking(FundType.MUKULULO) == before - 400_000

    def test_once_linked_a_movement_is_no_longer_a_duplicate_suspect(self, db, admin_user, world, movement):
        record(db, admin_user, 400_000, [recorded(400_000, movement)])
        before = awaiting_banking(FundType.MUKULULO)
        record(db, admin_user, 400_000, [unbanked(400_000)])                      # a separate, real payment
        assert awaiting_banking(FundType.MUKULULO) == before - 400_000

    def test_linked_source_cannot_be_mixed_with_other_sources(self, db, admin_user, world, movement):
        with pytest.raises(mf.DisbursementError):
            record(db, admin_user, 500_000, [recorded(400_000, movement), unbanked(100_000)])


# --- 14-17: the rest of the accounting is untouched -----------------------------------------------------------------------------------

class TestAccountingUntouched:
    @pytest.mark.parametrize("kind", ["unbanked", "banked", "recorded"])
    def test_official_totals_close_reconciliations_and_agm_never_change(self, client, db, admin_user, world, movement, alice, kind):
        db.session.add(CollectionSession(date=date(2026, 12, 5), mukululo_system_total=300_000, friday_system_total=0,
                                         sunday_system_total=0, physical_cash_counted=290_000, difference=-10_000,
                                         created_by_id=admin_user.id))
        db.session.commit()
        login(client, "admin1")
        acc = mukululo_account()
        before, st0 = fingerprint(client), build_statement_for(alice, *Y)
        specs = {"unbanked": [unbanked(100_000)], "banked": [banked(100_000, acc)], "recorded": [recorded(100_000, movement)]}[kind]
        row = record(db, admin_user, 100_000, specs, confirm_distinct=True)
        mid, st1 = fingerprint(client), build_statement_for(alice, *Y)
        # official totals / transactions / deposits / close / daily reconciliation / monthly report: identical
        for key in ("txns", "official", "official_months", "collected", "deposits", "sessions", "daily_recon", "monthly", "recons", "cash", "movements"):
            assert mid[key] == before[key], key
        assert (st0.total, st0.count) == (st1.total, st1.count)
        void(db, admin_user, row)
        after = fingerprint(client)
        if kind == "banked":     # the immutable bank ledger keeps both the decrease and its reversal (net zero)
            assert after["adjustments"] == before["adjustments"] + 2 and after["est_balance"] == before["est_balance"]
            assert strip(after, "adjustments") == strip(before, "adjustments")
        else:
            assert after == before

    def test_bank_estimates_change_only_for_a_banked_use(self, db, admin_user, world, movement):
        acc = mukululo_account()
        est = lambda: {a.id: estimated_balance(a) for a in BankAccount.query.all()}
        base = est()
        record(db, admin_user, 100_000, [unbanked(100_000)], confirm_distinct=True)
        record(db, admin_user, 100_000, [recorded(100_000, movement)])
        assert est() == base
        record(db, admin_user, 100_000, [banked(100_000, acc)])
        assert est() == {**base, acc.id: base[acc.id] - 100_000}

    def test_agm_html_and_pdf_stay_contribution_only(self, client, db, admin_user, world, alice):
        record(db, admin_user, 100_000, [unbanked(40_000), banked(60_000, mukululo_account())])
        login(client, "admin1")
        html = client.get(f"/reports/mukululo-statement/{alice.id}?year=2026").data.decode()
        assert "1,500,000" in html and "Land payment" not in html and "Paid from" not in html and "Unbanked" not in html
        for url in (f"/reports/mukululo-statement/{alice.id}/pdf?year=2026", "/reports/agm-statements/pdf?year=2026"):
            text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(client.get(url).data)).pages)
            assert "1,500,000" in text and "Land payment" not in text and "Unbanked" not in text


# --- UI / pages / permissions / legacy --------------------------------------------------------------------------------------------

class TestPagesAndPermissions:
    def form(self, **kw):
        data = {"use_date": "2026-12-08", "amount": "200,000", "purpose": "Land payment", "payment_method": "CASH",
                "paid_from": "UNBANKED", "action": "preview"}
        data.update(kw)
        return data

    def test_preview_keeps_fund_allocation_and_payment_source_apart(self, client, db, admin_user, world):
        login(client, "admin1")
        html = client.post("/mukululo-use/new", data=self.form()).data.decode()
        assert "Fund allocation" in html and "Payment source" in html
        assert "Unbanked cash" in html and "Cash awaiting banking" in html
        assert "UGX 900,000" in html and "UGX 700,000" in html                    # awaiting banking before -> after
        assert MukululoDisbursement.query.count() == 0

    def test_form_shows_all_three_available_figures(self, client, db, admin_user, world):
        login(client, "admin1")
        html = client.get("/mukululo-use/new").data.decode()
        assert 'id="available-total"' in html and "UGX 1,500,000" in html
        assert 'id="available-unbanked"' in html and "UGX 900,000" in html
        assert 'id="available-banked"' in html and "UGX 600,000" in html
        assert "Source of funds" in html and 'name="paid_from"' in html

    def test_save_through_the_ui_for_each_source(self, client, db, admin_user, world):
        login(client, "admin1")
        acc = mukululo_account()
        for extra in ({"paid_from": "UNBANKED"}, {"paid_from": "BANKED", "bank_account_id": acc.id},
                      {"paid_from": "SPLIT", "unbanked_part": "50,000", "bank_account_id": acc.id}):
            html = client.post("/mukululo-use/new", data=self.form(amount="100,000", **extra)).data.decode()
            sig = re.search(r'name="plan_signature" value="([0-9a-f]+)"', html).group(1)
            assert client.post("/mukululo-use/new", data=self.form(amount="100,000", action="save",
                                                                  plan_signature=sig, **extra)).status_code == 302
        kinds = sorted(r.source_label for r in MukululoDisbursement.query.all())
        assert kinds == ["Banked funds", "Unbanked cash", "Unbanked cash + Banked funds"]
        assert BankAdjustment.query.count() == 2

    def test_ui_rejects_a_missing_source_and_an_over_limit_source(self, client, db, admin_user, world):
        login(client, "admin1")
        resp = client.post("/mukululo-use/new", data=self.form(paid_from="", action="save"))
        assert b"Choose where the money was paid from" in resp.data and MukululoDisbursement.query.count() == 0
        resp = client.post("/mukululo-use/new", data=self.form(amount="1,000,000", action="save"))
        assert b"Unbanked Mukululo cash available is UGX 900,000" in resp.data and b"Confirm disbursement" not in resp.data

    def test_stale_source_figures_force_a_new_preview(self, client, db, admin_user, world):
        login(client, "admin1")
        html = client.post("/mukululo-use/new", data=self.form(amount="100,000")).data.decode()
        sig = re.search(r'name="plan_signature" value="([0-9a-f]+)"', html).group(1)
        record(db, admin_user, 50_000, [unbanked(50_000)])                          # cash moves after the preview
        resp = client.post("/mukululo-use/new", data=self.form(amount="100,000", action="save", plan_signature=sig))
        assert resp.status_code == 200 and b"Balances changed" in resp.data
        assert MukululoDisbursement.query.count() == 1

    def test_detail_page_shows_source_and_bank_links(self, client, db, admin_user, world):
        row = record(db, admin_user, 100_000, [unbanked(40_000), banked(60_000, mukululo_account())])
        login(client, "admin1")
        page = client.get(f"/mukululo-use/{row.id}").data.decode()
        assert "Payment source" in page and "Unbanked cash" in page and "Banked funds - Mukululo Bank Account" in page
        assert "Bank adjustment #" in page
        void(db, admin_user, row)
        page = client.get(f"/mukululo-use/{row.id}").data.decode()
        assert "reversed by adjustment #" in page

    def test_dashboard_and_banking_monthly_show_the_cash_used(self, client, db, admin_user, world):
        record(db, admin_user, 200_000, [unbanked(200_000)])
        login(client, "admin1")
        dash = client.get("/?year=2026&month=12").data.decode()
        assert "Used before banking" in dash and "UGX 200,000" in dash
        monthly = client.get("/banking/monthly?year=2026").data.decode()
        assert "Mukululo Cash Used" in monthly and "UGX 200,000" in monthly

    def test_data_entry_may_record_a_banked_use_but_not_void_it(self, client, db, admin_user, data_entry_user, world):
        login(client, "dataentry1")
        acc = mukululo_account()
        html = client.post("/mukululo-use/new", data=self.form(paid_from="BANKED", bank_account_id=acc.id)).data.decode()
        sig = re.search(r'name="plan_signature" value="([0-9a-f]+)"', html).group(1)
        assert client.post("/mukululo-use/new", data=self.form(paid_from="BANKED", bank_account_id=acc.id,
                                                              action="save", plan_signature=sig)).status_code == 302
        row = MukululoDisbursement.query.one()
        assert BankAdjustment.query.one().created_by_id == data_entry_user.id
        assert client.post(f"/mukululo-use/{row.id}/void", data={"reason": "x"}).status_code == 403
        assert BankAdjustment.query.count() == 1

    def test_viewer_and_collector_cannot_record_a_source(self, client, db, viewer_user, collector_user, world):
        for who in ("viewer1", "collector1"):
            client.get("/auth/logout")
            login(client, who)
            assert client.post("/mukululo-use/new", data=self.form(action="save")).status_code == 403
        assert MukululoDisbursement.query.count() == 0 and BankAdjustment.query.count() == 0

    def test_legacy_use_without_sources_has_no_cash_effect_and_can_still_be_voided(self, client, db, admin_user, world):
        row = MukululoDisbursement(use_date=D, amount=100_000, purpose="Saved before sources", created_by_id=admin_user.id)
        db.session.add(row)
        db.session.add(mf.MukululoDisbursementAllocation(disbursement_id=1, source_year=2026, source_month=12, amount=100_000))
        db.session.commit()
        assert row.source_label == "Not recorded" and awaiting_banking(FundType.MUKULULO) == 900_000
        login(client, "admin1")
        assert "Not recorded" in client.get(f"/mukululo-use/{row.id}").data.decode()
        void(db, admin_user, row)
        assert row.status == TransactionStatus.VOID and BankAdjustment.query.count() == 0


# --- HARD physical-cash ceiling: the deposit override cannot bank cash an active unbanked use has spent ------------------------------

HARD_MSG = "Only UGX {} of Mukululo cash is currently available to bank. UGX {} has already been used."


def post_deposit(client, amount, d="2026-12-09", fund_="MUKULULO", override=False, reason="", account=None):
    data = {"deposit_date": d, "fund": fund_, "bank_account_id": (account or mukululo_account()).id,
            "amount": f"{amount:,}"}
    if override:
        data.update({"override": "y", "override_reason": reason or "trying to bank it anyway"})
    return client.post("/banking/deposits/new", data=data)


def ledger_counts():
    return (BankDeposit.query.count(), BankAdjustment.query.count(), AuditLog.query.count())


@pytest.fixture()
def brief(db, admin_user, alice):
    """Collected 500,000 (Mukululo); an unbanked use of 200,000 has been recorded."""
    give(db, admin_user, alice, date(2026, 12, 5), 500_000)
    return record(db, admin_user, 200_000, [unbanked(200_000)])


class TestDepositHardCeiling:
    def test_max_deposit_is_300k_when_500k_collected_and_200k_used(self, db, brief):
        assert awaiting_banking(FundType.MUKULULO) == 300_000
        assert deposit_available(FundType.MUKULULO, date(2026, 12, 9)) == 300_000
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 200_000

    def test_a_normal_deposit_of_exactly_300k_succeeds(self, client, db, admin_user, brief):
        login(client, "admin1")
        assert post_deposit(client, 300_000).status_code == 302
        assert BankDeposit.query.filter_by(amount=300_000).one().exceeds_available is False
        assert awaiting_banking(FundType.MUKULULO) == 0

    @pytest.mark.parametrize("amount", [300_001, 400_000, 500_000])
    def test_a_deposit_above_300k_is_rejected_with_the_concise_message(self, client, db, admin_user, brief, amount):
        login(client, "admin1")
        resp = post_deposit(client, amount)
        assert resp.status_code == 200
        assert HARD_MSG.format("300,000", "200,000") in resp.data.decode()

    @pytest.mark.parametrize("amount", [300_001, 500_000])
    def test_the_override_cannot_bypass_the_hard_ceiling(self, client, db, admin_user, brief, amount):
        login(client, "admin1")
        resp = post_deposit(client, amount, override=True, reason="bank everything please")
        assert resp.status_code == 200 and HARD_MSG.format("300,000", "200,000") in resp.data.decode()
        assert BankDeposit.query.filter(BankDeposit.amount == amount).count() == 0
        assert awaiting_banking(FundType.MUKULULO) == 300_000

    def test_the_override_is_not_even_offered_on_a_hard_limit_failure(self, client, db, admin_user, brief):
        login(client, "admin1")
        html = post_deposit(client, 500_000, override=True).data.decode()
        assert 'name="override"' not in html and 'name="override_reason"' not in html
        assert "tick override" not in html.lower()
        # ... while the ordinary form still has it
        assert 'name="override"' in client.get("/banking/deposits/new").data.decode()

    def test_a_rejected_deposit_writes_nothing(self, client, db, admin_user, brief):
        login(client, "admin1")
        before = ledger_counts()
        post_deposit(client, 500_000, override=True)
        post_deposit(client, 300_001)
        assert ledger_counts() == before

    def test_data_entry_cannot_bypass_it_either(self, client, db, data_entry_user, brief):
        login(client, "dataentry1")
        before = ledger_counts()
        resp = post_deposit(client, 500_000, override=True)
        assert HARD_MSG.format("300,000", "200,000") in resp.data.decode() and ledger_counts() == before

    def test_the_ceiling_holds_for_a_backdated_deposit(self, client, db, admin_user, brief):
        login(client, "admin1")
        resp = post_deposit(client, 500_000, d="2026-12-05", override=True)       # use was dated 8 Dec, deposit 5 Dec
        assert resp.status_code == 200 and BankDeposit.query.count() == 0

    def test_friday_sunday_cash_cannot_make_up_the_difference(self, client, db, admin_user, alice, brief):
        give(db, admin_user, alice, date(2026, 12, 6), 5_000_000, t=CollectionType.FRIDAY)
        login(client, "admin1")
        assert awaiting_banking(FundType.MUKULULO) == 300_000
        resp = post_deposit(client, 500_000, override=True)
        assert HARD_MSG.format("300,000", "200,000") in resp.data.decode() and BankDeposit.query.count() == 0
        # and the Friday/Sunday pile is unaffected by the Mukululo use and still banks normally
        assert awaiting_banking(FundType.FRIDAY_SUNDAY) == 5_000_000
        fs = BankAccount.query.filter_by(fund_type=FundType.FRIDAY_SUNDAY).one()
        assert post_deposit(client, 5_000_000, fund_="FRIDAY_SUNDAY", account=fs).status_code == 302
        assert awaiting_banking(FundType.MUKULULO) == 300_000

    def test_when_everything_is_used_nothing_at_all_can_be_banked(self, client, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        record(db, admin_user, 500_000, [unbanked(500_000)])
        login(client, "admin1")
        resp = post_deposit(client, 1, override=True)
        assert HARD_MSG.format("0", "500,000") in resp.data.decode() and BankDeposit.query.count() == 0

    def test_the_override_still_works_for_other_legitimate_cases(self, client, db, admin_user, alice):
        # Friday/Sunday: no Mukululo use can touch it, so the soft override is unchanged.
        give(db, admin_user, alice, date(2026, 12, 6), 100_000, t=CollectionType.FRIDAY)
        fs = BankAccount.query.filter_by(fund_type=FundType.FRIDAY_SUNDAY).one()
        login(client, "admin1")
        assert b"exceeds the UGX 100,000" in post_deposit(client, 150_000, fund_="FRIDAY_SUNDAY", account=fs).data
        assert post_deposit(client, 150_000, fund_="FRIDAY_SUNDAY", override=True, reason="late entry", account=fs).status_code == 302
        assert BankDeposit.query.one().exceeds_available is True
        # Mukululo with NO active unbanked use: also unchanged (soft override, flagged on the deposit)
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 0
        assert post_deposit(client, 600_000, override=True, reason="late entry").status_code == 302
        assert BankDeposit.query.filter_by(fund=FundType.MUKULULO).one().exceeds_available is True

    def test_only_an_active_use_counts_so_the_void_path_reopens_the_override(self, client, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        void(db, admin_user, row)
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 0


class TestOtherSourcesDoNotShrinkDepositCapacity:
    def test_prebank_recorded_use_does_not_subtract_bankable_cash_twice(self, client, db, admin_user, world, movement):
        before = (awaiting_banking(FundType.MUKULULO), deposit_available(FundType.MUKULULO, date(2026, 12, 9)))
        record(db, admin_user, 400_000, [recorded(400_000, movement)])
        assert (awaiting_banking(FundType.MUKULULO), deposit_available(FundType.MUKULULO, date(2026, 12, 9))) == before
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 0          # no spent unbanked cash
        login(client, "admin1")
        assert post_deposit(client, before[1]).status_code == 302                    # the FULL figure is still bankable
        assert BankDeposit.query.filter_by(amount=before[1]).one().exceeds_available is False

    def test_prebank_use_does_not_turn_the_soft_override_into_a_hard_limit(self, client, db, admin_user, world, movement):
        record(db, admin_user, 400_000, [recorded(400_000, movement)])
        login(client, "admin1")
        assert b"Only UGX" not in post_deposit(client, 1_000_000).data              # ordinary soft warning, not the hard one
        assert post_deposit(client, 1_000_000, override=True, reason="late entry").status_code == 302

    def test_banked_use_does_not_affect_awaiting_banking_deposit_capacity(self, client, db, admin_user, world):
        record(db, admin_user, 150_000, [banked(150_000, mukululo_account())])
        assert deposit_available(FundType.MUKULULO, date(2026, 12, 9)) == awaiting_banking(FundType.MUKULULO) == 900_000
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 0
        login(client, "admin1")
        assert post_deposit(client, 900_000).status_code == 302

    def test_in_a_split_only_the_unbanked_part_reduces_capacity(self, db, admin_user, world):
        record(db, admin_user, 500_000, [unbanked(200_000), banked(300_000, mukululo_account())])
        assert deposit_available(FundType.MUKULULO, date(2026, 12, 9)) == 700_000
        assert deposit_hard_limit(FundType.MUKULULO, date(2026, 12, 9)) == 200_000


class TestVoidRestoresDepositCapacity:
    def test_voiding_an_unbanked_use_restores_fund_cash_and_deposit_capacity(self, client, db, admin_user, alice):
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        login(client, "admin1")
        assert HARD_MSG.format("300,000", "200,000") in post_deposit(client, 500_000, override=True).data.decode()
        assert mf.available_balance() == 300_000
        void(db, admin_user, row)
        assert mf.available_balance() == 500_000
        assert awaiting_banking(FundType.MUKULULO) == 500_000
        assert deposit_available(FundType.MUKULULO, date(2026, 12, 9)) == 500_000
        assert post_deposit(client, 500_000).status_code == 302                      # the full 500,000 now banks normally
        assert BankDeposit.query.filter_by(amount=500_000).one().exceeds_available is False

    def test_a_void_cannot_be_used_after_the_cash_was_banked_in_a_way_that_overdraws(self, client, db, admin_user, alice):
        # Deposit the 300,000 left, then void the use: 200,000 becomes bankable again, never more.
        give(db, admin_user, alice, date(2026, 12, 5), 500_000)
        row = record(db, admin_user, 200_000, [unbanked(200_000)])
        login(client, "admin1")
        assert post_deposit(client, 300_000).status_code == 302
        void(db, admin_user, row)
        assert awaiting_banking(FundType.MUKULULO) == 200_000
        assert post_deposit(client, 200_001).status_code == 200 and BankDeposit.query.count() == 1
        assert post_deposit(client, 200_000).status_code == 302
        assert sum(d.amount for d in BankDeposit.query.all()) == 500_000


class TestHardCeilingKeepsAccountingUntouched:
    def test_rejected_attempts_leave_every_figure_identical(self, client, db, admin_user, brief, alice):
        db.session.add(CollectionSession(date=date(2026, 12, 5), mukululo_system_total=500_000, friday_system_total=0,
                                         sunday_system_total=0, physical_cash_counted=500_000, difference=0,
                                         created_by_id=admin_user.id))
        db.session.commit()
        login(client, "admin1")
        st0, before = build_statement_for(alice, *Y), fingerprint(client)
        post_deposit(client, 500_000, override=True)
        post_deposit(client, 300_001)
        st1, after = build_statement_for(alice, *Y), fingerprint(client)
        assert after == before                                  # official totals, close, daily recon, bank recon, deposits ...
        assert (st0.total, st0.count) == (st1.total, st1.count) == (500_000, 1)

    def test_an_accepted_deposit_changes_only_deposits_and_the_bank_estimate(self, client, db, admin_user, brief, alice):
        login(client, "admin1")
        before, st0 = fingerprint(client), build_statement_for(alice, *Y)
        post_deposit(client, 300_000)
        after, st1 = fingerprint(client), build_statement_for(alice, *Y)
        for key in ("txns", "official", "official_months", "collected", "sessions", "daily_recon", "monthly", "movements"):
            assert after[key] == before[key], key
        assert (st0.total, st0.count) == (st1.total, st1.count)

    def test_bank_reconciliation_stays_correct_after_a_ceiling_limited_deposit(self, client, db, admin_user, brief):
        login(client, "admin1")
        acc = mukululo_account()
        post_deposit(client, 500_000, override=True)             # rejected
        post_deposit(client, 300_000)                             # accepted
        resp = client.post("/banking/reconciliation/new", data={
            "bank_account_id": acc.id, "balance_date": "2026-12-09", "actual_balance": "300,000"})
        assert resp.status_code == 302
        r = BankReconciliation.query.one()
        assert (r.estimated_balance_snapshot, r.difference, r.status) == (300_000, 0, ReconciliationStatus.RECONCILED)
