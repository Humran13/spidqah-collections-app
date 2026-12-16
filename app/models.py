import enum
from datetime import datetime, date

from flask_login import UserMixin
from sqlalchemy import (
    UniqueConstraint,
    CheckConstraint,
    Index,
    func,
)
from werkzeug.security import generate_password_hash, check_password_hash

from app.extensions import db


def utcnow():
    return datetime.utcnow()


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class UserRole(str, enum.Enum):
    ADMIN = "ADMIN"
    DATA_ENTRY = "DATA_ENTRY"
    COLLECTOR = "COLLECTOR"
    VIEWER = "VIEWER"


class CollectionType(str, enum.Enum):
    MUKULULO = "MUKULULO"
    FRIDAY = "FRIDAY"
    SUNDAY = "SUNDAY"


class FundType(str, enum.Enum):
    """The two financial ownership funds / bank accounts."""
    MUKULULO = "MUKULULO"
    FRIDAY_SUNDAY = "FRIDAY_SUNDAY"


# Which CollectionType(s) belong to which FundType. Friday and Sunday stay
# distinguishable at the transaction level but both belong to the combined
# Friday & Sunday fund/bank account. Chikumi 100 is just a contributor under
# MUKULULO - it is NOT a separate fund and must never be added a second time.
FUND_COLLECTION_TYPES = {
    FundType.MUKULULO: [CollectionType.MUKULULO],
    FundType.FRIDAY_SUNDAY: [CollectionType.FRIDAY, CollectionType.SUNDAY],
}


def fund_for_collection_type(collection_type: CollectionType) -> FundType:
    for fund, types in FUND_COLLECTION_TYPES.items():
        if collection_type in types:
            return fund
    raise ValueError(f"Unknown collection type {collection_type}")


class TransactionStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    VOID = "VOID"


class SessionStatus(str, enum.Enum):
    BALANCED = "BALANCED"
    SHORT = "SHORT"
    OVER = "OVER"


class ReconciliationStatus(str, enum.Enum):
    RECONCILED = "RECONCILED"
    DIFFERENCE = "DIFFERENCE"


class AdjustmentDirection(str, enum.Enum):
    INCREASE = "INCREASE"
    DECREASE = "DECREASE"


class CashMovementType(str, enum.Enum):
    """A movement of physical cash BEFORE it ever reached a bank account -
    never a BankDeposit (money into the bank) or BankAdjustment (a bank
    account balance correction). See HistoricalCashMovement."""
    ISSUED = "ISSUED"
    RETURN = "RETURN"


class AuditAction(str, enum.Enum):
    CREATE = "CREATE"
    EDIT = "EDIT"
    VOID = "VOID"
    LOCK = "LOCK"
    UNLOCK = "UNLOCK"
    LOGIN = "LOGIN"
    LOGIN_FAILED = "LOGIN_FAILED"
    DEACTIVATE = "DEACTIVATE"
    ACTIVATE = "ACTIVATE"
    RESET_PASSWORD = "RESET_PASSWORD"
    MERGE = "MERGE"
    OVERRIDE = "OVERRIDE"


# ---------------------------------------------------------------------------
# User / Auth
# ---------------------------------------------------------------------------

class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255), unique=True, nullable=True, index=True)
    display_name = db.Column(db.String(150), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.Enum(UserRole, name="user_role"), nullable=False, default=UserRole.VIEWER)
    active = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    failed_login_count = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)

    def set_password(self, raw_password):
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        return check_password_hash(self.password_hash, raw_password)

    @property
    def is_active(self):
        return self.active

    def has_role(self, *roles):
        return self.role in roles

    @property
    def is_admin(self):
        return self.role == UserRole.ADMIN

    def __repr__(self):
        return f"<User {self.username} ({self.role.value})>"


# ---------------------------------------------------------------------------
# Contributors
# ---------------------------------------------------------------------------

