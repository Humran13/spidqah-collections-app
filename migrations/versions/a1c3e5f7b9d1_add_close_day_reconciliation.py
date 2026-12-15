"""close day reconciliation: payment method on contributions, accounted-for fields on daily closes

Purely additive, all nullable - nothing existing changes and no data is backfilled or invented.

Revision ID: a1c3e5f7b9d1
Revises: f6a8b0c2d4e5
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa

revision = "a1c3e5f7b9d1"
down_revision = "f6a8b0c2d4e5"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("contribution_transactions") as batch:
        batch.add_column(sa.Column("payment_method", sa.String(length=20), nullable=True))
    with op.batch_alter_table("collection_sessions") as batch:
        batch.add_column(sa.Column("mobile_money_held", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("banked_direct", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("paid_out", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("reconciled_expected", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("reconciled_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("reconciled_by_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("variance_accepted_amount", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("variance_accepted_reason", sa.String(length=300), nullable=True))
        batch.create_foreign_key("fk_collection_sessions_reconciled_by", "users", ["reconciled_by_id"], ["id"])


def downgrade():
    with op.batch_alter_table("collection_sessions") as batch:
        batch.drop_constraint("fk_collection_sessions_reconciled_by", type_="foreignkey")
        for col in ("variance_accepted_reason", "variance_accepted_amount", "reconciled_by_id", "reconciled_at",
                    "reconciled_expected", "paid_out", "banked_direct", "mobile_money_held"):
            batch.drop_column(col)
    with op.batch_alter_table("contribution_transactions") as batch:
        batch.drop_column("payment_method")
