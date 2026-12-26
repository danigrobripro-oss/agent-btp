"""Missions Pro multi-étapes ordonnées, persistantes et reprenables.

Crée la table pro_missions : étapes ordonnées avec dépendances, statut par
étape, statut global (ready/in_progress/waiting_confirmation/partial_error/...),
clé d'idempotence unique par artisan (prévention des doubles créations) et
historique de reprise. Les écritures/finances Laz restent portées par
pro_pending_actions (confirmation humaine obligatoire).

Note : comme pro_pending_actions, la table est aussi créée au runtime par
db.create_all(). Cette migration est défensive : elle crée la table si elle
est absente (base fraîche migrée de zéro), sinon elle complète les index manquants.

Revision ID: b7e4a1c2d903
Revises: 9f2a7c41d6e8, c4d5e6f7a8b9
"""
from alembic import op
import sqlalchemy as sa


revision = "b7e4a1c2d903"
down_revision = ("9f2a7c41d6e8", "c4d5e6f7a8b9")
branch_labels = None
depends_on = None


def _table_exists(table_name: str) -> bool:
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def _create_index_if_missing(
    index_name: str,
    table_name: str,
    columns: list[str],
) -> None:
    if not _table_exists(table_name):
        return
    existing = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes(table_name)
    }
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=False)


def upgrade() -> None:
    if not _table_exists("pro_missions"):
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
    _create_index_if_missing(
        "idx_pro_mission_artisan_status",
        "pro_missions",
        ["artisan_id", "status"],
    )
    _create_index_if_missing(
        "idx_pro_mission_artisan_conversation",
        "pro_missions",
        ["artisan_id", "conversation_id"],
    )


def downgrade() -> None:
    if not _table_exists("pro_missions"):
        return
    existing = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes("pro_missions")
    }
    for index_name in (
        "idx_pro_mission_artisan_conversation",
        "idx_pro_mission_artisan_status",
    ):
        if index_name in existing:
            op.drop_index(index_name, table_name="pro_missions")
    op.drop_table("pro_missions")
