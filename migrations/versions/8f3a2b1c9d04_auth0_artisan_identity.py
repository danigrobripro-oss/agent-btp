"""Auth0 : colonnes d'identité externe sur la table artisans.

Ajoute de manière additive et défensive :
- ``artisans.auth0_issuer`` (VARCHAR(255), nullable)
- ``artisans.auth0_sub``    (VARCHAR(255), nullable)
- l'unicité du couple ``(auth0_issuer, auth0_sub)``
  (contrainte PostgreSQL, index unique SQLite).

Aucune donnée existante n'est modifiée : les comptes historiques conservent
``auth0_issuer`` / ``auth0_sub`` à NULL jusqu'à une association explicite via
``POST /api/auth/link``. ``Artisan.id`` reste l'identifiant métier interne.

La migration tolère les bases où les colonnes ont déjà été ajoutées par la
synchronisation additive au démarrage (init_db de database.py).

Revision ID: 8f3a2b1c9d04
Revises: 6d8e3f2a1b05
"""
from alembic import op
import sqlalchemy as sa


revision = "8f3a2b1c9d04"
down_revision = "6d8e3f2a1b05"
branch_labels = None
depends_on = None

_CONSTRAINT_NAME = "uq_artisan_auth0_identity"


def _inspector(bind):
    return sa.inspect(bind)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = _inspector(bind)
    if "artisans" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("artisans")}
    if "auth0_issuer" not in columns:
        op.add_column(
            "artisans",
            sa.Column("auth0_issuer", sa.String(length=255), nullable=True),
        )
    if "auth0_sub" not in columns:
        op.add_column(
            "artisans",
            sa.Column("auth0_sub", sa.String(length=255), nullable=True),
        )

    if bind.dialect.name == "postgresql":
        existing = {
            uc.get("name")
            for uc in _inspector(bind).get_unique_constraints("artisans")
        }
        if _CONSTRAINT_NAME not in existing:
            op.create_unique_constraint(
                _CONSTRAINT_NAME, "artisans", ["auth0_issuer", "auth0_sub"]
            )
    else:
        # SQLite ne supporte pas ADD CONSTRAINT : index unique équivalent.
        existing = {
            idx.get("name") for idx in _inspector(bind).get_indexes("artisans")
        }
        if _CONSTRAINT_NAME not in existing:
            op.create_index(
                _CONSTRAINT_NAME,
                "artisans",
                ["auth0_issuer", "auth0_sub"],
                unique=True,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = _inspector(bind)
    if "artisans" not in inspector.get_table_names():
        return

    if bind.dialect.name == "postgresql":
        existing = {
            uc.get("name")
            for uc in _inspector(bind).get_unique_constraints("artisans")
        }
        if _CONSTRAINT_NAME in existing:
            op.drop_constraint(_CONSTRAINT_NAME, "artisans", type_="unique")
    else:
        existing = {
            idx.get("name") for idx in _inspector(bind).get_indexes("artisans")
        }
        if _CONSTRAINT_NAME in existing:
            op.drop_index(_CONSTRAINT_NAME, table_name="artisans")

    columns = {column["name"] for column in _inspector(bind).get_columns("artisans")}
    if "auth0_sub" in columns:
        op.drop_column("artisans", "auth0_sub")
    if "auth0_issuer" in columns:
        op.drop_column("artisans", "auth0_issuer")
