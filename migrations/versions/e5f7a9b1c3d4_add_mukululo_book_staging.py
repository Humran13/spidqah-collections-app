"""Temporary staging table for Mukululo book lines whose amount is unreadable

Purely additive: one new table. Nothing existing changes. A staging row holds
a source line exactly as transcribed but has NO amount until an Admin supplies
it, at which point it is promoted into the normal historical_book_entries
architecture. It never counts toward any total.

Revision ID: e5f7a9b1c3d4
Revises: d4e6f8a0b2c3
Create Date: 2026-12-10 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e5f7a9b1c3d4'
down_revision = 'd4e6f8a0b2c3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'mukululo_book_staging',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('source_page', sa.String(length=50), nullable=False),
        sa.Column('source_row', sa.String(length=50), nullable=False),
        sa.Column('collection_date', sa.Date(), nullable=False),
        sa.Column('raw_date', sa.String(length=60), nullable=True),
        sa.Column('book_name', sa.String(length=200), nullable=False),
        sa.Column('raw_line', sa.String(length=500), nullable=True),
        sa.Column('review_note', sa.String(length=500), nullable=True),
        sa.Column('batch_id', sa.Integer(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=True),
        sa.Column('entry_id', sa.Integer(), nullable=True),
        sa.Column('resolved_by_id', sa.Integer(), nullable=True),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.Column('exclusion_reason', sa.String(length=500), nullable=True),
        sa.Column('excluded_by_id', sa.Integer(), nullable=True),
        sa.Column('excluded_at', sa.DateTime(), nullable=True),
        sa.Column('created_by_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('amount IS NULL OR amount > 0', name='ck_book_staging_amount_positive'),
        sa.ForeignKeyConstraint(['batch_id'], ['historical_book_batches.id']),
        sa.ForeignKeyConstraint(['created_by_id'], ['users.id']),
        sa.ForeignKeyConstraint(['entry_id'], ['historical_book_entries.id']),
        sa.ForeignKeyConstraint(['excluded_by_id'], ['users.id']),
        sa.ForeignKeyConstraint(['resolved_by_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('source_page', 'source_row', name='uq_book_staging_source'),
    )
    with op.batch_alter_table('mukululo_book_staging', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_mukululo_book_staging_status'), ['status'], unique=False)


def downgrade():
    with op.batch_alter_table('mukululo_book_staging', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_mukululo_book_staging_status'))
    op.drop_table('mukululo_book_staging')
