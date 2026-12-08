"""Add historical book detail (non-posting) and optional Mukululo targets

Purely additive: four new tables, no change to any existing table or row.
The historical book tables are an attribution layer only - they hold no
posting money and nothing in the accounting code reads them.

Revision ID: 8f3a1c5d7b92
Revises: 4da8924fa6ad
Create Date: 2026-12-08 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '8f3a1c5d7b92'
down_revision = '4da8924fa6ad'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('historical_book_batches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=150), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('finalized_by_id', sa.Integer(), nullable=True),
    sa.Column('finalized_at', sa.DateTime(), nullable=True),
    sa.Column('finalize_note', sa.String(length=500), nullable=True),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['finalized_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )

    op.create_table('historical_book_entries',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=False),
    sa.Column('source_page', sa.String(length=50), nullable=False),
    sa.Column('source_row', sa.String(length=50), nullable=True),
    sa.Column('collection_date', sa.Date(), nullable=False),
    sa.Column('collection_type', sa.String(length=20), nullable=False),
    sa.Column('book_name', sa.String(length=200), nullable=False),
    sa.Column('book_name_normalized', sa.String(length=200), nullable=False),
    sa.Column('amount', sa.Integer(), nullable=False),
    sa.Column('reported_date', sa.Date(), nullable=True),
    sa.Column('note', sa.String(length=500), nullable=True),
    sa.Column('contributor_id', sa.Integer(), nullable=True),
    sa.Column('match_source', sa.String(length=20), nullable=True),
    sa.Column('matched_by_id', sa.Integer(), nullable=True),
    sa.Column('matched_at', sa.DateTime(), nullable=True),
    sa.Column('source_fingerprint', sa.String(length=64), nullable=False),
    sa.Column('row_fingerprint', sa.String(length=64), nullable=False),
    sa.Column('duplicate_reviewed', sa.Boolean(), nullable=False),
    sa.Column('excluded', sa.Boolean(), nullable=False),
    sa.Column('excluded_reason', sa.String(length=500), nullable=True),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by_id', sa.Integer(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint('amount > 0', name='ck_book_entry_amount_positive'),
    sa.ForeignKeyConstraint(['batch_id'], ['historical_book_batches.id'], ),
    sa.ForeignKeyConstraint(['contributor_id'], ['contributors.id'], ),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['matched_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_fingerprint')
    )
    with op.batch_alter_table('historical_book_entries', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_historical_book_entries_batch_id'), ['batch_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_historical_book_entries_collection_date'), ['collection_date'], unique=False)
        batch_op.create_index(batch_op.f('ix_historical_book_entries_collection_type'), ['collection_type'], unique=False)
        batch_op.create_index(batch_op.f('ix_historical_book_entries_book_name_normalized'), ['book_name_normalized'], unique=False)
        batch_op.create_index(batch_op.f('ix_historical_book_entries_contributor_id'), ['contributor_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_historical_book_entries_row_fingerprint'), ['row_fingerprint'], unique=False)
        batch_op.create_index('ix_book_entries_date_type', ['collection_date', 'collection_type'], unique=False)

    op.create_table('historical_book_aliases',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('book_name_normalized', sa.String(length=200), nullable=False),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('contributor_id', sa.Integer(), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by_id', sa.Integer(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['contributor_id'], ['contributors.id'], ),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('book_name_normalized')
    )
    with op.batch_alter_table('historical_book_aliases', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_historical_book_aliases_contributor_id'), ['contributor_id'], unique=False)

    op.create_table('contributor_annual_mukululo_targets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('contributor_id', sa.Integer(), nullable=False),
    sa.Column('year', sa.Integer(), nullable=False),
    sa.Column('amount', sa.Integer(), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=True),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by_id', sa.Integer(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint('amount > 0', name='ck_target_amount_positive'),
    sa.CheckConstraint('year >= 2000 AND year <= 2100', name='ck_target_year_range'),
    sa.ForeignKeyConstraint(['contributor_id'], ['contributors.id'], ),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('contributor_id', 'year', name='uq_target_contributor_year')
    )
    with op.batch_alter_table('contributor_annual_mukululo_targets', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_contributor_annual_mukululo_targets_contributor_id'), ['contributor_id'], unique=False)


def downgrade():
    op.drop_table('contributor_annual_mukululo_targets')
    op.drop_table('historical_book_aliases')
    op.drop_table('historical_book_entries')
    op.drop_table('historical_book_batches')
