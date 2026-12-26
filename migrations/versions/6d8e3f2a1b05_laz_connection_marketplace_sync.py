"""Lot E : table pro_laz_connections pour la synchro Marketplace→Laz.

Crée la table pro_laz_connections qui stocke la connexion Laz persistante
d'un artisan : jeton délégué CHIFFRÉ (Fernet), scopes, expiration réelle du
jeton, et l'autorisation explicite de synchro (sync_enabled).

La table pro_laz_connections n'appartient pas à la chaîne Alembic historique
(les tables Pro sont créées au runtime par db.create_all()). Cette migration
est défensive : elle crée la table complète si elle est absente (base fraîche
migrée de zéro), sinon elle complète les index manquants.

Revision ID: 6d8e3f2a1b05
Revises: 5c7e2a91f0b4
"""
from alembic import op
import sqlalchemy as sa


revision = "6d8e3f2a1b05"
down_revision = "5c7e2a91f0b4"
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


def _create_laz_connections_table() -> None:
    op.create_table(
        "pro_laz_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "artisan_id",
            sa.Integer(),
            sa.ForeignKey("artisans.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("laz_company_id", sa.String(length=64), nullable=False),
        sa.Column("delegated_token", sa.Text(), nullable=False),
        sa.Column("delegated_scopes_json", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("sync_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "artisan_id",
            "laz_company_id",
            name="uq_laz_connection_artisan_company",
        ),
    )


def upgrade() -> None:
    if not _table_exists("pro_laz_connections"):
        _create_laz_connections_table()
    _create_index_if_missing(
        "idx_laz_connection_artisan",
        "pro_laz_connections",
        ["artisan_id"],
    )
    _create_index_if_missing(
        "idx_laz_connection_sync_enabled",
        "pro_laz_connections",
        ["sync_enabled"],
    )


def downgrade() -> None:
    if not _table_exists("pro_laz_connections"):
        return
    existing = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes("pro_laz_connections")
    }
    for index_name in (
        "idx_laz_connection_sync_enabled",
        "idx_laz_connection_artisan",
    ):
        if index_name in existing:
            op.drop_index(index_name, table_name="pro_laz_connections")
    op.drop_table("pro_laz_connections")
