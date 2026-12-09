"""Keep the original book line / date text / review flag on historical book entries

Purely additive: three nullable text columns on historical_book_entries.
No row is modified, nothing is back-filled, no constraint changes. They only
carry the source detail of the old handwritten book so the one-time Mukululo
migration screen and contributor reports can show where a line came from.

Revision ID: d4e6f8a0b2c3
Revises: c3d5e7f9a1b2
Create Date: 2026-12-10 09:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd4e6f8a0b2c3'
down_revision = 'c3d5e7f9a1b2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('historical_book_entries', schema=None) as batch_op:
        batch_op.add_column(sa.Column('raw_line', sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column('raw_date', sa.String(length=60), nullable=True))
        batch_op.add_column(sa.Column('review_note', sa.String(length=500), nullable=True))


def downgrade():
    with op.batch_alter_table('historical_book_entries', schema=None) as batch_op:
        batch_op.drop_column('review_note')
        batch_op.drop_column('raw_date')
        batch_op.drop_column('raw_line')
