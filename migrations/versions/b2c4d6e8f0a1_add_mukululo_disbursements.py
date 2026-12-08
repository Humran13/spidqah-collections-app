"""Add Mukululo use / disbursement ledger

Purely additive: two new tables. No existing table, row or constraint is
changed, and no data is migrated: the pre-existing pooled pre-bank "issued"
cash (historical_issued_allocated / historical_cash_movements) is a
different, cash-layer figure and is deliberately left exactly as it is.

Revision ID: b2c4d6e8f0a1
Revises: 8f3a1c5d7b92
Create Date: 2026-12-08 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b2c4d6e8f0a1'
down_revision = '8f3a1c5d7b92'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('mukululo_disbursements',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('use_date', sa.Date(), nullable=False),
    sa.Column('amount', sa.Integer(), nullable=False),
    sa.Column('purpose', sa.String(length=200), nullable=False),
    sa.Column('recipient', sa.String(length=200), nullable=True),
    sa.Column('reference', sa.String(length=200), nullable=True),
    sa.Column('note', sa.String(length=500), nullable=True),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by_id', sa.Integer(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.Column('voided_by_id', sa.Integer(), nullable=True),
    sa.Column('voided_at', sa.DateTime(), nullable=True),
    sa.Column('void_reason', sa.String(length=500), nullable=True),
    sa.CheckConstraint('amount > 0', name='ck_mukululo_disbursement_amount_positive'),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['voided_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('mukululo_disbursements', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_mukululo_disbursements_use_date'), ['use_date'], unique=False)

    op.create_table('mukululo_disbursement_allocations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('disbursement_id', sa.Integer(), nullable=False),
    sa.Column('source_year', sa.Integer(), nullable=False),
    sa.Column('source_month', sa.Integer(), nullable=False),
    sa.Column('amount', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('amount > 0', name='ck_mukululo_alloc_amount_positive'),
    sa.CheckConstraint('source_month >= 1 AND source_month <= 12', name='ck_mukululo_alloc_month_range'),
    sa.ForeignKeyConstraint(['disbursement_id'], ['mukululo_disbursements.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('disbursement_id', 'source_year', 'source_month', name='uq_mukululo_alloc_month')
    )
    with op.batch_alter_table('mukululo_disbursement_allocations', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_mukululo_disbursement_allocations_disbursement_id'), ['disbursement_id'], unique=False)
        batch_op.create_index('ix_mukululo_alloc_period', ['source_year', 'source_month'], unique=False)


def downgrade():
    with op.batch_alter_table('mukululo_disbursement_allocations', schema=None) as batch_op:
        batch_op.drop_index('ix_mukululo_alloc_period')
        batch_op.drop_index(batch_op.f('ix_mukululo_disbursement_allocations_disbursement_id'))
    op.drop_table('mukululo_disbursement_allocations')
    with op.batch_alter_table('mukululo_disbursements', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_mukululo_disbursements_use_date'))
    op.drop_table('mukululo_disbursements')
