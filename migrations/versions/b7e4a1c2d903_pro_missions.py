"""Missions Pro multi-étapes ordonnées, persistantes et reprenables.

Crée la table pro_missions : étapes ordonnées avec dépendances, statut par
étape, statut global (ready/in_progress/waiting_confirmation/partial_error/...),
clé d'idempotence unique par artisan (prévention des doubles créations) et
historique de reprise. Les écritures/finances Laz restent portées par
pro_pending_actions (confirmation humaine obligatoire).

Note : comme pro_pending_actions, la table est aussi créée au runtime par
db.create_all(). Cette migration est défensive : elle crée la table si elle
est absente (base fraîche migrée de zéro), sinon elle ne fait rien.

Revision ID: b7e4a1c2d903
Revises: 9f2a7c41d6e8, c4d5e6f7a8b9
"""
from alembic import op
import sqlalchemy as sa


revision = "b7e4a1c2d903"
down_revision = ("9f2a7c41d6e8", "c4d5e6f7a8b9")
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "pro_missions" in sa.inspect(bind).get_table_names():
        return
    op.create_table(
        "pro_missions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "artisan_id",
            sa.Integer(),
            sa.ForeignKey("artisans.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_id", sa.Integer(), nullable=True),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("input_text", sa.Text(), nullable=False),
        sa.Column("steps_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="draft"),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("history_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "artisan_id",
            "idempotency_key",
            name="uq_pro_mission_artisan_idempotency",
        ),
    )
    op.create_index(
        "idx_pro_mission_artisan_status",
        "pro_missions",
        ["artisan_id", "status"],
        unique=False,
    )
    op.create_index(
        "idx_pro_mission_artisan_conversation",
        "pro_missions",
        ["artisan_id", "conversation_id"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "pro_missions" not in sa.inspect(bind).get_table_names():
        return
    op.drop_index("idx_pro_mission_artisan_conversation", table_name="pro_missions")
    op.drop_index("idx_pro_mission_artisan_status", table_name="pro_missions")
    op.drop_table("pro_missions")
