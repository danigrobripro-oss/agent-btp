"""Modeles SQLAlchemy additifs pour l'ecosysteme international BatiSwift.

Ajoute sans modifier ni supprimer aucune table existante :
- Entreprises normalisees, identifiants, provenance/fraicheur, audits de fusion
- Espaces de travail personnels ou lies a une entreprise (aucune entreprise requise)
- Appartenances et verification d'autorite (distincte de l'existence juridique)
- Equipes d'abonnement, membres et invitations avec controle de sieges
- Journal d'audit minimaliste conforme RGPD (aucun secret ni token stocke)
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime

from database import db


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def hash_invitation_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def generate_invitation_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_invitation_token(raw)


class CompanyEntity(db.Model):
    __tablename__ = "company_entities"
    __table_args__ = (
        db.Index("idx_company_entities_country_name", "country_code", "normalized_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    legal_name = db.Column(db.String(255), nullable=False)
    normalized_name = db.Column(db.String(255), nullable=False, index=True)
    trade_name = db.Column(db.String(255), nullable=True)
    former_names_json = db.Column(db.Text, nullable=False, default="[]")
    country_code = db.Column(db.String(2), nullable=True, index=True)
    jurisdiction = db.Column(db.String(32), nullable=True)
    legal_form = db.Column(db.String(120), nullable=True)
    activity_status = db.Column(db.String(32), nullable=False, default="unknown")
    creation_date = db.Column(db.String(32), nullable=True)
    closure_date = db.Column(db.String(32), nullable=True)
    address_street = db.Column(db.String(255), nullable=True)
    address_postal_code = db.Column(db.String(32), nullable=True)
    address_city = db.Column(db.String(120), nullable=True)
    address_formatted = db.Column(db.String(500), nullable=True)
    verification_status = db.Column(db.String(32), nullable=False, default="unverified")
    # unverified | official_confirmed | official_with_conflicts | manual_review_required | merged
    merged_into_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class CompanyIdentifier(db.Model):
    __tablename__ = "company_identifiers"
    __table_args__ = (
        db.UniqueConstraint("country_code", "id_type", "normalized_value", name="uq_company_identifier_norm"),
        db.Index("idx_company_identifier_company", "company_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False)
    country_code = db.Column(db.String(2), nullable=False, default="")
    jurisdiction = db.Column(db.String(32), nullable=True)
    id_type = db.Column(db.String(32), nullable=False)
    raw_value = db.Column(db.String(120), nullable=False)
    normalized_value = db.Column(db.String(120), nullable=False)
    authority_id = db.Column(db.String(80), nullable=True)
    source_provider = db.Column(db.String(64), nullable=True)
    verified_official = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class CompanySourceRecord(db.Model):
    __tablename__ = "company_source_records"
    __table_args__ = (
        db.Index("idx_company_source_company_provider", "company_id", "provider_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False)
    provider_id = db.Column(db.String(64), nullable=False)
    source_tier = db.Column(db.String(40), nullable=False)
    official_confirmation = db.Column(db.Boolean, nullable=False, default=False)
    source_url = db.Column(db.String(500), nullable=True)
    source_updated_at = db.Column(db.String(64), nullable=True)
    fetched_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    freshness_status = db.Column(db.String(20), nullable=False, default="fresh")
    conflicts_json = db.Column(db.Text, nullable=False, default="[]")
    # Uniquement rempli lorsque la licence du fournisseur autorise la conservation brute.
    raw_payload_json = db.Column(db.Text, nullable=True)


class CompanyMergeAudit(db.Model):
    __tablename__ = "company_merge_audits"

    id = db.Column(db.Integer, primary_key=True)
    source_company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True)
    target_company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True)
    actor_type = db.Column(db.String(32), nullable=False, default="admin")
    actor_id = db.Column(db.String(120), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class Workspace(db.Model):
    __tablename__ = "workspaces"
    __table_args__ = (
        db.Index("idx_workspaces_owner", "owner_artisan_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    workspace_type = db.Column(db.String(32), nullable=False, default="personal")  # personal | company
    owner_artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class CompanyMembership(db.Model):
    __tablename__ = "company_memberships"
    __table_args__ = (
        db.UniqueConstraint("company_id", "artisan_id", name="uq_company_membership_artisan"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False)
    authority_role = db.Column(db.String(40), nullable=False, default="applicant")
    # historical_founder | current_director | current_legal_representative | applicant | workspace_admin | company_member
    verification_status = db.Column(db.String(32), nullable=False, default="pending_review")
    # pending_review | pending_documentary_proof | verified | rejected | revoked
    verification_notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class SubscriptionTeam(db.Model):
    __tablename__ = "subscription_teams"
    __table_args__ = (
        db.UniqueConstraint(
            "stripe_subscription_id",
            name="uq_subscription_teams_stripe_subscription",
        ),
        db.Index("idx_subscription_teams_owner", "owner_artisan_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    owner_artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False)
    # Optionnel : aucune obligation de posseder ou representer une entreprise.
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True)
    plan_code = db.Column(db.String(50), nullable=False)  # laz_equipe | pro_equipe
    status = db.Column(db.String(30), nullable=False, default="inactive")
    seat_limit = db.Column(db.Integer, nullable=False, default=0)
    stripe_subscription_id = db.Column(db.String(255), nullable=True)
    current_period_end = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class TeamMembership(db.Model):
    __tablename__ = "team_memberships"
    __table_args__ = (
        db.UniqueConstraint("team_id", "artisan_id", name="uq_team_membership_artisan"),
        db.Index("idx_team_memberships_artisan", "artisan_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False)
    role = db.Column(db.String(32), nullable=False, default="member")  # owner | billing_admin | member
    status = db.Column(db.String(32), nullable=False, default="active")  # active | left | removed
    joined_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)


class TeamInvitation(db.Model):
    __tablename__ = "team_invitations"
    __table_args__ = (
        db.Index("idx_team_invitations_team_status", "team_id", "status"),
        db.Index("idx_team_invitations_email", "email"),
    )

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False)
    email = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(32), nullable=False, default="member")
    token_hash = db.Column(db.String(128), unique=True, nullable=False)
    status = db.Column(db.String(24), nullable=False, default="pending")  # pending | accepted | revoked | expired | declined
    invited_by_artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True)
    accepted_by_artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class EcosystemAuditEvent(db.Model):
    __tablename__ = "ecosystem_audit_events"
    __table_args__ = (
        db.Index("idx_eco_audit_action_created", "action", "created_at"),
        db.Index("idx_eco_audit_actor", "actor_artisan_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    actor_artisan_id = db.Column(db.Integer, nullable=True)
    actor_type = db.Column(db.String(32), nullable=False, default="user")  # user | admin | system
    action = db.Column(db.String(80), nullable=False)
    target_type = db.Column(db.String(64), nullable=True)
    target_id = db.Column(db.String(120), nullable=True)
    context_workspace_id = db.Column(db.Integer, nullable=True)
    details_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
