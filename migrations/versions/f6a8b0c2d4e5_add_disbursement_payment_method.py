"""add payment_method to mukululo_disbursements

Revision ID: f6a8b0c2d4e5
Revises: e5f7a9b1c3d4
Create Date: 2026-12-12
"""
from alembic import op
import sqlalchemy as sa

revision = "f6a8b0c2d4e5"
down_revision = "e5f7a9b1c3d4"
branch_labels = None
depends_on = None


def upgrade():
    # Nullable: uses saved before this was asked stay "Not recorded" - nothing is invented.
    with op.batch_alter_table("mukululo_disbursements") as batch:
        batch.add_column(sa.Column("payment_method", sa.String(length=20), nullable=True))


def downgrade():
    with op.batch_alter_table("mukululo_disbursements") as batch:
        batch.drop_column("payment_method")
