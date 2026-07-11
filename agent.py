import os
import json
import base64
from datetime import timedelta
from flask import Flask, request, jsonify, session
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from database import SessionLocal, init_db, Artisan, Lead
import stripe

# ---------- Initialisation ----------
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-change-me")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = True   # True en production (HTTPS), False en local
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)

# CORS : autorise le frontend BatiSwift (en prod et en local)
CORS(app, supports_credentials=True, origins=[
    "https://batiswift.onrender.com",
    "http://localhost:5500",
    "http://127.0.0.1:5500"
])

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")

# Base de données auto-initialisée
init_db()

# ---------- Utilitaires ----------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

db_session = SessionLocal()  # Pour simplifier, on utilisera une session globale (à améliorer en prod avec un context manager)

def artisan_from_session():
    artisan_id = session.get("artisan_id")
    if not artisan_id:
        return None
    return db_session.query(Artisan).filter_by(id=artisan_id).first()

# ---------- Routes Artisan ----------
@app.route("/api/artisan/register", methods=["POST"])
def register_artisan():
    data = request.json
    nom = data.get("nom", "").strip()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    telephone = data.get("telephone", "").strip()
    ville = data.get("ville", "").strip()
    rayon = data.get("rayon", 30)

    if not nom or not email or not password:
        return jsonify({"error": "Nom, email et mot de passe obligatoires."}), 400

    existant = db_session.query(Artisan).filter_by(email=email).first()
    if existant:
        return jsonify({"error": "Un compte existe déjà avec cet email."}), 409

    hashed = generate_password_hash(password)
    artisan = Artisan(
        nom=nom, email=email, password=hashed,
        telephone=telephone, ville=ville, rayon=rayon
    )
    db_session.add(artisan)
    db_session.commit()

    # Connexion automatique après inscription
    session.permanent = True
    session["artisan_id"] = artisan.id
    return jsonify({"message": "Inscription réussie.", "artisan": {"id": artisan.id, "nom": artisan.nom, "email": artisan.email}}), 201

@app.route("/api/artisan/login", methods=["POST"])
def login_artisan():
    data = request.json
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    if not email or not password:
        return jsonify({"error": "Email et mot de passe requis."}), 400

    artisan = db_session.query(Artisan).filter_by(email=email).first()
    if not artisan or not check_password_hash(artisan.password, password):
        return jsonify({"error": "Email ou mot de passe incorrect."}), 401

    session.permanent = True
    session["artisan_id"] = artisan.id
    return jsonify({"message": "Connexion réussie.", "artisan": {"id": artisan.id, "nom": artisan.nom, "email": artisan.email}}), 200

@app.route("/api/me", methods=["GET"])
def me():
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401
    return jsonify({"id": artisan.id, "nom": artisan.nom, "email": artisan.email, "ville": artisan.ville, "rayon": artisan.rayon})

@app.route("/api/logout", methods=["POST"])
def logout():
    session.pop("artisan_id", None)
    return jsonify({"message": "Déconnexion réussie."}), 200

# ---------- Routes Client (soumission de demande) ----------
@app.route("/api/client/request", methods=["POST"])
def client_request():
    nom = request.form.get("nom", "").strip()
    telephone = request.form.get("telephone", "").strip()
    ville = request.form.get("ville", "").strip()
    description = request.form.get("description", "").strip()
    photos_files = request.files.getlist("photos")

    if not nom or not telephone or not ville or not description:
        return jsonify({"error": "Tous les champs sont obligatoires."}), 400

    # Traitement des photos → stockage en base64
    photos_base64 = []
    for file in photos_files:
        if file.filename:
            b64 = base64.b64encode(file.read()).decode("utf-8")
            photos_base64.append(f"data:{file.mimetype};base64,{b64}")
    photos_str = "||".join(photos_base64) if photos_base64 else None

    lead = Lead(
        client_nom=nom,
        client_telephone=telephone,
        client_ville=ville,
        description=description,
        type_travaux="général",   # pourra être enrichi par Claude plus tard
        urgence="normale",
        photos=photos_str,
        historique=json.dumps([{"role": "client", "message": description}], ensure_ascii=False)
    )
    db_session.add(lead)
    db_session.commit()

    # TODO: déclencher une notification Infobip aux artisans pertinents

    return jsonify({"message": "Demande enregistrée. Un artisan vous contactera.", "lead_id": lead.id}), 201

