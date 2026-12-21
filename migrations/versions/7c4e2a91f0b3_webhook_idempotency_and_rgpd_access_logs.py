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


def upgrade() -> None:
    # Idempotence des événements webhooks Stripe (refus des doublons).
    op.create_table(
        "stripe_processed_events",
        sa.Column("event_id", sa.String(length=255), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=True),
        sa.Column("processed_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )

    # Périodes de facturation synchronisées depuis l'objet Subscription Stripe.
    op.add_column(
        "pro_agent_subscriptions",
        sa.Column("current_period_start", sa.DateTime(), nullable=True),
    )

    # Traçabilité des REFUS d'accès aux coordonnées (RGPD).
    op.add_column(
        "lead_access_logs",
        sa.Column(
            "refuse",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "lead_access_logs",
        sa.Column("motif", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("lead_access_logs", "motif")
    op.drop_column("lead_access_logs", "refuse")
    op.drop_column("pro_agent_subscriptions", "current_period_start")
    op.drop_table("stripe_processed_events")
