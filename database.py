"""
BâtiSwift — Modèles de base de données
Auto-initialisation au premier lancement.
"""
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
import json
import hashlib

db = SQLAlchemy()


class Artisan(db.Model):
    __tablename__ = 'artisans'

    # ─── INDEX ──────────────────────────────────────────────────
    __table_args__ = (
        db.Index('idx_artisan_email', 'email'),
        db.Index('idx_artisan_ville', 'ville'),
        db.Index('idx_artisan_plan', 'plan'),
        db.Index('idx_artisan_date', 'date_inscription'),
        db.Index('idx_artisan_role', 'role'),
        db.UniqueConstraint(
            'auth0_issuer', 'auth0_sub', name='uq_artisan_auth0_identity'
        ),
    )

    id               = db.Column(db.Integer, primary_key=True)
    nom              = db.Column(db.String(100), nullable=False)
    email            = db.Column(db.String(150), unique=True, nullable=False)
    password_hash    = db.Column(db.String(256), nullable=False)
    telephone        = db.Column(db.String(20), nullable=False)
    ville            = db.Column(db.String(100), nullable=False)
    latitude         = db.Column(db.Float, nullable=True)
    longitude        = db.Column(db.Float, nullable=True)
    rayon            = db.Column(db.Integer, default=30)
    specialite       = db.Column(db.String(100), default='')

    # ─── NOUVEAU : RÔLE DE L'UTILISATEUR ─────────────────────
    # 'client' ou 'artisan' ou 'mixte'
    role = db.Column(db.String(20), default='artisan')

    # ─── NOUVEAU : IMMATRICULATION INTERNATIONALE ────────────
    country = db.Column(db.String(2), nullable=True)          # code ISO (ex: FR)
    registration_type = db.Column(db.String(50), nullable=True)  # ex: SIRET, TVA, FISCAL, AUTRE
    registration_number = db.Column(db.String(100), nullable=True)

    # ─── CONFIRMATION EMAIL ──────────────────────────────────
    confirmed         = db.Column(db.Boolean, default=False)
    confirmation_token = db.Column(db.String(100), unique=True, nullable=True)

    # ─── RÉINITIALISATION MOT DE PASSE ──────────────────────
    reset_token       = db.Column(db.String(100), unique=True, nullable=True)
    reset_token_expiry = db.Column(db.DateTime, nullable=True)

    # ─── IDENTITÉ AUTH0 (association explicite uniquement) ───
    # Couple (issuer, sub) de l'Access Token Auth0 validé. NULL tant que le
    # compte n'a pas été lié via /api/auth/link avec preuve de propriété.
    # Artisan.id reste l'identifiant métier interne, inchangé.
    auth0_issuer      = db.Column(db.String(255), nullable=True)
    auth0_sub         = db.Column(db.String(255), nullable=True)

    # ─── ABONNEMENT ──────────────────────────────────────────
    plan                    = db.Column(db.String(20), default='standard')
    stripe_subscription_id  = db.Column(db.String(200), nullable=True)
    subscription_active     = db.Column(db.Boolean, default=False)
    stripe_customer_id      = db.Column(db.String(200), nullable=True)

    # ─── STRIPE CONNECT (paiements des prestations) ──────────
    stripe_account_id       = db.Column(db.String(200), nullable=True)
    stripe_account_status   = db.Column(db.String(30), default='not_created')
    # Statuts possibles : not_created | pending | verified | restricted
    credit_cents            = db.Column(db.Integer, default=0)  # crédit pour remboursement lead

    # ─── CHAMPS POUR LES PARAMÈTRES ──────────────────────────
    nom_entreprise   = db.Column(db.String(100), nullable=True)
    profil_public    = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    adresse          = db.Column(db.String(200), nullable=True)
    siret            = db.Column(db.String(20), nullable=True)
    tva_number       = db.Column(db.String(20), nullable=True)
    budget_minimum   = db.Column(db.Integer, nullable=True)
    departements     = db.Column(db.Text, default='[]')  # JSON array
    agent_tone       = db.Column(db.String(20), default='chaleureux')
    deepl_enabled    = db.Column(db.Boolean, default=False)
    langues          = db.Column(db.Text, default='["fr"]')  # JSON array
    notif_sms        = db.Column(db.Boolean, default=True)
    notif_whatsapp   = db.Column(db.Boolean, default=True)
    notif_email      = db.Column(db.Boolean, default=False)
    horaires_debut   = db.Column(db.String(5), default='08:00')
    horaires_fin     = db.Column(db.String(5), default='19:00')

    date_inscription = db.Column(db.DateTime, default=datetime.utcnow)
    leads_achetes    = db.relationship('Lead', backref='artisan', lazy=True,
                                       foreign_keys='Lead.artisan_id')

    # ─── RELATION AVIS ──────────────────────────────────────
    avis = db.relationship('Avis', backref='artisan', lazy=True, cascade='all, delete-orphan')

    # ─── SOUSCRIPTIONS AUX MODULES IA (BâtiSwift AI) ─────────
    ai_subscriptions = db.relationship('ArtisanAISubscription', backref='artisan', lazy=True, cascade='all, delete-orphan')

    def has_ai_module(self, module_id: str) -> bool:
        """Vérifie si l'artisan dispose d'un accès actif au module IA spécifié."""
        for sub in getattr(self, 'ai_subscriptions', []):
            if sub.module_id == module_id and sub.is_active():
                return True
        return False

    def set_password(self, password: str):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    def to_dict(self, private=False) -> dict:
        data = {
            'id':               self.id,
            'nom':              self.nom,
            'telephone':        self.telephone if private else self.telephone[:4] + '****',
            'ville':            self.ville,
            'rayon':            self.rayon,
            'specialite':       self.specialite,
            'plan':             self.plan,
            'subscription_active': self.subscription_active,
            'date_inscription': self.date_inscription.isoformat(),
            'confirmed':        self.confirmed,
            'nom_entreprise':   self.nom_entreprise,
            'profil_public':    bool(self.profil_public),
            'adresse':          self.adresse,
            'siret':            self.siret,
            'tva_number':       self.tva_number,
            'budget_minimum':   self.budget_minimum,
            'agent_tone':       self.agent_tone,
            'deepl_enabled':    self.deepl_enabled,
            'notif_sms':        self.notif_sms,
            'notif_whatsapp':   self.notif_whatsapp,
            'notif_email':      self.notif_email,
            'horaires_debut':   self.horaires_debut,
            'horaires_fin':     self.horaires_fin,
            'is_pro':           self.plan == 'pro' and self.subscription_active,
            'role':             self.role or 'artisan',
            'country':          self.country,
            'registration_type': self.registration_type,
            'registration_number': self.registration_number,
        }
        # Champs JSON
        try:
            data['departements'] = json.loads(self.departements) if self.departements else []
        except:
            data['departements'] = []
        try:
            data['langues'] = json.loads(self.langues) if self.langues else ['fr']
        except:
            data['langues'] = ['fr']

        if private:
            data['email'] = self.email
            data['stripe_subscription_id'] = self.stripe_subscription_id
            data['stripe_customer_id'] = self.stripe_customer_id
            data['stripe_account_id'] = self.stripe_account_id
            data['stripe_account_status'] = self.stripe_account_status
            data['credit_cents'] = self.credit_cents or 0
            # reset_token / reset_token_expiry volontairement NON exposés :
            # le jeton de réinitialisation ne doit voyager que par e-mail.

        return data


