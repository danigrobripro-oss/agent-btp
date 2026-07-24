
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

    # ─── NOUVEAUX CHAMPS ABONNEMENT ───────────────────────────
    plan                    = db.Column(db.String(20), default='standard')   # standard / pro
    stripe_subscription_id  = db.Column(db.String(200), nullable=True)
    subscription_active     = db.Column(db.Boolean, default=False)

    # ─── POUR LE PORTAIL CLIENT STRIPE ────────────────────────
    stripe_customer_id      = db.Column(db.String(200), nullable=True)

    date_inscription = db.Column(db.DateTime, default=datetime.utcnow)
    leads_achetes    = db.relationship('Lead', backref='artisan', lazy=True,
                                       foreign_keys='Lead.artisan_id')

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
        }
        if private:
            data['email'] = self.email
            data['stripe_subscription_id'] = self.stripe_subscription_id
            data['stripe_customer_id'] = self.stripe_customer_id
        return data


class Lead(db.Model):
    __tablename__ = 'leads'

    id                = db.Column(db.Integer, primary_key=True)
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


def init_db(app):
    """Initialise SQLAlchemy et crée les tables si elles n'existent pas."""
    db.init_app(app)
    with app.app_context():
        db.create_all()
        print("✅ Base de données initialisée.")
