"""
BâtiSwift AI — ai_models.py
Tables NOUVELLES et additives de l'espace privé (aucune table existante n'est modifiée).
Elles sont créées automatiquement par db.create_all() dans init_db() : ce module doit être importé
AVANT l'appel à init_db(app) (c'est le cas via ai_routes.py, importé en tête de agent.py).
Tous les montants sont des entiers en centimes. Chaque ligne appartient à un artisan (artisan_id).
"""
import json
from datetime import datetime
from database import db


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except (ValueError, TypeError):
        return default


class AIQuoteAnalysis(db.Model):
    __tablename__ = "ai_quote_analyses"
    __table_args__ = (db.Index("idx_aiqa_artisan_date", "artisan_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False)
    titre = db.Column(db.String(150), nullable=False)
    source = db.Column(db.String(20), default="texte")          # texte | fichier
    filename = db.Column(db.String(150), nullable=True)
    input_text = db.Column(db.Text, nullable=True)
    result_json = db.Column(db.Text, default="{}")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def result(self):
        return _loads(self.result_json, {})

    def to_dict(self, full=True):
        d = {"id": self.id, "titre": self.titre, "source": self.source, "filename": self.filename,
             "created_at": self.created_at.isoformat()}
        if full:
            d["result"] = self.result()
            d["input_text"] = self.input_text
        else:
            d["synthese"] = (self.result().get("synthese") or "")[:200]
        return d


class AIChantier(db.Model):
    """Chantier de l'artisan, partagé entre Assistant de chantier et Contrôle des factures."""
    __tablename__ = "ai_chantiers"
    __table_args__ = (db.Index("idx_aichantier_artisan", "artisan_id", "statut"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False)
    nom = db.Column(db.String(150), nullable=False)
    client_nom = db.Column(db.String(150), nullable=True)
    adresse = db.Column(db.String(250), nullable=True)
    statut = db.Column(db.String(20), default="en_cours", nullable=False)   # en_cours | termine | archive
    budget_achats_cents = db.Column(db.BigInteger, nullable=True)
    prix_vente_ht_cents = db.Column(db.BigInteger, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {"id": self.id, "nom": self.nom, "client_nom": self.client_nom, "adresse": self.adresse,
                "statut": self.statut, "budget_achats_cents": self.budget_achats_cents,
                "prix_vente_ht_cents": self.prix_vente_ht_cents, "created_at": self.created_at.isoformat()}


class AIChantierEntry(db.Model):
    __tablename__ = "ai_chantier_entries"
    __table_args__ = (db.Index("idx_aientry_chantier_date", "chantier_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False, index=True)
    chantier_id = db.Column(db.Integer, db.ForeignKey("ai_chantiers.id"), nullable=False)
    kind = db.Column(db.String(20), nullable=False)       # note | photo | audio | compte_rendu
    content = db.Column(db.Text, nullable=True)           # texte saisi / transcription / compte rendu
    ai_json = db.Column(db.Text, default="{}")            # analyse structurée (photo) 
    filename = db.Column(db.String(150), nullable=True)   # nom d'origine ; le fichier lui-même n'est PAS conservé
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {"id": self.id, "chantier_id": self.chantier_id, "kind": self.kind, "content": self.content,
                "ai": _loads(self.ai_json, {}), "filename": self.filename, "created_at": self.created_at.isoformat()}


class AIInvoice(db.Model):
    __tablename__ = "ai_invoices"
    __table_args__ = (db.Index("idx_aiinv_artisan_site", "artisan_id", "chantier_id"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False)
    chantier_id = db.Column(db.Integer, db.ForeignKey("ai_chantiers.id"), nullable=True)
    fournisseur = db.Column(db.String(150), nullable=True)
    numero = db.Column(db.String(80), nullable=True)
    date_facture = db.Column(db.Date, nullable=True)
    categorie = db.Column(db.String(60), nullable=True)
    total_ht_cents = db.Column(db.BigInteger, nullable=True)
    tva_cents = db.Column(db.BigInteger, nullable=True)
    total_ttc_cents = db.Column(db.BigInteger, nullable=True)
    lines_json = db.Column(db.Text, default="[]")
    filename = db.Column(db.String(150), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def lines(self):
        return _loads(self.lines_json, [])

    def as_check_dict(self):
        return {"fournisseur": self.fournisseur, "numero": self.numero, "date_facture": self.date_facture,
                "total_ht_cents": self.total_ht_cents, "tva_cents": self.tva_cents,
                "total_ttc_cents": self.total_ttc_cents, "lines": self.lines()}

    def to_dict(self):
        return {"id": self.id, "chantier_id": self.chantier_id, "fournisseur": self.fournisseur,
                "numero": self.numero, "date_facture": self.date_facture.isoformat() if self.date_facture else None,
                "categorie": self.categorie, "total_ht_cents": self.total_ht_cents, "tva_cents": self.tva_cents,
                "total_ttc_cents": self.total_ttc_cents, "lines": self.lines(), "filename": self.filename,
                "created_at": self.created_at.isoformat()}


class AIExtraWork(db.Model):
    __tablename__ = "ai_extra_works"
    __table_args__ = (db.Index("idx_aiextra_artisan_date", "artisan_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False)
    titre = db.Column(db.String(150), nullable=False)
    devis_text = db.Column(db.Text, nullable=True)
    constat_text = db.Column(db.Text, nullable=True)
    result_json = db.Column(db.Text, default="{}")
    avenant_text = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self, full=True):
        d = {"id": self.id, "titre": self.titre, "created_at": self.created_at.isoformat(),
             "has_avenant": bool(self.avenant_text)}
        if full:
            d.update({"devis_text": self.devis_text, "constat_text": self.constat_text,
                      "result": _loads(self.result_json, {}), "avenant_text": self.avenant_text})
        return d


class AIFollowUp(db.Model):
    __tablename__ = "ai_followups"
    __table_args__ = (db.Index("idx_aifu_artisan_status", "artisan_id", "statut", "due_date"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False)
    lead_id = db.Column(db.Integer, db.ForeignKey("leads.id"), nullable=True)
    contact_nom = db.Column(db.String(150), nullable=False)
    contact_tel = db.Column(db.String(30), nullable=True)
    contact_email = db.Column(db.String(150), nullable=True)
    sujet = db.Column(db.String(200), nullable=False)
    due_date = db.Column(db.Date, nullable=True)
    statut = db.Column(db.String(20), default="a_faire", nullable=False)    # a_faire | fait | annule
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {"id": self.id, "lead_id": self.lead_id, "contact_nom": self.contact_nom,
                "contact_tel": self.contact_tel, "contact_email": self.contact_email, "sujet": self.sujet,
                "due_date": self.due_date.isoformat() if self.due_date else None, "statut": self.statut,
                "note": self.note, "created_at": self.created_at.isoformat()}


class AIFollowUpLog(db.Model):
    """Journal des envois RÉELLEMENT tentés. resultat = 'envoye' seulement si le service a confirmé."""
    __tablename__ = "ai_followup_logs"
    __table_args__ = (db.Index("idx_aifulog_fu", "followup_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id"), nullable=False, index=True)
    followup_id = db.Column(db.Integer, db.ForeignKey("ai_followups.id"), nullable=False)
    canal = db.Column(db.String(20), nullable=False)       # sms | whatsapp | email
    message = db.Column(db.Text, nullable=False)
    resultat = db.Column(db.String(20), nullable=False)    # envoye | echec
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {"id": self.id, "followup_id": self.followup_id, "canal": self.canal, "message": self.message,
                "resultat": self.resultat, "created_at": self.created_at.isoformat()}


class AIUsageEvent(db.Model):
    """Measured AI call metadata; never stores prompts, files, or credentials."""
    __tablename__ = "ai_usage_events"
    __table_args__ = (
        db.Index("idx_ai_usage_provider_created", "provider", "created_at"),
        db.Index("idx_ai_usage_task_created", "task", "created_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True)
    provider = db.Column(db.String(40), nullable=False)
    model = db.Column(db.String(120), nullable=False)
    task = db.Column(db.String(120), nullable=False)
    status = db.Column(db.String(20), nullable=False)
    input_tokens = db.Column(db.BigInteger, nullable=True)
    output_tokens = db.Column(db.BigInteger, nullable=True)
    total_tokens = db.Column(db.BigInteger, nullable=True)
    error_type = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class AIQuotaUsage(db.Model):
    """Persistent per-artisan quota reservation shared across workers."""
    __tablename__ = "ai_quota_usage"
    __table_args__ = (db.Index("idx_ai_quota_artisan_created", "artisan_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(db.Integer, db.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