# ---------- Routes Leads (place de marché) ----------
@app.route("/api/leads/available", methods=["GET"])
def leads_available():
    leads = db_session.query(Lead).filter_by(statut="disponible").all()
    result = []
    for l in leads:
        result.append({
            "id": l.id,
            "client_nom": l.client_nom,
            "client_ville": l.client_ville,
            "description": l.description[:100] + "…" if len(l.description)>100 else l.description,
            "type_travaux": l.type_travaux,
            "urgence": l.urgence,
            "date_creation": l.date_creation.isoformat(),
            "photos": l.photos.split("||")[0] if l.photos else None  # première miniature
        })
    return jsonify(result), 200

@app.route("/api/artisan/leads", methods=["GET"])
def artisan_leads():
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401

    # Filtrage simple par ville (amélioration future avec distance géographique)
    leads = db_session.query(Lead).filter_by(statut="disponible").all()
    result = []
    for l in leads:
        # Vérification grossière : même ville ou ville vide
        if artisan.ville and l.client_ville.lower() != artisan.ville.lower():
            continue
        result.append({
            "id": l.id,
            "client_ville": l.client_ville,
            "description": l.description[:100] + "…" if len(l.description)>100 else l.description,
            "type_travaux": l.type_travaux,
            "urgence": l.urgence,
            "date_creation": l.date_creation.isoformat(),
        })
    return jsonify(result), 200

# ---------- Paiement Stripe ----------
@app.route("/api/create-payment-intent", methods=["POST"])
def create_payment():
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401

    data = request.json
    lead_id = data.get("lead_id")
    lead = db_session.query(Lead).filter_by(id=lead_id, statut="disponible").first()
    if not lead:
        return jsonify({"error": "Lead non disponible."}), 400

    try:
        intent = stripe.PaymentIntent.create(
            amount=1000,  # 10,00 €
            currency="eur",
            metadata={"lead_id": lead_id, "artisan_id": artisan.id},
        )
        # On ne marque pas le lead comme acheté tant que le paiement n'est pas confirmé
        return jsonify({"clientSecret": intent.client_secret}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ---------- Webhook Stripe pour confirmer l'achat ----------
@app.route("/api/webhook/stripe", methods=["POST"])
def stripe_webhook():
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get("Stripe-Signature")
    endpoint_secret = os.getenv("STRIPE_WEBHOOK_SECRET")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, endpoint_secret)
    except ValueError:
        return "Invalid payload", 400
    except stripe.error.SignatureVerificationError:
        return "Invalid signature", 400

    if event["type"] == "payment_intent.succeeded":
        intent = event["data"]["object"]
        lead_id = intent["metadata"]["lead_id"]
        artisan_id = intent["metadata"]["artisan_id"]
        lead = db_session.query(Lead).filter_by(id=int(lead_id)).first()
        if lead and lead.statut == "disponible":
            lead.statut = "acheté"
            lead.artisan_id = int(artisan_id)
            db_session.commit()
            # Envoyer une notification à l'artisan avec les coordonnées (à implémenter)
    return "OK", 200

# ---------- Stats publiques ----------
@app.route("/api/stats", methods=["GET"])
def stats():
    nb_leads = db_session.query(Lead).filter_by(statut="disponible").count()
    nb_artisans = db_session.query(Artisan).count()
    return jsonify({"leads_disponibles": nb_leads, "artisans_inscrits": nb_artisans}), 200

# ---------- Démarrage ----------
if __name__ == "__main__":
    app.run(debug=True, port=5000)
