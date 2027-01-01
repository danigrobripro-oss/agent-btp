"""Données BâtiSwift Pro distinctes des données commerciales marketplace."""

import json
from datetime import datetime, timezone

from database import db


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MarketplaceSearchPreference(db.Model):
    __tablename__ = "pro_marketplace_search_preferences"
    __table_args__ = (
        db.UniqueConstraint(
            "artisan_id",
            "name",
            name="uq_pro_search_preference_artisan_name",
        ),
        db.Index("idx_pro_search_preference_artisan", "artisan_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    name = db.Column(db.String(100), nullable=False)
    criteria_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def to_dict(self):
        import json

        return {
            "id": self.id,
            "name": self.name,
            "criteria": json.loads(self.criteria_json),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class ProConversation(db.Model):
    __tablename__ = "pro_agent_conversations"
    __table_args__ = (
        db.Index(
            "idx_pro_conversation_artisan_updated",
            "artisan_id",
            "updated_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = db.Column(db.String(100), nullable=False, default="Nouvelle conversation")
    messages_json = db.Column(db.Text, nullable=False, default="[]")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def messages(self):
        messages = json.loads(self.messages_json)
        if not isinstance(messages, list):
            raise ValueError("L'historique de conversation stocké est invalide.")
        return messages

    def to_dict(self, include_messages=False):
        result = {
            "id": self.id,
            "title": self.title,
            "message_count": len(self.messages()),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }
        if include_messages:
            result["messages"] = self.messages()
        return result


class ProAgentSettings(db.Model):
    __tablename__ = "pro_agent_settings"

    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        primary_key=True,
    )
    autonomy_level = db.Column(
        db.String(20),
        nullable=False,
        default="supervised",
    )
    sector = db.Column(
        db.String(30),
        nullable=False,
        default="btp",
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def to_dict(self):
        return {
            "autonomy_level": self.autonomy_level,
            "sector": self.sector or "btp",
            "human_confirmation_required": True,
            "autonomous_execution_enabled": False,
            "updated_at": self.updated_at.isoformat(),
        }


class ProAgentTask(db.Model):
    """Persistent multi-skill task plan and results for a Pro conversation."""

    __tablename__ = "pro_agent_tasks"
    __table_args__ = (
        db.Index(
            "idx_pro_agent_task_artisan_conversation",
            "artisan_id",
            "conversation_id",
            "created_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = db.Column(
        db.Integer,
        db.ForeignKey("pro_agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = db.Column(db.String(160), nullable=True)
    input_text = db.Column(db.Text, nullable=False)
    skills_json = db.Column(db.Text, nullable=False, default="[]")
    results_json = db.Column(db.Text, nullable=False, default="[]")
    status = db.Column(db.String(20), nullable=False, default="planned")
    priority = db.Column(db.String(20), nullable=False, default="normal")
    due_date = db.Column(db.String(10), nullable=True)
    history_json = db.Column(db.Text, nullable=False, default="[]")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def skills(self):
        skills = json.loads(self.skills_json)
        if not isinstance(skills, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("operation"), str)
            for item in skills
        ):
            raise ValueError("Le plan de compétences stocké est invalide.")
        return skills

    def results(self):
        results = json.loads(self.results_json)
        if not isinstance(results, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("skill_id"), str)
            or not isinstance(item.get("summary"), str)
            for item in results
        ):
            raise ValueError("Les résultats stockés sont invalides.")
        return results

    def history(self):
        try:
            items = json.loads(self.history_json or "[]")
        except (TypeError, ValueError):
            return []
        return items if isinstance(items, list) else []

    def to_dict(self):
        fallback_title = " ".join((self.input_text or "").split())[:90] or f"Tâche #{self.id}"
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "title": self.title or fallback_title,
            "input_text": self.input_text,
            "skills": self.skills(),
            "results": [
                {**item, "task_id": self.id}
                for item in self.results()
            ],
            "status": self.status,
            "priority": self.priority or "normal",
            "due_date": self.due_date,
            "history": self.history(),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class ProDocument(db.Model):
    __tablename__ = "pro_agent_documents"
    __table_args__ = (
        db.Index(
            "idx_pro_document_artisan_created",
            "artisan_id",
            "created_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = db.Column(db.Integer, nullable=True)
    task_id = db.Column(db.Integer, nullable=True)
    chantier_id = db.Column(db.Integer, nullable=True)
    title = db.Column(db.String(150), nullable=False)
    filename = db.Column(db.String(150), nullable=False)
    mime_type = db.Column(db.String(100), nullable=False)
    byte_size = db.Column(db.Integer, nullable=False)
    extraction_method = db.Column(db.String(20), nullable=False)
    extracted_text = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    def to_dict(self, include_text=False):
        result = {
            "id": self.id,
            "title": self.title,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "byte_size": self.byte_size,
            "extraction_method": self.extraction_method,
            "character_count": len(self.extracted_text),
            "conversation_id": self.conversation_id,
            "task_id": self.task_id,
            "chantier_id": self.chantier_id,
            "created_at": self.created_at.isoformat(),
        }
        if include_text:
            result["extracted_text"] = self.extracted_text
        return result


class ProSubscription(db.Model):
    """Abonnement du nouvel espace Pro, séparé du plan historique Artisan."""

    __tablename__ = "pro_agent_subscriptions"
    __table_args__ = (
        db.UniqueConstraint(
            "stripe_checkout_session_id",
            name="uq_pro_agent_checkout_session",
        ),
        db.UniqueConstraint(
            "stripe_subscription_id",
            name="uq_pro_agent_stripe_subscription",
        ),
        db.Index("idx_pro_agent_subscription_artisan_status", "artisan_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    stripe_checkout_session_id = db.Column(db.String(255), nullable=False)
    stripe_subscription_id = db.Column(db.String(255), nullable=True)
    stripe_customer_id = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="checkout_pending")
    # Offre du catalogue dont decoule cet abonnement (pro_independant/pro_equipe).
    plan_code = db.Column(db.String(50), nullable=True)
    checkout_expires_at = db.Column(db.DateTime, nullable=True)
    current_period_start = db.Column(db.DateTime, nullable=True)
    current_period_end = db.Column(db.DateTime, nullable=True)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )


class ProPendingAction(db.Model):
    """Action Laz en attente de confirmation utilisateur.

    Stocke le jeton délégué Laz (expire automatiquement) et les paramètres
    exacts de l'action. Une confirmation ne peut être utilisée qu'une seule fois.
    """

    __tablename__ = "pro_pending_actions"
    __table_args__ = (
        db.Index("idx_pro_pending_action_artisan_status", "artisan_id", "status"),
        db.Index("idx_pro_pending_action_expires", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    laz_company_id = db.Column(db.String(64), nullable=False)
    # Jeton délégué Laz (expire automatiquement). Stocké pour exécution différée.
    delegated_token = db.Column(db.Text, nullable=False)
    # Expiration RÉELLE du jeton délégué, telle que retournée par Laz à la
    # création (expires_in). Naive UTC comme expires_at. Permet à la route
    # confirm de refuser une action dont le jeton a expiré (410 reconnexion)
    # au lieu de fabrique une expiration now+1h.
    delegated_expires_at = db.Column(db.DateTime, nullable=True)
    delegated_scopes_json = db.Column(db.Text, nullable=False, default="[]")
    action_type = db.Column(db.String(50), nullable=False)  # create_task, create_quote, etc.
    params_json = db.Column(db.Text, nullable=False, default="{}")
    idempotency_key = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending")  # pending|confirmed|executed|cancelled|expired
    result_json = db.Column(db.Text, nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def params(self):
        try:
            return json.loads(self.params_json or "{}")
        except (TypeError, ValueError):
            return {}

    def scopes(self):
        try:
            items = json.loads(self.delegated_scopes_json or "[]")
            return items if isinstance(items, list) else []
        except (TypeError, ValueError):
            return []

    def is_expired(self):
        return datetime.now(timezone.utc).replace(tzinfo=None) >= self.expires_at

    def is_delegated_token_expired(self):
        """True si le jeton délégué Laz stocké a atteint sa vraie expiration."""
        if self.delegated_expires_at is None:
            # Actions créées avant l'ajout de la colonne : on ne peut pas
            # connaître l'expiration réelle, on laisse Laz répondre (401).
            return False
        return datetime.now(timezone.utc).replace(tzinfo=None) >= self.delegated_expires_at

    def to_dict(self, include_params=True):
        result = {
            "id": self.id,
            "action_type": self.action_type,
            "laz_company_id": self.laz_company_id,
            "status": self.status,
            "expires_at": self.expires_at.isoformat(),
            "is_expired": self.is_expired(),
            "delegated_expires_at": (
                self.delegated_expires_at.isoformat()
                if self.delegated_expires_at is not None
                else None
            ),
            "created_at": self.created_at.isoformat(),
        }
        if include_params:
            result["params"] = self.params()
            result["scopes"] = self.scopes()
        if self.result_json:
            try:
                result["result"] = json.loads(self.result_json)
            except (TypeError, ValueError):
                result["result"] = self.result_json
        if self.error_message:
            result["error"] = self.error_message
        return result


class ProMission(db.Model):
    """Mission Pro multi-étapes ordonnée, persistante et reprenable.

    Une mission orchestre un plan du chatbot Pro (compétences métier et/ou
    actions d'écriture Laz) sous forme d'étapes ordonnées avec dépendances.
    Chaque étape porte son propre statut. Les écritures/finances Laz exigent
    une confirmation humaine via ProPendingAction ; une étape terminée n'est
    jamais ré-exécutée (prévention des doubles exécutions).

    Schéma d'une étape (steps_json) :
    {
        "position": 1,                    # ordre strict dans la mission
        "kind": "skill" | "laz_action",
        "skill_id": "qualification",       # kind=skill
        "operation": "analyze_quote",
        "action_type": "create_task",      # kind=laz_action
        "params": {...},
        "depends_on": [1],                 # positions prérequises
        "requires_confirmation": True,     # écritures/finances Laz
        "status": "pending",               # voir STATUTS_ETAPE ci-dessous
        "pending_action_id": None,         # ProPendingAction liée (laz_action)
        "result": None,
        "error": None,
    }
    """

    __tablename__ = "pro_missions"
    __table_args__ = (
        db.UniqueConstraint(
            "artisan_id",
            "idempotency_key",
            name="uq_pro_mission_artisan_idempotency",
        ),
        db.Index("idx_pro_mission_artisan_status", "artisan_id", "status"),
        db.Index(
            "idx_pro_mission_artisan_conversation",
            "artisan_id",
            "conversation_id",
        ),
    )

    # Statuts de mission :
    # draft | ready | in_progress | waiting_confirmation | partial_error |
    # failed | completed | canceled
    # Statuts d'étape :
    # pending | ready | in_progress | pending_confirmation | completed |
    # failed | skipped | blocked

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Références logiquement liées, SANS clé étrangère : la mission survit
    # à la suppression de la conversation ou de la tâche d'origine
    # (même pattern que ProDocument).
    conversation_id = db.Column(db.Integer, nullable=True)
    task_id = db.Column(db.Integer, nullable=True)
    title = db.Column(db.String(160), nullable=False)
    input_text = db.Column(db.Text, nullable=False)
    steps_json = db.Column(db.Text, nullable=False, default="[]")
    status = db.Column(db.String(20), nullable=False, default="draft")
    # Clé d'idempotence unique par artisan : rejouer la même création
    # retourne la mission existante au lieu d'en dupliquer une.
    idempotency_key = db.Column(db.String(255), nullable=False)
    history_json = db.Column(db.Text, nullable=False, default="[]")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def steps(self):
        steps = json.loads(self.steps_json or "[]")
        if not isinstance(steps, list):
            raise ValueError("Les étapes de la mission stockées sont invalides.")
        positions = set()
        for step in steps:
            if not isinstance(step, dict):
                raise ValueError("Étape de mission invalide.")
            position = step.get("position")
            if (
                not isinstance(position, int)
                or isinstance(position, bool)
                or position < 1
                or position in positions
            ):
                raise ValueError("Position d'étape de mission invalide.")
            if step.get("kind") not in {"skill", "laz_action"}:
                raise ValueError("Type d'étape de mission invalide.")
            depends_on = step.get("depends_on", [])
            if not isinstance(depends_on, list) or any(
                not isinstance(dep, int) or isinstance(dep, bool)
                for dep in depends_on
            ):
                raise ValueError("Dépendances d'étape invalides.")
            positions.add(position)
        for step in steps:
            if any(dep not in positions for dep in step.get("depends_on", [])):
                raise ValueError("Dépendance vers une étape inexistante.")
        return steps

    def history(self):
        try:
            items = json.loads(self.history_json or "[]")
        except (TypeError, ValueError):
            return []
        return items if isinstance(items, list) else []

    def to_dict(self):
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "task_id": self.task_id,
            "title": self.title,
            "input_text": self.input_text,
            "steps": self.steps(),
            "status": self.status,
            "history": self.history(),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class LazConnection(db.Model):
    """Connexion Laz persistante pour la synchro Marketplace→Laz (lot E).

    Stocke le jeton délégué Laz CHIFFRÉ (Fernet, clé PRO_TOKEN_ENC_KEY) pour
    permettre la synchro automatique des leads achetés sans resaisir le code
    d'autorisation à chaque message. La connexion est utilisable SANS
    abonnement Pro (routes /api/artisan/laz-sync/* avec require_artisan seul).
    """

    __tablename__ = "pro_laz_connections"
    __table_args__ = (
        db.UniqueConstraint(
            "artisan_id",
            "laz_company_id",
            name="uq_laz_connection_artisan_company",
        ),
        db.Index("idx_laz_connection_artisan", "artisan_id"),
        db.Index("idx_laz_connection_sync_enabled", "sync_enabled"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    laz_company_id = db.Column(db.String(64), nullable=False)
    # Jeton délégué Laz CHIFFRÉ (Fernet). Jamais de clair en base.
    delegated_token = db.Column(db.Text, nullable=False)
    delegated_scopes_json = db.Column(db.Text, nullable=False, default="[]")
    # Expiration RÉELLE du jeton Laz (1h typiquement), naive UTC.
    expires_at = db.Column(db.DateTime, nullable=False)
    # Refresh token Laz rotatif CHIFFRÉ (Fernet) et sa date d'expiration naive UTC.
    refresh_token = db.Column(db.Text, nullable=True)
    refresh_expires_at = db.Column(db.DateTime, nullable=True)
    # Autorisation explicite de l'artisan pour la synchro auto Marketplace→Laz.
    sync_enabled = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def scopes(self):
        try:
            items = json.loads(self.delegated_scopes_json or "[]")
            return items if isinstance(items, list) else []
        except (TypeError, ValueError):
            return []

    def is_token_expired(self):
        """True si le jeton délégué Laz a atteint sa vraie expiration."""
        return datetime.now(timezone.utc).replace(tzinfo=None) >= self.expires_at

    def has_valid_refresh_token(self):
        """True si un refresh token chiffré est présent et non expiré."""
        if not self.refresh_token or self.refresh_expires_at is None:
            return False
        return datetime.now(timezone.utc).replace(tzinfo=None) < self.refresh_expires_at

    def to_dict(self):
        """Statut public : NE JAMAIS retourner le jeton (chiffré ou non)."""
        return {
            "connected": True,
            "company_id": self.laz_company_id,
            "scopes": self.scopes(),
            "expires_at": self.expires_at.isoformat(),
            "sync_enabled": self.sync_enabled,
            "token_expired": self.is_token_expired(),
            "can_refresh": self.has_valid_refresh_token(),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class MarketplaceSyncJob(db.Model):
    """File persistante de synchronisation Marketplace → Laz."""

    __tablename__ = "pro_marketplace_sync_jobs"
    __table_args__ = (
        db.UniqueConstraint(
            "lead_id",
            "laz_company_id",
            name="uq_marketplace_sync_lead_company",
        ),
        db.Index("idx_marketplace_sync_status_next", "status", "next_attempt_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    lead_id = db.Column(
        db.Integer,
        db.ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
    )
    laz_company_id = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    attempts = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.Text, nullable=True)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    def to_dict(self):
        return {
            "id": self.id,
            "lead_id": self.lead_id,
            "company_id": self.laz_company_id,
            "status": self.status,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "next_attempt_at": self.next_attempt_at.isoformat() if self.next_attempt_at else None,
            "updated_at": self.updated_at.isoformat(),
        }