class Lead(db.Model):
    __tablename__ = 'leads'

    # ─── INDEX ──────────────────────────────────────────────────
    __table_args__ = (
        db.Index('idx_lead_statut', 'statut'),
        db.Index('idx_lead_ville', 'client_ville'),
        db.Index('idx_lead_date', 'date_creation'),
        db.Index('idx_lead_artisan', 'artisan_id'),
        db.Index('idx_lead_direct_artisan', 'direct_artisan_id'),
        db.Index('idx_lead_purchase_pending', 'purchase_pending_artisan_id'),
        db.Index('uq_lead_submission_key', 'submission_key', unique=True),
        db.Index('idx_lead_type', 'type_travaux'),
    )

    id                = db.Column(db.Integer, primary_key=True)
    client_id         = db.Column(db.Integer, nullable=True, index=True)  # compte client ayant créé la demande
    client_nom        = db.Column(db.String(100), default='Anonyme')
    client_telephone  = db.Column(db.String(20), default='')
    client_ville      = db.Column(db.String(100), default='')
    latitude          = db.Column(db.Float, nullable=True)
    longitude         = db.Column(db.Float, nullable=True)
    description       = db.Column(db.Text, default='')
    type_travaux      = db.Column(db.String(50), default='autre')
    urgence           = db.Column(db.String(20), default='normale')
    statut            = db.Column(db.String(20), default='disponible')
    artisan_id        = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=True)
    direct_artisan_id = db.Column(
        db.Integer,
        db.ForeignKey('artisans.id', ondelete='SET NULL'),
        nullable=True,
    )
    demande_type      = db.Column(
        db.String(20),
        nullable=False,
        default='generale',
        server_default='generale',
    )
    consentement_coordonnees = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
        server_default=db.false(),
    )
    consentement_at   = db.Column(db.DateTime, nullable=True)
    consentement_version = db.Column(db.String(40), nullable=True)
    submission_key    = db.Column(db.String(36), nullable=True)
    purchase_pending_artisan_id = db.Column(
        db.Integer,
        db.ForeignKey('artisans.id', ondelete='SET NULL'),
        nullable=True,
    )
    purchase_pending_request_key = db.Column(db.String(36), nullable=True)
    purchase_pending_expires_at = db.Column(db.DateTime, nullable=True)
    purchased_at = db.Column(db.DateTime, nullable=True)
    date_creation     = db.Column(db.DateTime, default=datetime.utcnow)
    photos            = db.Column(db.Text, default='[]')
    tags              = db.Column(db.Text, default='[]')
    historique        = db.Column(db.Text, default='[]')
    stripe_payment_id = db.Column(db.String(200), nullable=True)

    # ─── CLASSIFICATION & TARIFICATION DYNAMIQUE (4 NIVEAUX : 5/10/30/50 €) ───
    # Prix déterministe calculé côté serveur (lead_pricing.py) ; jamais fourni
    # par le client ni par l'IA. Valeurs par défaut = niveau intermédiaire.
    sector                 = db.Column(db.String(30), default='btp')
    project_category       = db.Column(db.String(40), default='intermediaire')
    price_cents            = db.Column(db.Integer, default=1000)
    quality_score          = db.Column(db.Integer, default=50)
    quality_level          = db.Column(db.String(20), default='moyenne')
    project_details_json   = db.Column(db.Text, default='{}')
    needs_human_review     = db.Column(db.Boolean, default=False)

    # Champs BTP supplémentaires
    surface_estimee   = db.Column(db.String(50), nullable=True)
    materiau_checklist = db.Column(db.Text, nullable=True)
    temps_estime      = db.Column(db.Integer, nullable=True)
    temps_reel        = db.Column(db.Integer, nullable=True)
    budget_estime     = db.Column(db.Integer, nullable=True)
    statut_lead       = db.Column(db.String(50), default='nouveau')

    # ─── SUIVI DEVIS IA (module Pro) ──────────────────────────
    devis_envoye_at         = db.Column(db.DateTime, nullable=True)
    relance_client_envoyee  = db.Column(db.Boolean, default=False)

    # --- Helpers ---
    def get_project_details(self) -> dict:
        try:
            data = json.loads(self.project_details_json or '{}')
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def set_project_details(self, data: dict):
        self.project_details_json = json.dumps(data or {}, ensure_ascii=False)

    @property
    def effective_price_cents(self) -> int:
        """Prix réellement appliqué au paiement (fallback : niveau intermédiaire)."""
        return self.price_cents if self.price_cents else 1000

    def get_photos(self)     -> list: return self._parse(self.photos)
    def get_tags(self)       -> list: return self._parse(self.tags)
    def get_historique(self) -> list: return self._parse(self.historique)

    def set_historique(self, data: list): self.historique = json.dumps(data, ensure_ascii=False)
    def set_tags(self, data: list):       self.tags       = json.dumps(data, ensure_ascii=False)

    @staticmethod
    def _parse(value) -> list:
        try:
            result = json.loads(value or '[]')
            return result if isinstance(result, list) else []
        except Exception:
            return []

    def to_public_preview(self) -> dict:
        """Minimal marketplace fields safe to return before purchase.

        Le prix public est le prix serveur du lead : aucune donnée
        personnelle (nom, téléphone, adresse) n'est exposée ici.
        """
        return {
            'id': self.id,
            'type_travaux': self.type_travaux,
            'demande_type': self.demande_type or 'generale',
            'urgence': self.urgence,
            'statut': self.statut,
            'date_creation': self.date_creation.isoformat() if self.date_creation else None,
            'sector': self.sector or 'btp',
            'project_category': self.project_category or 'intermediaire',
            'price_cents': self.effective_price_cents,
            'price_eur': self.effective_price_cents // 100,
            'quality_score': self.quality_score if self.quality_score is not None else 50,
            'quality_level': self.quality_level or 'moyenne',
            'needs_human_review': bool(self.needs_human_review),
        }

    def _detail_dict(self) -> dict:
        return {
            'id': self.id,
            'client_ville': self.client_ville,
            'description': self.description,
            'type_travaux': self.type_travaux,
            'demande_type': self.demande_type or 'generale',
            'urgence': self.urgence,
            'statut': self.statut,
            'date_creation': self.date_creation.isoformat() if self.date_creation else None,
            'photos': self.get_photos(),
            'tags': self.get_tags(),
            'surface_estimee': self.surface_estimee,
            'budget_estime': self.budget_estime,
        }

    def to_client_dict(self) -> dict:
        """Details for the authenticated client who owns this lead."""
        return self._detail_dict()

    def to_dict(self, include_contact=False) -> dict:
        """Return a safe preview by default; full details require an explicit access check."""
        if not include_contact:
            return self.to_public_preview()

        base = self._detail_dict()
        base['client_nom'] = self.client_nom
        base['client_telephone'] = self.client_telephone
        return base


