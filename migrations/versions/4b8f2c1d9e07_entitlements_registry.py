"""Lot C : registre central des abonnements et des droits.

Cree le catalogue des offres (plan_definitions), les droits effectifs
(entitlements) et leur tracabilite (subscription_events), et ajoute la colonne
plan_code a pro_agent_subscriptions.

Revision ID: 4b8f2c1d9e07
Revises: 7c4e2a91f0b3
"""
from alembic import op
import sqlalchemy as sa


revision = "4b8f2c1d9e07"
down_revision = "7c4e2a91f0b3"
branch_labels = None
depends_on = None


def _table_exists(table_name: str) -> bool:
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def _create_index_if_missing(
    index_name: str,
    table_name: str,
    columns: list[str],
    unique: bool = False,
) -> None:
    if not _table_exists(table_name):
        return
    existing = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes(table_name)
    }
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def _add_column_if_missing(table_name: str, column: sa.Column) -> None:
    if not _table_exists(table_name):
        return
    existing = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_columns(table_name)
    }
    if column.name not in existing:
        op.add_column(table_name, column)


def upgrade() -> None:
    if not _table_exists("plan_definitions"):
        op.create_table(
            "plan_definitions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("code", sa.String(length=50), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("price_cents", sa.Integer(), nullable=True),
            sa.Column("currency", sa.String(length=3), nullable=False),
            sa.Column("interval", sa.String(length=20), nullable=True),
            sa.Column("max_users", sa.Integer(), nullable=True),
            sa.Column("includes_laz", sa.Boolean(), nullable=False),
            sa.Column("includes_pro", sa.Boolean(), nullable=False),
            sa.Column("active_for_sale", sa.Boolean(), nullable=False),
            sa.Column("stripe_price_id", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("code"),
        )

    if not _table_exists("entitlements"):
        op.create_table(
            "entitlements",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("artisan_id", sa.Integer(), nullable=False),
            sa.Column("right", sa.String(length=50), nullable=False),
            sa.Column("plan_source", sa.String(length=50), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False),
            sa.Column("current_period_start", sa.DateTime(), nullable=True),
            sa.Column("current_period_end", sa.DateTime(), nullable=True),
            sa.Column("deferred_until", sa.DateTime(), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False),
            sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["artisan_id"], ["artisans.id"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(
        "idx_entitlement_artisan_right",
        "entitlements",
        ["artisan_id", "right"],
    )
    _create_index_if_missing(
        "idx_entitlement_artisan_status",
        "entitlements",
        ["artisan_id", "status"],
    )

    if not _table_exists("subscription_events"):
        op.create_table(
            "subscription_events",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("artisan_id", sa.Integer(), nullable=False),
            sa.Column("event_type", sa.String(length=50), nullable=False),
            sa.Column("plan_code", sa.String(length=50), nullable=True),
            sa.Column("stripe_event_id", sa.String(length=255), nullable=True),
            sa.Column("details_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["artisan_id"], ["artisans.id"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(
        "idx_subscription_event_artisan_created",
        "subscription_events",
        ["artisan_id", "created_at"],
    )

    _add_column_if_missing(
        "pro_agent_subscriptions",
        sa.Column("plan_code", sa.String(length=50), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("pro_agent_subscriptions", "plan_code")
    op.drop_index(
        "idx_subscription_event_artisan_created", table_name="subscription_events"
    )
    op.drop_table("subscription_events")
    op.drop_index("idx_entitlement_artisan_status", table_name="entitlements")
    op.drop_index("idx_entitlement_artisan_right", table_name="entitlements")
    op.drop_table("entitlements")
    op.drop_table("plan_definitions")
