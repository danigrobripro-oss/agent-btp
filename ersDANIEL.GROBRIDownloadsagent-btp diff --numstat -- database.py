[1mdiff --git a/database.py b/database.py[m
[1mindex d2a1fd3..4fc3965 100644[m
[1m--- a/database.py[m
[1m+++ b/database.py[m
[36m@@ -6,6 +6,7 @@[m [mfrom flask_sqlalchemy import SQLAlchemy[m
 from datetime import datetime[m
 from werkzeug.security import generate_password_hash, check_password_hash[m
 import json[m
[32m+[m[32mimport hashlib[m
 [m
 db = SQLAlchemy()[m
 [m
[36m@@ -64,6 +65,7 @@[m [mclass Artisan(db.Model):[m
 [m
     # ─── CHAMPS POUR LES PARAMÈTRES ──────────────────────────[m
     nom_entreprise   = db.Column(db.String(100), nullable=True)[m
[32m+[m[32m    profil_public    = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())[m
     adresse          = db.Column(db.String(200), nullable=True)[m
     siret            = db.Column(db.String(20), nullable=True)[m
     tva_number       = db.Column(db.String(20), nullable=True)[m
[36m@@ -114,6 +116,7 @@[m [mclass Artisan(db.Model):[m
             'date_inscription': self.date_inscription.isoformat(),[m
             'confirmed':        self.confirmed,[m
             'nom_entreprise':   self.nom_entreprise,[m
[32m+[m[32m            'profil_public':    bool(self.profil_public),[m
             'adresse':          self.adresse,[m
             'siret':            self.siret,[m
             'tva_number':       self.tva_number,[m
[36m@@ -163,6 +166,9 @@[m [mclass Lead(db.Model):[m
         db.Index('idx_lead_ville', 'client_ville'),[m
         db.Index('idx_lead_date', 'date_creation'),[m
         db.Index('idx_lead_artisan', 'artisan_id'),[m
[32m+[m[32m        db.Index('idx_lead_direct_artisan', 'direct_artisan_id'),[m
[32m+[m[32m        db.Index('idx_lead_purchase_pending', 'purchase_pending_artisan_id'),[m
[32m+[m[32m        db.Index('uq_lead_submission_key', 'submission_key', unique=True),[m
         db.Index('idx_lead_type', 'type_travaux'),[m
     )[m
 [m
[36m@@ -178,6 +184,33 @@[m [mclass Lead(db.Model):[m
     urgence           = db.Column(db.String(20), default='normale')[m
     statut            = db.Column(db.String(20), default='disponible')[m
     artisan_id        = db.Column(db.Integer, db.ForeignKey('artisans.id'), nullable=True)[m
[32m+[m[32m    direct_artisan_id = db.Column([m
[32m+[m[32m        db.Integer,[m
[32m+[m[32m        db.ForeignKey('artisans.id', ondelete='SET NULL'),[m
[32m+[m[32m        nullable=True,[m
[32m+[m[32m    )[m
[32m+[m[32m    demande_type      = db.Column([m
[32m+[m[32m        db.String(20),[m
[32m+[m[32m        nullable=False,[m
[32m+[m[32m        default='generale',[m
[32m+[m[32m        server_default='generale',[m
[32m+[m[32m    )[m
[32m+[m[32m    consentement_coordonnees = db.Column([m
[32m+[m[32m        db.Boolean,[m
[32m+[m[32m        nullable=False,[m
[32m+[m[32m        default=False,[m
[32m+[m[32m        server_default=db.false(),[m
[32m+[m[32m    )[m
[32m+[m[32m    consentement_at   = db.Column(db.DateTime, nullable=True)[m
[32m+[m[32m    consentement_version = db.Column(db.String(40), nullable=True)[m
[32m+[m[32m    submission_key    = db.Column(db.String(36), nullable=True)[m
[32m+[m[32m    purchase_pending_artisan_id = db.Column([m
[32m+[m[32m        db.Integer,[m
[32m+[m[32m        db.ForeignKey('artisans.id', ondelete='SET NULL'),[m
[32m+[m[32m        nullable=True,[m
[32m+[m[32m    )[m
[32m+[m[32m    purchase_pending_request_key = db.Column(db.String(36), nullable=True)[m
[32m+[m[32m    purchase_pending_expires_at = db.Column(db.DateTime, nullable=True)[m
     date_creation     = db.Column(db.DateTime, default=datetime.utcnow)[m
     photos            = db.Column(db.Text, default='[]')[m
     tags              = db.Column(db.Text, default='[]')[m
[36m@@ -219,6 +252,7 @@[m [mclass Lead(db.Model):[m
             'client_ville':   self.client_ville,[m
             'description':    self.description,[m
             'type_travaux':   self.type_travaux,[m
[32m+[m[32m            'demande_type':   self.demande_type or 'generale',[m
             'urgence':        self.urgence,[m
             'statut':         self.statut,[m
             'date_creation':  self.date_creation.isoformat(),[m
[36m@@ -233,6 +267,54 @@[m [mclass Lead(db.Model):[m
         return base[m
 [m
 [m
[32m+[m[32mclass LeadPaymentAttempt(db.Model):[m
[32m+[m[32m    """Audit and idempotency record for the existing Stripe lead-purchase flow."""[m
[32m+[m
[32m+[m[32m    __tablename__ = 'lead_payment_attempts'[m
[32m+[m
[32m+[m[32m    __table_args__ = ([m
[32m+[m[32m        db.UniqueConstraint('request_key', name='uq_lead_payment_request_key'),[m
[32m+[m[32m        db.UniqueConstraint([m
[32m+[m[32m            'stripe_payment_intent_id',[m
[32m+[m[32m            name='uq_lead_payment_intent_id',[m
[32m+[m[32m        ),[m
[32m+[m[32m        db.UniqueConstraint([m
[32m+[m[32m            'stripe_idempotency_key',[m
[32m+[m[32m            name='uq_lead_payment_idempotency_key',[m
[32m+[m[32m        ),[m
[32m+[m[32m        db.Index('idx_lead_payment_attempt_lead', 'lead_id'),[m
[32m+[m[32m        db.Index('idx_lead_payment_attempt_artisan', 'artisan_id'),[m
[32m+[m[32m        db.Index('idx_lead_payment_attempt_status', 'status'),[m
[32m+[m[32m    )[m
[32m+[m
[32m+[m[32m    id = db.Column(db.Integer, primary_key=True)[m
[32m+[m[32m    lead_id = db.Column([m
[32m+[m[32m        db.Integer,[m
[32m+[m[32m        db.ForeignKey('leads.id', ondelete='RESTRICT'),[m
[32m+[m[32m        nullable=False,[m
[32m+[m[32m    )[m
[32m+[m[32m    artisan_id = db.Column([m
[32m+[m[32m        db.Integer,[m
[32m+[m[32m        db.ForeignKey('artisans.id', ondelete='RESTRICT'),[m
[32m+[m[32m        nullable=False,[m
[32m+[m[32m    )[m
[32m+[m[32m    request_key = db.Column(db.String(36), nullable=False)[m
[32m+[m[32m    stripe_idempotency_key = db.Column(db.String(200), nullable=False)[m
[32m+[m[32m    stripe_payment_intent_id = db.Column(db.String(200), nullable=True)[m
[32m+[m[32m    amount_cents = db.Column(db.Integer, nullable=False)[m
[32m+[m[32m    currency = db.Column(db.String(3), nullable=False, default='eur')[m
[32m+[m[32m    status = db.Column(db.String(32), nullable=False, default='creating')[m
[32m+[m[32m    failure_code = db.Column(db.String(100), nullable=True)[m
[32m+[m[32m    refund_id = db.Column(db.String(200), nullable=True)[m
[32m+[m[32m    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)[m
[32m+[m[32m    updated_at = db.Column([m
[32m+[m[32m        db.DateTime,[m
[32m+[m[32m        nullable=False,[m
[32m+[m[32m        default=datetime.utcnow,[m
[32m+[m[32m        onupdate=datetime.utcnow,[m
[32m+[m[32m    )[m
[32m+[m
[32m+[m
 # ─── TABLE AVIS (NOUVEAU) ─────────────────────────────────────[m
 class Avis(db.Model):[m
     __tablename__ = 'avis'[m
[36m@@ -296,6 +378,104 @@[m [mclass LeadAccessLog(db.Model):[m
         }[m
 [m
 [m
[32m+[m[32m# ─── TABLE NOTIFICATIONS (LOT 5) ────────────────────────[m
[32m+[m[32mclass Notification(db.Model):[m
[32m+[m[32m    """Table de suivi des notifications envoyées.[m
[32m+[m[41m    [m
[32m+[m[32m    Permet de :[m
[32m+[m[32m    - Éviter les doublons (même événement + même destinataire)[m
[32m+[m[32m    - Assurer la traçabilité (qui a reçu quoi, quand, par quel canal)[m
[32m+[m[32m    - Gérer les relances (ne pas relancer si notification récente existe)[m
[32m+[m[32m    - Diagnostiquer les problèmes (statut d'envoi, erreurs)[m
[32m+[m[41m    [m
[32m+[m[32m    Types de notifications :[m
[32m+[m[32m    - new_lead : Nouveau lead disponible (demande générale)[m
[32m+[m[32m    - direct_request : Nouvelle demande directe[m
[32m+[m[32m    - lead_purc