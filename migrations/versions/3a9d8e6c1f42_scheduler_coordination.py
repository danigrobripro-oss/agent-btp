"""Persist scheduler slots and ROI delivery deduplication.

Revision ID: 3a9d8e6c1f42
Revises: 2df777bd4e70
"""

from alembic import op
import sqlalchemy as sa


revision = "3a9d8e6c1f42"
down_revision = "2df777bd4e70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduler_job_states",
        sa.Column("job_name", sa.String(length=80), nullable=False),
        sa.Column("last_successful_slot", sa.String(length=32), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("job_name"),
    )
    op.create_table(
        "scheduler_job_deliveries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_name", sa.String(length=80), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=False),
        sa.Column("period_key", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "job_name",
            "recipient_id",
            "period_key",
            name="uq_scheduler_delivery_job_recipient_period",
        ),
    )


def downgrade() -> None:
    op.drop_table("scheduler_job_deliveries")
    op.drop_table("scheduler_job_states")