class LeadPaymentAttempt(db.Model):
    """Audit and idempotency record for the existing Stripe lead-purchase flow."""

    __tablename__ = 'lead_payment_attempts'

    __table_args__ = (
        db.UniqueConstraint('request_key', name='uq_lead_payment_request_key'),
        db.UniqueConstraint(
            'stripe_payment_intent_id',
            name='uq_lead_payment_intent_id',
        ),
        db.UniqueConstraint(
            'stripe_idempotency_key',
            name='uq_lead_payment_idempotency_key',
        ),
        db.Index('idx_lead_payment_attempt_lead', 'lead_id'),
        db.Index('idx_lead_payment_attempt_artisan', 'artisan_id'),
        db.Index('idx_lead_payment_attempt_status', 'status'),
    )

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(
        db.Integer,
        db.ForeignKey('leads.id', ondelete='RESTRICT'),
        nullable=False,
    )
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey('artisans.id', ondelete='RESTRICT'),
        nullable=False,
    )
    request_key = db.Column(db.String(36), nullable=False)
    stripe_idempotency_key = db.Column(db.String(200), nullable=False)
    stripe_payment_intent_id = db.Column(db.String(200), nullable=True)
    amount_cents = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default='eur')
    status = db.Column(db.String(32), nullable=False, default='creating')
    failure_code = db.Column(db.String(100), nullable=True)
    refund_id = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


