"""close day: organisation Mobile Money, entry fingerprint, who accepted a difference

Purely additive, all nullable - nothing existing changes and no data is backfilled or invented. Existing
``mobile_money_held`` values are kept as they are but now mean "still in a personal wallet" (not counted).

Revision ID: b2d4f6a8c0e2
Revises: a1c3e5f7b9d1
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa

revision = "b2d4f6a8c0e2"
down_revision = "a1c3e5f7b9d1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("collection_sessions") as batch:
        batch.add_column(sa.Column("mobile_money_org", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("mobile_money_org_account", sa.String(length=120), nullable=True))
        batch.add_column(sa.Column("variance_accepted_by_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("variance_accepted_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("reconciled_fingerprint", sa.String(length=64), nullable=True))
        batch.create_foreign_key("fk_collection_sessions_accepted_by", "users", ["variance_accepted_by_id"], ["id"])


def downgrade():
    with op.batch_alter_table("collection_sessions") as batch:
        batch.drop_constraint("fk_collection_sessions_accepted_by", type_="foreignkey")
        for col in ("reconciled_fingerprint", "variance_accepted_at", "variance_accepted_by_id",
                    "mobile_money_org_account", "mobile_money_org"):
            batch.drop_column(col)