class Contributor(db.Model):
    __tablename__ = "contributors"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    name_normalized = db.Column(db.String(150), nullable=False, index=True)
    phone = db.Column(db.String(30), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    # Set when this contributor's record was merged into another one.
    merged_into_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    merged_into = db.relationship("Contributor", remote_side=[id])

    __table_args__ = (
        UniqueConstraint("name_normalized", name="uq_contributor_name_normalized"),
        Index("ix_contributors_active", "active"),
    )

    @staticmethod
    def normalize(name: str) -> str:
        return " ".join(name.strip().split()).upper()

    def __repr__(self):
        return f"<Contributor {self.name}>"


CHIKUMI_100_NAME = "CHIKUMI 100"


# ---------------------------------------------------------------------------
# Contribution Transactions
# ---------------------------------------------------------------------------

class ContributionTransaction(db.Model):
    """A single contributor's contribution on a given date.

    ``is_historical_backentry`` marks entries created through the Historical
    Contributor Entry workflow to reconstruct contributor history. Whether a
    transaction counts toward the *official* accounting totals is determined
    purely by comparing ``date`` against the configured go-live date (see
    app.services.totals) - not by this flag. The flag exists so the UI can
    clearly label reconstructed entries.
    """
    __tablename__ = "contribution_transactions"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, index=True)
    collection_type = db.Column(db.Enum(CollectionType, name="collection_type"), nullable=False, index=True)
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=False, index=True)
    amount = db.Column(db.Integer, nullable=False)  # integer UGX, never float
    note = db.Column(db.String(500), nullable=True)

    is_historical_backentry = db.Column(db.Boolean, nullable=False, default=False)
    # How the money arrived (CASH, MOBILE_MONEY, BANK, OTHER). NULL = not stated. Descriptive only: it never
    # affects a total; Daily Close uses it to show what is still to be accounted for.
    payment_method = db.Column(db.String(20), nullable=True)
    status = db.Column(db.Enum(TransactionStatus, name="transaction_status"), nullable=False, default=TransactionStatus.ACTIVE)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    voided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(500), nullable=True)

    contributor = db.relationship("Contributor", backref=db.backref("transactions", lazy="dynamic"))
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])
    voided_by = db.relationship("User", foreign_keys=[voided_by_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transaction_amount_positive"),
        Index("ix_transactions_date_type", "date", "collection_type"),
    )

    @property
    def fund(self) -> FundType:
        return fund_for_collection_type(self.collection_type)

    def __repr__(self):
        return f"<ContributionTransaction {self.date} {self.collection_type.value} {self.amount}>"


# ---------------------------------------------------------------------------
# Historical Official Monthly Totals (locked source of truth pre go-live)
# ---------------------------------------------------------------------------

class HistoricalOfficialMonthlyTotal(db.Model):
    __tablename__ = "historical_official_monthly_totals"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)  # 1-12

    mukululo_total = db.Column(db.Integer, nullable=False, default=0)
    friday_total = db.Column(db.Integer, nullable=False, default=0)
    sunday_total = db.Column(db.Integer, nullable=False, default=0)

    # How much of this month's GROSS pooled collection (mukululo + friday +
    # sunday) was consumed by a pre-bank historical cash movement (see
    # HistoricalCashMovement) before it could ever be banked - e.g. money
    # issued out of the pooled cash-in-hand in a later month, allocated
    # back against earlier months' still-unbanked collections. This is
    # NEVER an adjustment to the gross totals above; it only reduces how
    # much of that gross is still available to bank. Always 0 unless a
    # historical correction import has explicitly set it.
    historical_issued_allocated = db.Column(db.Integer, nullable=False, default=0)

    notes = db.Column(db.Text, nullable=True)
    locked = db.Column(db.Boolean, nullable=False, default=False)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_modified_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    last_modified_at = db.Column(db.DateTime, nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    last_modified_by = db.relationship("User", foreign_keys=[last_modified_by_id])

    __table_args__ = (
        UniqueConstraint("year", "month", name="uq_historical_total_year_month"),
        CheckConstraint("month >= 1 AND month <= 12", name="ck_historical_month_range"),
        CheckConstraint("mukululo_total >= 0 AND friday_total >= 0 AND sunday_total >= 0", name="ck_historical_totals_nonneg"),
        CheckConstraint("historical_issued_allocated >= 0", name="ck_historical_issued_allocated_nonneg"),
    )

    @property
    def friday_sunday_combined_total(self):
        return self.friday_total + self.sunday_total

    @property
    def gross_pooled_total(self):
        return self.mukululo_total + self.friday_total + self.sunday_total

    def __repr__(self):
        return f"<HistoricalOfficialMonthlyTotal {self.year}-{self.month:02d} locked={self.locked}>"


class HistoricalCashMovement(db.Model):
    """A single PRE-BANK physical cash movement from the historical
    period, e.g. money issued/taken out of the pooled cash-in-hand
    before it could be banked. This is deliberately NOT a BankDeposit
    (money into a bank account) or a BankAdjustment (a bank account
    balance correction) - the money here never reached a bank.

    Not attributed to a fund: during the historical period Mukululo and
    Friday/Sunday cash were temporarily pooled together, so this table
    represents the pooled cash layer only. Fund-level collection totals
    (HistoricalOfficialMonthlyTotal) are never changed by these rows -
    see historical_issued_allocated, which records how this movement's
    amount was allocated back against specific months' unbanked gross.
    """
    __tablename__ = "historical_cash_movements"

    id = db.Column(db.Integer, primary_key=True)
    movement_date = db.Column(db.Date, nullable=False, index=True)
    movement_type = db.Column(db.Enum(CashMovementType, name="cash_movement_type"), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(500), nullable=True)
    source = db.Column(db.String(255), nullable=True)

    status = db.Column(db.Enum(TransactionStatus, name="cash_movement_status"), nullable=False, default=TransactionStatus.ACTIVE)
    voided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(500), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    voided_by = db.relationship("User", foreign_keys=[voided_by_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_cash_movement_amount_positive"),
    )

    def __repr__(self):
        return f"<HistoricalCashMovement {self.movement_date} {self.movement_type.value} {self.amount}>"


# ---------------------------------------------------------------------------
# Collection Session / Daily Reconciliation
# ---------------------------------------------------------------------------

class CollectionSession(db.Model):
    __tablename__ = "collection_sessions"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, unique=True, index=True)

    mukululo_system_total = db.Column(db.Integer, nullable=False, default=0)
    friday_system_total = db.Column(db.Integer, nullable=False, default=0)
    sunday_system_total = db.Column(db.Integer, nullable=False, default=0)

    physical_cash_counted = db.Column(db.Integer, nullable=True)
    difference = db.Column(db.Integer, nullable=True)
    status = db.Column(db.Enum(SessionStatus, name="session_status"), nullable=True)

    notes = db.Column(db.Text, nullable=True)

    # Where the day's money is accounted for, besides physical_cash_counted. All declared by the user, never
    # pre-filled. NULL = nothing recorded. Reconciliation notes only: no figure elsewhere reads these.
    # mobile_money_held = money still in a PERSONAL Mobile Money wallet. It is written down for follow-up but is NOT
    # counted as accounted for: only the organisation's authorised accounts, the safe, the bank and an authorised
    # disbursement secure money.
    mobile_money_held = db.Column(db.Integer, nullable=True)
    mobile_money_org = db.Column(db.Integer, nullable=True)                 # in an authorised organisation Mobile Money account
    mobile_money_org_account = db.Column(db.String(120), nullable=True)     # which authorised account (a name from Settings)
    banked_direct = db.Column(db.Integer, nullable=True)
    paid_out = db.Column(db.Integer, nullable=True)
    reconciled_expected = db.Column(db.Integer, nullable=True)   # the day's total when the user last reconciled it
    reconciled_at = db.Column(db.DateTime, nullable=True)        # the actual reconciliation moment (the date above is the collection date)
    reconciled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    variance_accepted_amount = db.Column(db.Integer, nullable=True)   # signed (accounted - expected) an Admin accepted
    variance_accepted_reason = db.Column(db.String(300), nullable=True)
    variance_accepted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    variance_accepted_at = db.Column(db.DateTime, nullable=True)
    # Fingerprint of the day's ACTIVE entries (who, how much, how paid, which record) when last reconciled, so a
    # change that leaves the total the same (another contributor, another method, a replaced entry) is still seen.
    reconciled_fingerprint = db.Column(db.String(64), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    reconciled_by = db.relationship("User", foreign_keys=[reconciled_by_id])
    variance_accepted_by = db.relationship("User", foreign_keys=[variance_accepted_by_id])

    @property
    def grand_total(self):
        return self.mukululo_system_total + self.friday_system_total + self.sunday_system_total

    def __repr__(self):
        return f"<CollectionSession {self.date} {self.status}>"


# ---------------------------------------------------------------------------
# Bank Accounts, Deposits, Adjustments, Reconciliation
# ---------------------------------------------------------------------------

class BankAccount(db.Model):
    __tablename__ = "bank_accounts"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False, unique=True)
    fund_type = db.Column(db.Enum(FundType, name="bank_account_fund_type"), nullable=False)

    opening_balance = db.Column(db.Integer, nullable=False, default=0)
    opening_balance_date = db.Column(db.Date, nullable=True)

    notes = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def __repr__(self):
        return f"<BankAccount {self.name}>"


class BankDeposit(db.Model):
    """Money moving from cash-in-hand into a bank account.

    ``fund`` is which fund the money legally BELONGS TO (ownership).
    ``bank_account_id`` is where it was PHYSICALLY deposited - these can
    differ (e.g. Friday/Sunday money temporarily deposited into the
    Mukululo bank account while a prior loan is being repaid) and that
    must never silently change ownership.
    """
    __tablename__ = "bank_deposits"

    id = db.Column(db.Integer, primary_key=True)
    deposit_date = db.Column(db.Date, nullable=False, index=True)
    fund = db.Column(db.Enum(FundType, name="deposit_fund_type"), nullable=False, index=True)
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_accounts.id"), nullable=False)

    amount = db.Column(db.Integer, nullable=False)
    reference = db.Column(db.String(150), nullable=True)
    slip_reference = db.Column(db.String(150), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    exceeds_available = db.Column(db.Boolean, nullable=False, default=False)
    override_reason = db.Column(db.String(500), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    bank_account = db.relationship("BankAccount", backref="deposits")
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_deposit_amount_positive"),
    )

    def __repr__(self):
        return f"<BankDeposit {self.deposit_date} {self.fund.value} {self.amount}>"


class BankAdjustment(db.Model):
    __tablename__ = "bank_adjustments"

    id = db.Column(db.Integer, primary_key=True)
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_accounts.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    direction = db.Column(db.Enum(AdjustmentDirection, name="adjustment_direction"), nullable=False)
    reason = db.Column(db.String(500), nullable=False)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    bank_account = db.relationship("BankAccount", backref="adjustments")
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_adjustment_amount_positive"),
    )

    @property
    def signed_amount(self):
        return self.amount if self.direction == AdjustmentDirection.INCREASE else -self.amount


class BankReconciliation(db.Model):
    __tablename__ = "bank_reconciliations"

    id = db.Column(db.Integer, primary_key=True)
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_accounts.id"), nullable=False)
    balance_date = db.Column(db.Date, nullable=False)
    actual_balance = db.Column(db.Integer, nullable=False)
    estimated_balance_snapshot = db.Column(db.Integer, nullable=False)
    difference = db.Column(db.Integer, nullable=False)
    status = db.Column(db.Enum(ReconciliationStatus, name="reconciliation_status"), nullable=False)
    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    bank_account = db.relationship("BankAccount", backref="reconciliations")
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    def __repr__(self):
        return f"<BankReconciliation {self.bank_account_id} {self.balance_date} {self.status}>"


# ---------------------------------------------------------------------------
# Historical book detail (NON-POSTING attribution layer)
#
# These tables explain WHO contributed portions of money that is ALREADY
# inside HistoricalOfficialMonthlyTotal. They are deliberately not
# ContributionTransaction rows and nothing in app.services.totals,
# banking, daily close or reconciliation ever reads them - there is no
# code path from here into any accounting figure. See
# app/services/historical_book.py.
# ---------------------------------------------------------------------------

class BookBatchStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    FINALIZED = "FINALIZED"


class HistoricalBookBatch(db.Model):
    __tablename__ = "historical_book_batches"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.String(500), nullable=True)
    status = db.Column(db.Enum(BookBatchStatus, name="book_batch_status", native_enum=False, length=20),
                       nullable=False, default=BookBatchStatus.DRAFT)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    finalized_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    finalized_at = db.Column(db.DateTime, nullable=True)
    finalize_note = db.Column(db.String(500), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    finalized_by = db.relationship("User", foreign_keys=[finalized_by_id])
    entries = db.relationship("HistoricalBookEntry", back_populates="batch", lazy="dynamic")

    @property
    def is_finalized(self):
        return self.status == BookBatchStatus.FINALIZED


class HistoricalBookEntry(db.Model):
    """One transcribed line of the old handwritten collection book.

    ``contributor_id`` stays NULL until an Admin explicitly matches the row.
    Never populated by fuzzy matching. ``amount`` is integer UGX.
    """
    __tablename__ = "historical_book_entries"

    id = db.Column(db.Integer, primary_key=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("historical_book_batches.id"), nullable=False, index=True)

    source_page = db.Column(db.String(50), nullable=False)
    source_row = db.Column(db.String(50), nullable=True)

    collection_date = db.Column(db.Date, nullable=False, index=True)
    collection_type = db.Column(db.Enum(CollectionType, name="book_collection_type", native_enum=False, length=20),
                                nullable=False, index=True)

    book_name = db.Column(db.String(200), nullable=False)             # exactly as transcribed
    book_name_normalized = db.Column(db.String(200), nullable=False, index=True)  # lookup only
    amount = db.Column(db.Integer, nullable=False)
    reported_date = db.Column(db.Date, nullable=True)                  # only when genuinely known
    note = db.Column(db.String(500), nullable=True)

    # Source detail kept exactly as transcribed (all optional, display/audit only).
    raw_line = db.Column(db.String(500), nullable=True)               # the original book line
    raw_date = db.Column(db.String(60), nullable=True)                # the date text as written in the book
    review_note = db.Column(db.String(500), nullable=True)            # transcription review flag(s), never shown on AGM statements

    # Identity match - explicit Admin action only.
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=True, index=True)
    match_source = db.Column(db.String(20), nullable=True)            # "MANUAL" | "ALIAS" when matched
    matched_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    matched_at = db.Column(db.DateTime, nullable=True)

    # Duplicate / review controls.
    source_fingerprint = db.Column(db.String(64), nullable=False, unique=True)
    row_fingerprint = db.Column(db.String(64), nullable=False, index=True)
    duplicate_reviewed = db.Column(db.Boolean, nullable=False, default=False)

    excluded = db.Column(db.Boolean, nullable=False, default=False)
    excluded_reason = db.Column(db.String(500), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    batch = db.relationship("HistoricalBookBatch", back_populates="entries")
    contributor = db.relationship("Contributor", foreign_keys=[contributor_id])
    matched_by = db.relationship("User", foreign_keys=[matched_by_id])
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_book_entry_amount_positive"),
        Index("ix_book_entries_date_type", "collection_date", "collection_type"),
    )

    @property
    def is_matched(self):
        return self.contributor_id is not None