# ─── TABLE AVIS (NOUVEAU) ─────────────────────────────────────
class Avis(db.Model):
    __tablename__ = 'avis'

    __table_args__ = (
        db.Index('idx_avis_artisan', 'artisan_id'),
        db.Index('idx_avis_date', 'date_creation'),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=False)
    lead_id = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=True)
    client_nom = db.Column(db.String(100), nullable=True)
    note = db.Column(db.Integer, nullable=False)  # 1 à 5
    commentaire = db.Column(db.Text, nullable=True)
    date_creation = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'artisan_id': self.artisan_id,
            'lead_id': self.lead_id,
            'client_nom': self.client_nom,
            'note': self.note,
            'commentaire': self.commentaire,
            'date': self.date_creation.isoformat(),
        }

# ─── TABLE LEAD ACCESS LOG (traçabilité) ──────────────────────
class LeadAccessLog(db.Model):
    """Journal d'accès aux coordonnées d'un lead.

    Une ligne = un accès. On y trace :
      - l'artisan qui a consulté ou acheté ;
      - le lead concerné ;
      - la date de l'évènement.

    Objectif : pouvoir répondre à toute question du type
    « le 12 mars à 14h32, quel artisan a consulté le lead #1287 ? »
    en cas de litige ou de suspicion de fuite.
    """
    __tablename__ = 'lead_access_logs'

    __table_args__ = (
        db.Index('idx_lead_access_artisan', 'artisan_id'),
        db.Index('idx_lead_access_lead', 'lead_id'),
        db.Index('idx_lead_access_date', 'accessed_at'),
    )

    id          = db.Column(db.Integer, primary_key=True)
    artisan_id  = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=False)
    lead_id     = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=False)
    accessed_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    # Traçabilité des REFUS d'accès aux coordonnées (RGPD) :
    # refuse=True quand l'artisan a tenté d'accéder à des coordonnées dont
    # l'autorisation de transmission est absente ou invalide.
    refuse      = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
        server_default=db.false(),
    )
    motif       = db.Column(db.String(120), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'artisan_id': self.artisan_id,
            'lead_id': self.lead_id,
            'accessed_at': self.accessed_at.isoformat() if self.accessed_at else None,
            'refuse': bool(self.refuse),
            'motif': self.motif,
        }


class StripeProcessedEvent(db.Model):
    """Idempotence des webhooks Stripe.

    Chaque événement Stripe reçu avec signature valide est enregistré ici
    après traitement réussi. Un événement rejoué (même event id) est refusé
    sans re-treatment, ce qui évite les doubles activations / notifications.
    Les événements sans traitement réussi (erreur 500) ne sont PAS
    enregistrés : Stripe peut ainsi les renvoyer.
    """

    __tablename__ = 'stripe_processed_events'

    event_id     = db.Column(db.String(255), primary_key=True)
    event_type   = db.Column(db.String(100), nullable=True)
    processed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'event_id': self.event_id,
            'event_type': self.event_type,
            'processed_at': self.processed_at.isoformat() if self.processed_at else None,
        }


