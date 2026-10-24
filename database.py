"""
BâtiSwift — Modèles de base de données
Auto-initialisation au premier lancement.
"""
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
import json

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
            data['reset_token'] = self.reset_token
            data['reset_token_expiry'] = self.reset_token_expiry.isoformat() if self.reset_token_expiry else None

        return data


class Lead(db.Model):
    __tablename__ = 'leads'

    # ─── INDEX ──────────────────────────────────────────────────
    __table_args__ = (
        db.Index('idx_lead_statut', 'statut'),
        db.Index('idx_lead_ville', 'client_ville'),
        db.Index('idx_lead_date', 'date_creation'),
        db.Index('idx_lead_artisan', 'artisan_id'),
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
    date_creation     = db.Column(db.DateTime, default=datetime.utcnow)
    photos            = db.Column(db.Text, default='[]')
    tags              = db.Column(db.Text, default='[]')
    historique        = db.Column(db.Text, default='[]')
    stripe_payment_id = db.Column(db.String(200), nullable=True)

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

    def to_dict(self, include_contact=False) -> dict:
        base = {
            'id':             self.id,
            'client_id':      self.client_id,
            'client_ville':   self.client_ville,
            'description':    self.description,
            'type_travaux':   self.type_travaux,
            'urgence':        self.urgence,
            'statut':         self.statut,
            'date_creation':  self.date_creation.isoformat(),
            'photos':         self.get_photos(),
            'tags':           self.get_tags(),
            'surface_estimee': self.surface_estimee,
            'budget_estime':  self.budget_estime,
        }
        if include_contact:
            base['client_nom']       = self.client_nom
            base['client_telephone'] = self.client_telephone
        return base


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

    def to_dict(self):
        return {
            'id': self.id,
            'artisan_id': self.artisan_id,
            'lead_id': self.lead_id,
            'accessed_at': self.accessed_at.isoformat() if self.accessed_at else None,
        }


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


def init_db(app):
    """Initialise SQLAlchemy, crée les tables manquantes
    et ajoute automatiquement les colonnes manquantes.

    Compatible PostgreSQL.
    N'efface ni ne recrée les données existantes.
    """
    db.init_app(app)

    with app.app_context():
        # 1. Crée uniquement les TABLES qui n'existent pas encore.
        db.create_all()

        engine = db.engine

        # Cette synchronisation automatique est destinée à PostgreSQL.
        if engine.dialect.name != "postgresql":
            print(
                f"ℹ️ Synchronisation automatique des colonnes ignorée "
                f"(base détectée : {engine.dialect.name})."
            )
            print("✅ Base de données initialisée.")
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
                        f"🔧 Ajout automatique de la colonne "
                        f"{table_name}.{column.name} ({column_type})..."
                    )

                    try:
                        with engine.begin() as connection:
                            connection.execute(text(sql))

                        print(
                            f"   ✅ {table_name}.{column.name} ajoutée."
                        )

                    except Exception as column_error:
                        print(
                            f"   ⚠️ Impossible d'ajouter "
                            f"{table_name}.{column.name} : "
                            f"{column_error}"
                        )

            except Exception as table_error:
                print(
                    f"⚠️ Impossible de vérifier la table "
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
                        f"🔧 Création de l'index manquant "
                        f"{table_name}.{index.name}..."
                    )

                    try:
                        with engine.begin() as connection:
                            connection.execute(text(sql))
                        print(f"   ✅ Index {index.name} créé.")
                    except Exception as index_error:
                        print(
                            f"   ⚠️ Impossible de créer "
                            f"{index.name} : {index_error}"
                        )

            except Exception as table_error:
                print(
                    f"⚠️ Impossible de vérifier les index de "
                    f"{table_name} : {table_error}"
                )
        print("✅ Base de données initialisée et schéma vérifié.")