class MukululoBookStaging(db.Model):
    """TEMPORARY migration-stage holding row for a Mukululo book line whose amount
    could not be read from the source workbook.

    It is deliberately NOT a HistoricalBookEntry: those require a positive amount
    and feed the strict-cutover statements, and nothing here may ever look like
    money. A staging row has no amount until an Admin reads it off the physical
    book; only then is it promoted (``entry_id``) into the normal historical
    architecture. It is never counted in any total, report or statement.
    """
    __tablename__ = "mukululo_book_staging"

    NEEDS_AMOUNT = "NEEDS_AMOUNT"
    RESOLVED = "RESOLVED"
    EXCLUDED = "EXCLUDED"

    id = db.Column(db.Integer, primary_key=True)
    source_page = db.Column(db.String(50), nullable=False)
    source_row = db.Column(db.String(50), nullable=False)
    collection_date = db.Column(db.Date, nullable=False)
    raw_date = db.Column(db.String(60), nullable=True)
    book_name = db.Column(db.String(200), nullable=False)             # exactly as transcribed
    raw_line = db.Column(db.String(500), nullable=True)
    review_note = db.Column(db.String(500), nullable=True)

    batch_id = db.Column(db.Integer, db.ForeignKey("historical_book_batches.id"), nullable=True)
    status = db.Column(db.String(20), nullable=False, default=NEEDS_AMOUNT, index=True)
    amount = db.Column(db.Integer, nullable=True)                       # only once an Admin supplies it
    entry_id = db.Column(db.Integer, db.ForeignKey("historical_book_entries.id"), nullable=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    exclusion_reason = db.Column(db.String(500), nullable=True)
    excluded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    excluded_at = db.Column(db.DateTime, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    entry = db.relationship("HistoricalBookEntry", foreign_keys=[entry_id])
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_id])
    excluded_by = db.relationship("User", foreign_keys=[excluded_by_id])
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    __table_args__ = (
        CheckConstraint("amount IS NULL OR amount > 0", name="ck_book_staging_amount_positive"),
        UniqueConstraint("source_page", "source_row", name="uq_book_staging_source"),
    )