# ─── TABLE NOTIFICATIONS (LOT 5) ────────────────────────
class Notification(db.Model):
    """Table de suivi des notifications envoyées.
    
    Permet de :
    - Éviter les doublons (même événement + même destinataire)
    - Assurer la traçabilité (qui a reçu quoi, quand, par quel canal)
    - Gérer les relances (ne pas relancer si notification récente existe)
    - Diagnostiquer les problèmes (statut d'envoi, erreurs)
    
    Types de notifications :
    - new_lead : Nouveau lead disponible (demande générale)
    - direct_request : Nouvelle demande directe
    - lead_purchased : Lead acheté
    - status_change : Changement de statut d'un lead
    - relance_artisan : Relance à l'artisan (J+4, J+7)
    - relance_client : Relance au client (48h après devis)
    - avis_request : Demande d'avis
    - payment_pending : Paiement en attente
    - payment_failed : Échec de paiement
    """
    __tablename__ = 'notifications'

    __table_args__ = (
        db.Index('idx_notification_destinataire', 'destinataire_type', 'destinataire_id'),
        db.Index('idx_notification_lead', 'lead_id'),
        db.Index('idx_notification_type', 'type'),
        db.Index('idx_notification_canal', 'canal'),
        db.Index('idx_notification_statut', 'statut'),
        db.Index('idx_notification_created', 'created_at'),
        db.Index(
            'uq_notification_idempotency_key',
            'idempotency_key',
            unique=True,
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    
    # Qui reçoit la notification
    destinataire_type = db.Column(db.String(20), nullable=False)  # 'artisan' ou 'client'
    destinataire_id = db.Column(db.Integer, nullable=False)  # ID de l'artisan ou client
    
    # Quelle est la notification
    type = db.Column(db.String(50), nullable=False)  # Voir la docstring ci-dessus
    titre = db.Column(db.String(200), nullable=True)
    message = db.Column(db.Text, nullable=True)
    
    # Contexte
    lead_id = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=True)
    
    # Canal d'envoi
    canal = db.Column(db.String(20), nullable=True)  # 'email', 'whatsapp', 'sms'
    
    # Statut d'envoi
    statut = db.Column(db.String(20), nullable=False, default='pending')  # 'pending', 'sent', 'failed', 'skipped'
    error_message = db.Column(db.Text, nullable=True)
    
    # Métadonnées pour éviter les doublons
    event_id = db.Column(db.String(100), nullable=True)  # ID de l'événement source (ex: PaymentIntent ID)
    idempotency_key = db.Column(db.String(64), nullable=True)
    attempt_count = db.Column(db.Integer, default=0)  # Nombre de tentatives
    
    # Timestamps
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'destinataire_type': self.destinataire_type,
            'destinataire_id': self.destinataire_id,
            'type': self.type,
            'titre': self.titre,
            'message': self.message,
            'lead_id': self.lead_id,
            'artisan_id': self.artisan_id,
            'canal': self.canal,
            'statut': self.statut,
            'error_message': self.error_message,
            'event_id': self.event_id,
            'attempt_count': self.attempt_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'sent_at': self.sent_at.isoformat() if self.sent_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }

    @classmethod
    def create_unique_key(
        cls,
        destinataire_type,
        destinataire_id,
        notification_type,
        lead_id=None,
        event_id=None,
        canal=None,
    ):
        """Génère une clé unique pour identifier une notification et éviter les doublons."""
        parts = [
            str(destinataire_type),
            str(destinataire_id),
            str(notification_type),
            str(lead_id) if lead_id is not None else '',
            str(event_id or ''),
            str(canal or ''),
        ]
        return hashlib.sha256('|'.join(parts).encode()).hexdigest()


# ─── TABLE SOUSCRIPTIONS MODULES IA (BÂTISWIFT AI) ───────────
class ArtisanAISubscription(db.Model):
    """Abonnement individuel d'un artisan à un module BâtiSwift AI.
    Permet la vente granulaire à la carte des 5 modules sans forcer
    un abonnement global et sans interférer avec les achats de leads.
    """
    __tablename__ = 'artisan_ai_subscriptions'

    __table_args__ = (
        db.Index('idx_ai_sub_artisan_module', 'artisan_id', 'module_id'),
        db.Index('idx_ai_sub_stripe', 'stripe_subscription_id'),
        db.Index('idx_ai_sub_status', 'status'),
    )

    id                     = db.Column(db.Integer, primary_key=True)
    artisan_id             = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=False, index=True)
    module_id              = db.Column(db.String(50), nullable=False)  # 'qualification', 'chantier', 'achats', 'travaux_sup', 'coordination'
    status                 = db.Column(db.String(30), default='active', nullable=False)  # 'active', 'past_due', 'canceled', 'unpaid'
    stripe_subscription_id = db.Column(db.String(200), nullable=True)
    stripe_customer_id     = db.Column(db.String(200), nullable=True)
    stripe_price_id        = db.Column(db.String(200), nullable=True)
    auto_renew             = db.Column(db.Boolean, default=True)
    date_debut             = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    date_fin               = db.Column(db.DateTime, nullable=True)
    created_at             = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at             = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    settings               = db.Column(db.Text, default='{}')

    def is_active(self) -> bool:
        if self.status != 'active':
            return False
        if self.date_fin and self.date_fin < datetime.utcnow():
            return False
        return True

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'artisan_id': self.artisan_id,
            'module_id': self.module_id,
            'status': self.status,
            'is_active': self.is_active(),
            'stripe_subscription_id': self.stripe_subscription_id,
            'stripe_price_id': self.stripe_price_id,
            'auto_renew': self.auto_renew,
            'date_debut': self.date_debut.isoformat() if self.date_debut else None,
            'date_fin': self.date_fin.isoformat() if self.date_fin else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


