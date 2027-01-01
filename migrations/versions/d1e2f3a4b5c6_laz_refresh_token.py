"""Ajoute le stockage chiffré du refresh token Laz sur pro_laz_connections.

Revision ID: d1e2f3a4b5c6
Revises: b7e4a1c2d903
"""
from alembic import op
import sqlalchemy as sa

revision = "d1e2f3a4b5c6"
down_revision = "b7e4a1c2d903"
branch_labels = None
depends_on = None


def _columns(table_name):
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table_name)}


def _table_exists(table_name):
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    if not _table_exists("pro_laz_connections"):
        return
    cols = _columns("pro_laz_connections")
    if "refresh_token" not in cols:
        op.add_column("pro_laz_connections", sa.Column("refresh_token", sa.Text(), nullable=True))
    if "refresh_expires_at" not in cols:
        op.add_column(
            "pro_laz_connections",
            sa.Column("refresh_expires_at", sa.DateTime(), nullable=True),
        )


def downgrade():
    if not _table_exists("pro_laz_connections"):
        return
    cols = _columns("pro_laz_connections")
    if "refresh_expires_at" in cols:
        op.drop_column("pro_laz_connections", "refresh_expires_at")
    if "refresh_token" in cols:
        op.drop_column("pro_laz_connections", "refresh_token")