class HistoricalBookAlias(db.Model):
    """An Admin-confirmed EXACT book-name -> contributor mapping, remembered
    for later identical labels. Only ever created by an explicit Admin
    action; used to pre-fill a suggestion, never to attribute silently."""
    __tablename__ = "historical_book_aliases"

    id = db.Column(db.Integer, primary_key=True)
    book_name_normalized = db.Column(db.String(200), nullable=False, unique=True)
    display_name = db.Column(db.String(200), nullable=False)
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=False, index=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    contributor = db.relationship("Contributor", foreign_keys=[contributor_id])
    created_by = db.relationship("User", foreign_keys=[created_by_id])


class ContributorAnnualMukululoTarget(db.Model):
    """Optional declared yearly Mukululo target. Presentation only - zero
    accounting effect, never required."""
    __tablename__ = "contributor_annual_mukululo_targets"

    id = db.Column(db.Integer, primary_key=True)
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    note = db.Column(db.String(300), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    contributor = db.relationship("Contributor", foreign_keys=[contributor_id])

    __table_args__ = (
        UniqueConstraint("contributor_id", "year", name="uq_target_contributor_year"),
        CheckConstraint("amount > 0", name="ck_target_amount_positive"),
        CheckConstraint("year >= 2000 AND year <= 2100", name="ck_target_year_range"),
    )


# ---------------------------------------------------------------------------
# Mukululo Use / Disbursement (fund ledger - separate from contributions)
# ---------------------------------------------------------------------------

class MukululoSourceType(str, enum.Enum):
    """WHERE the physical money came from when a use was paid. Entirely
    separate from the fund ALLOCATION (which collection months fund it)."""
    UNBANKED_CASH = "UNBANKED_CASH"          # cash collected, not yet banked
    BANKED_FUNDS = "BANKED_FUNDS"            # paid out of a bank account
    PREBANK_RECORDED = "PREBANK_RECORDED"    # already deducted via a HistoricalCashMovement

PAYMENT_METHODS = {"CASH": "Cash", "MOBILE_MONEY": "Mobile money", "BANK_TRANSFER": "Bank transfer",
                   "CHEQUE": "Cheque", "OTHER": "Other"}
# How a contribution arrived (Collect). Separate from PAYMENT_METHODS, which is how a disbursement was paid.
RECEIPT_METHODS = {"CASH": "Cash", "MOBILE_MONEY": "Mobile money", "BANK": "Bank", "OTHER": "Other"}


class MukululoDisbursement(db.Model):
    """Mukululo fund money USED for a purpose (land, expenses, projects...).

    Reduces the AVAILABLE Mukululo fund balance only. It never touches a
    contribution, a contributor total, a historical official total or the
    historical book attribution. The money it spends is traced, month by
    month, in ``allocations`` (always summing exactly to ``amount``).
    Never hard-deleted: voiding keeps the row and releases its allocations.
    """
    __tablename__ = "mukululo_disbursements"

    id = db.Column(db.Integer, primary_key=True)
    use_date = db.Column(db.Date, nullable=False, index=True)
    amount = db.Column(db.Integer, nullable=False)  # integer UGX
    purpose = db.Column(db.String(200), nullable=False)
    recipient = db.Column(db.String(200), nullable=True)
    reference = db.Column(db.String(200), nullable=True)
    note = db.Column(db.String(500), nullable=True)
    # How it was paid (CASH, MOBILE_MONEY, BANK_TRANSFER, CHEQUE, OTHER). NULL for uses saved before it was asked.
    payment_method = db.Column(db.String(20), nullable=True)

    status = db.Column(db.Enum(TransactionStatus, name="mukululo_disbursement_status", native_enum=False, length=10),
                       nullable=False, default=TransactionStatus.ACTIVE)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    voided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(500), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])
    voided_by = db.relationship("User", foreign_keys=[voided_by_id])
    allocations = db.relationship("MukululoDisbursementAllocation", backref="disbursement",
                                  order_by="MukululoDisbursementAllocation.source_year.desc(), "
                                           "MukululoDisbursementAllocation.source_month.desc()")
    sources = db.relationship("MukululoDisbursementSource", backref="disbursement",
                              order_by="MukululoDisbursementSource.id")

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_mukululo_disbursement_amount_positive"),
    )

    @property
    def is_active(self):
        return self.status == TransactionStatus.ACTIVE

    def source_amount(self, source_type):
        return sum(x.amount for x in self.sources if x.source_type == source_type)

    @property
    def payment_method_label(self):
        return PAYMENT_METHODS.get(self.payment_method, "Not recorded")

    @property
    def source_recorded(self):
        """False only for a legacy use saved before payment sources existed."""
        return bool(self.sources)

    @property
    def source_label(self):
        if not self.sources:
            return "Not recorded"
        names = {MukululoSourceType.UNBANKED_CASH: "Unbanked cash",
                 MukululoSourceType.BANKED_FUNDS: "Banked funds",
                 MukululoSourceType.PREBANK_RECORDED: "Historical pre-bank cash"}
        return " + ".join(names[x.source_type] for x in self.sources)