def migrate_public_profile_column(engine):
    """Adds the opt-in column to an existing artisans table without changing its rows."""
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    inspector = inspect(engine)
    if not inspector.has_table("artisans"):
        return

    columns = {
        column["name"] for column in inspector.get_columns("artisans")
    }
    if "profil_public" in columns:
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("artisans")
    column_name = preparer.quote("profil_public")
    default_value = "FALSE" if engine.dialect.name == "postgresql" else "0"
    if engine.dialect.name == "postgresql":
        statement = (
            f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS "
            f"{column_name} BOOLEAN NOT NULL DEFAULT {default_value}"
        )
        with engine.begin() as connection:
            connection.execute(text(statement))
        return

    try:
        with engine.begin() as connection:
            connection.execute(text(
                f"ALTER TABLE {table_name} ADD COLUMN "
                f"{column_name} BOOLEAN NOT NULL DEFAULT {default_value}"
            ))
    except OperationalError:
        if "profil_public" not in {
            column["name"] for column in inspect(engine).get_columns("artisans")
        }:
            raise


def migrate_direct_request_columns(engine):
    """Adds direct-request metadata to existing leads without rewriting rows."""
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    inspector = inspect(engine)
    if not inspector.has_table("leads"):
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("leads")
    column_definitions = {
        "direct_artisan_id": (
            "INTEGER REFERENCES artisans(id) ON DELETE SET NULL"
        ),
        "demande_type": "VARCHAR(20) NOT NULL DEFAULT 'generale'",
        "consentement_coordonnees": (
            "BOOLEAN NOT NULL DEFAULT "
            + ("FALSE" if engine.dialect.name == "postgresql" else "0")
        ),
        "consentement_at": "TIMESTAMP",
        "consentement_version": "VARCHAR(40)",
        "submission_key": "VARCHAR(36)",
    }

    for column_name, definition in column_definitions.items():
        existing_columns = {
            column["name"] for column in inspect(engine).get_columns("leads")
        }
        if column_name in existing_columns:
            continue

        quoted_column = preparer.quote(column_name)
        if engine.dialect.name == "postgresql":
            statement = (
                f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS "
                f"{quoted_column} {definition}"
            )
            with engine.begin() as connection:
                connection.execute(text(statement))
            continue

        try:
            with engine.begin() as connection:
                connection.execute(text(
                    f"ALTER TABLE {table_name} ADD COLUMN "
                    f"{quoted_column} {definition}"
                ))
        except OperationalError:
            refreshed_columns = {
                column["name"] for column in inspect(engine).get_columns("leads")
            }
            if column_name not in refreshed_columns:
                raise

    with engine.begin() as connection:
        connection.execute(text(
            f"CREATE INDEX IF NOT EXISTS "
            f"{preparer.quote('idx_lead_direct_artisan')} "
            f"ON {table_name} ({preparer.quote('direct_artisan_id')})"
        ))
        connection.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS "
            f"{preparer.quote('uq_lead_submission_key')} "
            f"ON {table_name} ({preparer.quote('submission_key')})"
        ))


def migrate_lead_purchase_columns(engine):
    """Adds temporary purchase-lock columns to existing leads without rewriting rows."""
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    inspector = inspect(engine)
    if not inspector.has_table("leads"):
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("leads")
    column_definitions = {
        "purchase_pending_artisan_id": (
            "INTEGER REFERENCES artisans(id) ON DELETE SET NULL"
        ),
        "purchase_pending_request_key": "VARCHAR(36)",
        "purchase_pending_expires_at": "TIMESTAMP",
        "purchased_at": "TIMESTAMP",
    }

    for column_name, definition in column_definitions.items():
        existing_columns = {
            column["name"] for column in inspect(engine).get_columns("leads")
        }
        if column_name in existing_columns:
            continue

        quoted_column = preparer.quote(column_name)
        statement = (
            f"ALTER TABLE {table_name} ADD COLUMN "
            f"{'IF NOT EXISTS ' if engine.dialect.name == 'postgresql' else ''}"
            f"{quoted_column} {definition}"
        )
        try:
            with engine.begin() as connection:
                connection.execute(text(statement))
        except OperationalError:
            refreshed_columns = {
                column["name"] for column in inspect(engine).get_columns("leads")
            }
            if column_name not in refreshed_columns:
                raise

    with engine.begin() as connection:
        connection.execute(text(
            f"CREATE INDEX IF NOT EXISTS "
            f"{preparer.quote('idx_lead_purchase_pending')} "
            f"ON {table_name} ({preparer.quote('purchase_pending_artisan_id')})"
        ))


