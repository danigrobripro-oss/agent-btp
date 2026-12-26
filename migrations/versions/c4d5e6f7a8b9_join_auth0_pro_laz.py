"""Jonction Alembic entre Auth0 main et la chaine Pro-Laz.

La revision ``8f3a2b1c9d04`` existe sur les deux historiques avec le meme
contenu SQL mais des ancestors differents. Cette revision ne modifie aucune
table : elle relie la chaine Pro-Laz a la migration Auth0 canonique de main.
La revision ``b7e4a1c2d903`` declare cette jonction comme second parent
afin que les bases main recoivent les migrations Pro-Laz manquantes sans les
rejouer sur une base deja a sa tete ``b7e4a1c2d903``.

Revision ID: c4d5e6f7a8b9
Revises: 6d8e3f2a1b05
"""

revision = "c4d5e6f7a8b9"
down_revision = "6d8e3f2a1b05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
