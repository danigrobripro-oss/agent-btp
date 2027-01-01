"""International company registry, workspaces, teams and audit trail.

Revision ID: e2f4a6b8c0d2
Revises: d1e2f3a4b5c6
Create Date: 2027-01-01 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "e2f4a6b8c0d2"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company_entities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("legal_name", sa.String(length=255), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("trade_name", sa.String(length=255), nullable=True),
        sa.Column("former_names_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("country_code", sa.String(length=2), nullable=True),
        sa.Column("jurisdiction", sa.String(length=32), nullable=True),
        sa.Column("legal_form", sa.String(length=120), nullable=True),
        sa.Column("activity_status", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("creation_date", sa.String(length=32), nullable=True),
        sa.Column("closure_date", sa.String(length=32), nullable=True),
        sa.Column("address_street", sa.String(length=255), nullable=True),
        sa.Column("address_postal_code", sa.String(length=32), nullable=True),
        sa.Column("address_city", sa.String(length=120), nullable=True),
        sa.Column("address_formatted", sa.String(length=500), nullable=True),
        sa.Column("verification_status", sa.String(length=32), nullable=False, server_default="unverified"),
        sa.Column("merged_into_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_company_entities_country_name", "company_entities", ["country_code", "normalized_name"])
    op.create_index("ix_company_entities_normalized_name", "company_entities", ["normalized_name"])
    op.create_index("ix_company_entities_country_code", "company_entities", ["country_code"])

    op.create_table(
        "company_identifiers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("country_code", sa.String(length=2), nullable=False, server_default=""),
        sa.Column("jurisdiction", sa.String(length=32), nullable=True),
        sa.Column("id_type", sa.String(length=32), nullable=False),
        sa.Column("raw_value", sa.String(length=120), nullable=False),
        sa.Column("normalized_value", sa.String(length=120), nullable=False),
        sa.Column("authority_id", sa.String(length=80), nullable=True),
        sa.Column("source_provider", sa.String(length=64), nullable=True),
        sa.Column("verified_official", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("country_code", "id_type", "normalized_value", name="uq_company_identifier_norm"),
    )
    op.create_index("idx_company_identifier_company", "company_identifiers", ["company_id"])

    op.create_table(
        "company_source_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("source_tier", sa.String(length=40), nullable=False),
        sa.Column("official_confirmation", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source_url", sa.String(length=500), nullable=True),
        sa.Column("source_updated_at", sa.String(length=64), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.Column("freshness_status", sa.String(length=20), nullable=False, server_default="fresh"),
        sa.Column("conflicts_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("raw_payload_json", sa.Text(), nullable=True),
    )
    op.create_index("idx_company_source_company_provider", "company_source_records", ["company_id", "provider_id"])

    op.create_table(
        "company_merge_audits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("target_company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_type", sa.String(length=32), nullable=False, server_default="admin"),
        sa.Column("actor_id", sa.String(length=120), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "workspaces",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("workspace_type", sa.String(length=32), nullable=False, server_default="personal"),
        sa.Column("owner_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_workspaces_owner", "workspaces", ["owner_artisan_id"])

    op.create_table(
        "company_memberships",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("authority_role", sa.String(length=40), nullable=False, server_default="applicant"),
        sa.Column("verification_status", sa.String(length=32), nullable=False, server_default="pending_review"),
        sa.Column("verification_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("company_id", "artisan_id", name="uq_company_membership_artisan"),
    )

    op.create_table(
        "subscription_teams",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("owner_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("plan_code", sa.String(length=50), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="inactive"),
        sa.Column("seat_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True),
        sa.Column("current_period_end", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "stripe_subscription_id",
            name="uq_subscription_teams_stripe_subscription",
        ),
    )
    op.create_index("idx_subscription_teams_owner", "subscription_teams", ["owner_artisan_id"])

    op.create_table(
        "team_memberships",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("team_id", "artisan_id", name="uq_team_membership_artisan"),
    )
    op.create_index("idx_team_memberships_artisan", "team_memberships", ["artisan_id", "status"])

    op.create_table(
        "team_invitations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
        sa.Column("token_hash", sa.String(length=128), nullable=False, unique=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("invited_by_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True),
        sa.Column("accepted_by_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_team_invitations_team_status", "team_invitations", ["team_id", "status"])
    op.create_index("idx_team_invitations_email", "team_invitations", ["email"])

    op.create_table(
        "ecosystem_audit_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_artisan_id", sa.Integer(), nullable=True),
        sa.Column("actor_type", sa.String(length=32), nullable=False, server_default="user"),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=True),
        sa.Column("target_id", sa.String(length=120), nullable=True),
        sa.Column("context_workspace_id", sa.Integer(), nullable=True),
        sa.Column("details_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_eco_audit_action_created", "ecosystem_audit_events", ["action", "created_at"])
    op.create_index("idx_eco_audit_actor", "ecosystem_audit_events", ["actor_artisan_id"])


def downgrade() -> None:
    op.drop_table("ecosystem_audit_events")
    op.drop_table("team_invitations")
    op.drop_table("team_memberships")
    op.drop_table("subscription_teams")
    op.drop_table("company_memberships")
    op.drop_table("workspaces")
    op.drop_table("company_merge_audits")
    op.drop_table("company_source_records")
    op.drop_table("company_identifiers")
    op.drop_table("company_entities")