def migrate_notification_idempotency_column(engine):
    """Adds an idempotency key to existing notification tables without data loss."""
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    if not inspect(engine).has_table("notifications"):
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("notifications")
    column_name = preparer.quote("idempotency_key")
    columns = {
        column["name"] for column in inspect(engine).get_columns("notifications")
    }
    if "idempotency_key" not in columns:
        statement = (
            f"ALTER TABLE {table_name} ADD COLUMN "
            f"{'IF NOT EXISTS ' if engine.dialect.name == 'postgresql' else ''}"
            f"{column_name} VARCHAR(64)"
        )
        try:
            with engine.begin() as connection:
                connection.execute(text(statement))
        except OperationalError:
            refreshed = {
                column["name"]
                for column in inspect(engine).get_columns("notifications")
            }
            if "idempotency_key" not in refreshed:
                raise

    with engine.begin() as connection:
        connection.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS "
            f"{preparer.quote('uq_notification_idempotency_key')} "
            f"ON {table_name} ({column_name})"
        ))


def migrate_lead_pricing_columns(engine):
    """Ajoute les colonnes de classification et de tarification dynamique
    à la table leads existante, sans perte de données (migration additive).

    Grille de lancement : 5 €, 10 €, 30 €, 50 € (jamais de niveau à 100 €).
    Les leads existants conservent le niveau par défaut « intermediaire » (10 €)
    jusqu'à leur requalification éventuelle côté serveur.
    """
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    inspector = inspect(engine)
    if not inspector.has_table("leads"):
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("leads")
    false_literal = "FALSE" if engine.dialect.name == "postgresql" else "0"
    column_definitions = {
        "sector": "VARCHAR(30) NOT NULL DEFAULT 'btp'",
        "project_category": "VARCHAR(40) NOT NULL DEFAULT 'intermediaire'",
        "price_cents": "INTEGER NOT NULL DEFAULT 1000",
        "quality_score": "INTEGER NOT NULL DEFAULT 50",
        "quality_level": "VARCHAR(20) NOT NULL DEFAULT 'moyenne'",
        "project_details_json": "TEXT DEFAULT '{}'",
        "needs_human_review": f"BOOLEAN NOT NULL DEFAULT {false_literal}",
    }

    for column_name, definition in column_definitions.items():
        existing_columns = {
            column["name"] for column in inspect(engine).get_columns("leads")
        }
        if column_name in existing_columns:
            continue

        quoted_column = preparer.quote(column_name)
        statement = (
            f"ALTER TABLE {table_name} ADD COLUMN "
            f"{'IF NOT EXISTS ' if engine.dialect.name == 'postgresql' else ''}"
            f"{quoted_column} {definition}"
        )
        try:
            with engine.begin() as connection:
                connection.execute(text(statement))
        except OperationalError:
            refreshed_columns = {
                column["name"] for column in inspect(engine).get_columns("leads")
            }
            if column_name not in refreshed_columns:
                raise


def migrate_pro_subscription_plan_code_column(engine):
    """Ajoute plan_code à pro_agent_subscriptions sans perte de données.

    Migration additive du registre central des droits (lot C) : l'offre du
    catalogue à l'origine de chaque abonnement Pro.
    """
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return

    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    inspector = inspect(engine)
    if not inspector.has_table("pro_agent_subscriptions"):
        return

    preparer = engine.dialect.identifier_preparer
    table_name = preparer.quote("pro_agent_subscriptions")
    column_name = preparer.quote("plan_code")
    existing_columns = {
        column["name"]
        for column in inspector.get_columns("pro_agent_subscriptions")
    }
    if "plan_code" in existing_columns:
        return

    statement = (
        f"ALTER TABLE {table_name} ADD COLUMN "
        f"{'IF NOT EXISTS ' if engine.dialect.name == 'postgresql' else ''}"
        f"{column_name} VARCHAR(50)"
    )
    try:
        with engine.begin() as connection:
            connection.execute(text(statement))
    except OperationalError:
        refreshed = {
            column["name"]
            for column in inspect(engine).get_columns("pro_agent_subscriptions")
        }
        if "plan_code" not in refreshed:
            raise


