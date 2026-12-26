"""Lot D : expiration réelle du jeton délégué sur les actions en attente.

Ajoute pro_pending_actions.delegated_expires_at : la véritable expiration du
jeton délégué Laz, telle que retournée par Laz à l'échange du code
(expires_in). La route confirm l'utilise pour refuser une action dont le
jeton a expiré (410 « reconnexion Laz requise ») au lieu de fabriquer une
expiration now+1h.

Note : la table pro_pending_actions n'appartient pas à la chaîne Alembic
historique (elle est créée au runtime par db.create_all()). Cette migration
est donc défensive : elle crée la table complète si elle est absente
(base fraîche migrée de zéro), sinon elle ajoute la colonne (base existante).

Revision ID: 5c7e2a91f0b4
Revises: 4b8f2c1d9e07
"""
from alembic import op
import sqlalchemy as sa


revision = "5c7e2a91f0b4"
down_revision = "4b8f2c1d9e07"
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


def _create_pending_actions_table() -> None:
    op.create_table(
        "pro_pending_actions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "artisan_id",
            sa.Integer(),
            sa.ForeignKey("artisans.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("laz_company_id", sa.String(length=64), nullable=False),
        sa.Column("delegated_token", sa.Text(), nullable=False),
        sa.Column("delegated_expires_at", sa.DateTime(), nullable=True),
        sa.Column("delegated_scopes_json", sa.Text(), nullable=False),
        sa.Column("action_type", sa.String(length=50), nullable=False),
        sa.Column("params_json", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def upgrade() -> None:
    if not _table_exists("pro_pending_actions"):
        _create_pending_actions_table()
    else:
        columns = {
            item["name"]
            for item in sa.inspect(op.get_bind()).get_columns(
                "pro_pending_actions"
            )
        }
        if "delegated_expires_at" not in columns:
            op.add_column(
                "pro_pending_actions",
                sa.Column("delegated_expires_at", sa.DateTime(), nullable=True),
            )
    _create_index_if_missing(
        "idx_pro_pending_action_artisan_status",
        "pro_pending_actions",
        ["artisan_id", "status"],
    )
    _create_index_if_missing(
        "idx_pro_pending_action_expires",
        "pro_pending_actions",
        ["expires_at"],
    )


def downgrade() -> None:
    if not _table_exists("pro_pending_actions"):
        return
    columns = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_columns("pro_pending_actions")
    }
    if "delegated_expires_at" in columns:
        op.drop_column("pro_pending_actions", "delegated_expires_at")