class MukululoDisbursementAllocation(db.Model):
    """How much of a disbursement was funded from one month's Mukululo
    collections. Rows are immutable once written; a void releases them by
    ignoring allocations of non-ACTIVE disbursements."""
    __tablename__ = "mukululo_disbursement_allocations"

    id = db.Column(db.Integer, primary_key=True)
    disbursement_id = db.Column(db.Integer, db.ForeignKey("mukululo_disbursements.id"), nullable=False, index=True)
    source_year = db.Column(db.Integer, nullable=False)
    source_month = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_mukululo_alloc_amount_positive"),
        CheckConstraint("source_month >= 1 AND source_month <= 12", name="ck_mukululo_alloc_month_range"),
        UniqueConstraint("disbursement_id", "source_year", "source_month", name="uq_mukululo_alloc_month"),
        Index("ix_mukululo_alloc_period", "source_year", "source_month"),
    )


class MukululoDisbursementSource(db.Model):
    """Where the physical money for a use came from (payment source).

    One use has one row per source type (at most one of each), and the rows
    always sum exactly to the use amount. Immutable once written; a void
    releases them (only ACTIVE uses are ever counted).

      UNBANKED_CASH     reduces cash awaiting banking by ``amount``.
      BANKED_FUNDS      reduces the chosen bank account through a normal
                        BankAdjustment (DECREASE); a void adds the opposite
                        INCREASE adjustment. Both are linked here.
      PREBANK_RECORDED  the same payment already sits in a
                        HistoricalCashMovement, so cash awaiting banking is
                        NOT reduced a second time. The movement is linked
                        and never altered.
    """
    __tablename__ = "mukululo_disbursement_sources"

    id = db.Column(db.Integer, primary_key=True)
    disbursement_id = db.Column(db.Integer, db.ForeignKey("mukululo_disbursements.id"), nullable=False, index=True)
    source_type = db.Column(db.Enum(MukululoSourceType, name="mukululo_source_type", native_enum=False, length=20),
                            nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_accounts.id"), nullable=True)
    bank_adjustment_id = db.Column(db.Integer, db.ForeignKey("bank_adjustments.id"), nullable=True)
    reversal_adjustment_id = db.Column(db.Integer, db.ForeignKey("bank_adjustments.id"), nullable=True)
    cash_movement_id = db.Column(db.Integer, db.ForeignKey("historical_cash_movements.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    bank_account = db.relationship("BankAccount", foreign_keys=[bank_account_id])
    bank_adjustment = db.relationship("BankAdjustment", foreign_keys=[bank_adjustment_id])
    reversal_adjustment = db.relationship("BankAdjustment", foreign_keys=[reversal_adjustment_id])
    cash_movement = db.relationship("HistoricalCashMovement", foreign_keys=[cash_movement_id])

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_mukululo_source_amount_positive"),
        CheckConstraint("source_type <> 'BANKED_FUNDS' OR (bank_account_id IS NOT NULL AND bank_adjustment_id IS NOT NULL)",
                        name="ck_mukululo_source_banked_links"),
        CheckConstraint("source_type <> 'PREBANK_RECORDED' OR cash_movement_id IS NOT NULL",
                        name="ck_mukululo_source_prebank_link"),
        UniqueConstraint("disbursement_id", "source_type", name="uq_mukululo_source_type"),
    )


# ---------------------------------------------------------------------------
# Audit Log (generic, used across the app for financially sensitive changes)
# ---------------------------------------------------------------------------

class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    entity_type = db.Column(db.String(80), nullable=False, index=True)
    entity_id = db.Column(db.Integer, nullable=True, index=True)
    action = db.Column(db.Enum(AuditAction, name="audit_action"), nullable=False)

    before_json = db.Column(db.Text, nullable=True)
    after_json = db.Column(db.Text, nullable=True)
    reason = db.Column(db.String(500), nullable=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    timestamp = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    ip_address = db.Column(db.String(64), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id])

    def __repr__(self):
        return f"<AuditLog {self.entity_type}#{self.entity_id} {self.action.value}>"


# ---------------------------------------------------------------------------
# App Settings (key/value)
# ---------------------------------------------------------------------------

class AppSetting(db.Model):
    __tablename__ = "app_settings"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), nullable=False, unique=True)
    value = db.Column(db.Text, nullable=True)

    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    def __repr__(self):
        return f"<AppSetting {self.key}={self.value}>"
