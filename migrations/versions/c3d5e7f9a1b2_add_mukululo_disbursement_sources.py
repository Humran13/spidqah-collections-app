"""Add payment sources to Mukululo uses

Purely additive: one new table (mukululo_disbursement_sources). No existing
table, row or constraint is changed and nothing is back-filled: a use saved
before this revision simply has no source rows and is shown as "Not
recorded", with no effect on cash awaiting banking or any bank balance
(exactly the behaviour it had when it was recorded). The existing
historical_cash_movements / historical_issued_allocated data is untouched.

Revision ID: c3d5e7f9a1b2
Revises: b2c4d6e8f0a1
Create Date: 2026-12-09 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c3d5e7f9a1b2'
down_revision = 'b2c4d6e8f0a1'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('mukululo_disbursement_sources',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('disbursement_id', sa.Integer(), nullable=False),
    sa.Column('source_type', sa.Enum('UNBANKED_CASH', 'BANKED_FUNDS', 'PREBANK_RECORDED', name='mukululo_source_type', native_enum=False, length=20), nullable=False),
    sa.Column('amount', sa.Integer(), nullable=False),
    sa.Column('bank_account_id', sa.Integer(), nullable=True),
    sa.Column('bank_adjustment_id', sa.Integer(), nullable=True),
    sa.Column('reversal_adjustment_id', sa.Integer(), nullable=True),
    sa.Column('cash_movement_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('amount > 0', name='ck_mukululo_source_amount_positive'),
    sa.CheckConstraint("source_type <> 'BANKED_FUNDS' OR (bank_account_id IS NOT NULL AND bank_adjustment_id IS NOT NULL)", name='ck_mukululo_source_banked_links'),
    sa.CheckConstraint("source_type <> 'PREBANK_RECORDED' OR cash_movement_id IS NOT NULL", name='ck_mukululo_source_prebank_link'),
    sa.ForeignKeyConstraint(['bank_account_id'], ['bank_accounts.id'], ),
    sa.ForeignKeyConstraint(['bank_adjustment_id'], ['bank_adjustments.id'], ),
    sa.ForeignKeyConstraint(['cash_movement_id'], ['historical_cash_movements.id'], ),
    sa.ForeignKeyConstraint(['disbursement_id'], ['mukululo_disbursements.id'], ),
    sa.ForeignKeyConstraint(['reversal_adjustment_id'], ['bank_adjustments.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('disbursement_id', 'source_type', name='uq_mukululo_source_type')
    )
    with op.batch_alter_table('mukululo_disbursement_sources', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_mukululo_disbursement_sources_cash_movement_id'), ['cash_movement_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mukululo_disbursement_sources_disbursement_id'), ['disbursement_id'], unique=False)


def downgrade():
    with op.batch_alter_table('mukululo_disbursement_sources', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_mukululo_disbursement_sources_disbursement_id'))
        batch_op.drop_index(batch_op.f('ix_mukululo_disbursement_sources_cash_movement_id'))
    op.drop_table('mukululo_disbursement_sources')