def init_db(app):
    """Initialise SQLAlchemy, crée les tables manquantes
    et ajoute automatiquement les colonnes manquantes.

    Compatible PostgreSQL.
    N'efface ni ne recrée les données existantes.
    """
    db.init_app(app)

    with app.app_context():
        # Register these tables before create_all inspects SQLAlchemy metadata.
        import ecosystem_models  # noqa: F401

        # 1. Crée uniquement les TABLES qui n'existent pas encore.
        db.create_all()

        engine = db.engine

        migrate_public_profile_column(engine)
        migrate_direct_request_columns(engine)
        migrate_lead_purchase_columns(engine)
        migrate_notification_idempotency_column(engine)
        migrate_lead_pricing_columns(engine)
        migrate_pro_subscription_plan_code_column(engine)

        # Catalogue des offres du registre central des droits (idempotent).
        try:
            from entitlements import seed_plan_catalogue

            seed_plan_catalogue()
        except Exception as catalogue_error:
            print(f"[ERREUR] Initialisation du catalogue des plans : {catalogue_error}")

        # Cette synchronisation automatique est destinée à PostgreSQL.
        if engine.dialect.name != "postgresql":
            print(
                f"[INFO] Synchronisation automatique des colonnes ignoree "
                f"(base detectee : {engine.dialect.name})."
            )
            print("[OK] Base de donnees initialisee.")
            return

        from sqlalchemy import inspect, text

        inspector = inspect(engine)

        # Parcourt automatiquement TOUS les modèles SQLAlchemy.
        for table in db.metadata.sorted_tables:

            table_name = table.name

            # Vérifie que la table existe réellement en base.
            if not inspector.has_table(table_name):
                continue

            try:
                existing_columns = {
                    column["name"]
                    for column in inspector.get_columns(table_name)
                }

                for column in table.columns:

                    # Colonne déjà présente : rien à faire.
                    if column.name in existing_columns:
                        continue

                    # Convertit le type SQLAlchemy vers le type PostgreSQL.
                    column_type = column.type.compile(
                        dialect=engine.dialect
                    )

                    # Sécurise les noms de table/colonne.
                    preparer = engine.dialect.identifier_preparer
                    quoted_table = preparer.quote(table_name)
                    quoted_column = preparer.quote(column.name)

                    sql = (
                        f"ALTER TABLE {quoted_table} "
                        f"ADD COLUMN IF NOT EXISTS "
                        f"{quoted_column} {column_type}"
                    )

                    print(
                        f"[AJOUT] Ajout automatique de la colonne "
                        f"{table_name}.{column.name} ({column_type})..."
                    )

                    try:
                        with engine.begin() as connection:
                            connection.execute(text(sql))

                        print(
                            f"   [OK] {table_name}.{column.name} ajoutee."
                        )

                    except Exception as column_error:
                        print(
                            f"   [ERREUR] Impossible d'ajouter "
                            f"{table_name}.{column.name} : "
                            f"{column_error}"
                        )

            except Exception as table_error:
                print(
                    f"[ERREUR] Impossible de verifier la table "
                    f"{table_name} : {table_error}"
                )

        # ─── 2. Crée les INDEX manquants ─────────────────────
        # db.create_all() crée les index UNIQUEMENT sur les tables
        # qu'il vient de créer. Sur une table existante, les nouveaux
        # index déclarés dans les modèles ne sont jamais ajoutés.
        # Cette seconde boucle s'en charge.
        for table in db.metadata.sorted_tables:

            table_name = table.name

            if not inspector.has_table(table_name):
                continue

            try:
                # Récupère les index existants en base
                existing_indexes = {
                    idx.get("name")
                    for idx in inspector.get_indexes(table_name)
                    if idx.get("name")
                }

                # Ajoute aussi les contraintes d'unicité (souvent
                # représentées comme des index implicites en PG)
                for uc in inspector.get_unique_constraints(table_name):
                    uc_name = uc.get("name")
                    if uc_name:
                        existing_indexes.add(uc_name)

                preparer = engine.dialect.identifier_preparer

                for index in table.indexes:

                    if index.name in existing_indexes:
                        continue

                    columns = ", ".join(
                        preparer.quote(col.name)
                        for col in index.columns
                    )
                    quoted_index = preparer.quote(index.name)
                    quoted_table = preparer.quote(table_name)
                    unique = "UNIQUE " if index.unique else ""

                    sql = (
                        f"CREATE {unique}INDEX IF NOT EXISTS "
                        f"{quoted_index} ON {quoted_table} ({columns})"
                    )

                    print(
                        f"[AJOUT] Creation de l'index manquant "
                        f"{table_name}.{index.name}..."
                    )

                    try:
                        with engine.begin() as connection:
                            connection.execute(text(sql))
                        print(f"   [OK] Index {index.name} cree.")
                    except Exception as index_error:
                        print(
                            f"   [ERREUR] Impossible de creer "
                            f"{index.name} : {index_error}"
                        )

            except Exception as table_error:
                print(
                    f"[ERREUR] Impossible de verifier les index de "
                    f"{table_name} : {table_error}"
                )
        print("[OK] Base de donnees initialisee et schema verifie.")


class SchedulerJobState(db.Model):
    """Last completed UTC slot for each distributed background job."""

    __tablename__ = "scheduler_job_states"

    job_name = db.Column(db.String(80), primary_key=True)
    last_successful_slot = db.Column(db.String(32), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SchedulerJobDelivery(db.Model):
    """Deduplication ledger for scheduler-triggered external deliveries."""

    __tablename__ = "scheduler_job_deliveries"
    __table_args__ = (
        db.UniqueConstraint(
            "job_name",
            "recipient_id",
            "period_key",
            name="uq_scheduler_delivery_job_recipient_period",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    job_name = db.Column(db.String(80), nullable=False)
    recipient_id = db.Column(db.Integer, nullable=False)
    period_key = db.Column(db.String(32), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="sending")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
