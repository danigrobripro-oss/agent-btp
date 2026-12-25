"""File persistante de reprise Marketplace → Laz.

Revision ID: 9f2a7c41d6e8
Revises: 8f3a2b1c9d04
"""
from alembic import op
import sqlalchemy as sa


revision = "9f2a7c41d6e8"
down_revision = "8f3a2b1c9d04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "pro_marketplace_sync_jobs" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "pro_marketplace_sync_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
            sa.Column("lead_id", sa.Integer(), sa.ForeignKey("leads.id", ondelete="CASCADE"), nullable=False),
            sa.Column("laz_company_id", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("lead_id", "laz_company_id", name="uq_marketplace_sync_lead_company"),
        )
        op.create_index(
            "idx_marketplace_sync_status_next",
            "pro_marketplace_sync_jobs",
            ["status", "next_attempt_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "pro_marketplace_sync_jobs" in sa.inspect(bind).get_table_names():
        op.drop_index("idx_marketplace_sync_status_next", table_name="pro_marketplace_sync_jobs")
        op.drop_table("pro_marketplace_sync_jobs")
