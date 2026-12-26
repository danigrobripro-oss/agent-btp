"""Durcissement sécurité : idempotence webhooks Stripe, périodes d'abonnement Pro,
journalisation des refus d'accès aux coordonnées (RGPD).

Revision ID: 7c4e2a91f0b3
Revises: 3a9d8e6c1f42
"""
from alembic import op
import sqlalchemy as sa


revision = "7c4e2a91f0b3"
down_revision = "3a9d8e6c1f42"
branch_labels = None
depends_on = None


def _table_exists(table_name: str) -> bool:
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def _add_column_if_missing(table_name: str, column: sa.Column) -> None:
    if not _table_exists(table_name):
        return
    columns = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_columns(table_name)
    }
    if column.name not in columns:
        op.add_column(table_name, column)


def upgrade() -> None:
    if not _table_exists("stripe_processed_events"):
        op.create_table(
            "stripe_processed_events",
            sa.Column("event_id", sa.String(length=255), nullable=False),
            sa.Column("event_type", sa.String(length=100), nullable=True),
            sa.Column("processed_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("event_id"),
        )

    _add_column_if_missing(
        "pro_agent_subscriptions",
        sa.Column("current_period_start", sa.DateTime(), nullable=True),
    )

    _add_column_if_missing(
        "lead_access_logs",
        sa.Column(
            "refuse",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    _add_column_if_missing(
        "lead_access_logs",
        sa.Column("motif", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    if _table_exists("lead_access_logs"):
        columns = {
            item["name"]
            for item in sa.inspect(op.get_bind()).get_columns("lead_access_logs")
        }
        if "motif" in columns:
            op.drop_column("lead_access_logs", "motif")
        if "refuse" in columns:
            op.drop_column("lead_access_logs", "refuse")
    if _table_exists("pro_agent_subscriptions"):
        columns = {
            item["name"]
            for item in sa.inspect(op.get_bind()).get_columns(
                "pro_agent_subscriptions"
            )
        }
        if "current_period_start" in columns:
            op.drop_column("pro_agent_subscriptions", "current_period_start")
    if _table_exists("stripe_processed_events"):
        op.drop_table("stripe_processed_events")
