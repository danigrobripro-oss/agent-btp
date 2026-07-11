import os, json, base64, requests, math
from datetime import timedelta
from flask import Flask, request, jsonify, session
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from database import SessionLocal, init_db, Artisan, Lead
import stripe
import anthropic  # pip install anthropic

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret")
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7)
)
CORS(app, supports_credentials=True, origins=[
    "https://batiswift.onrender.com",
    "http://localhost:5500",
    "http://127.0.0.1:5500"
])

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
claude = anthropic.Anthropic(api_key=os.getenv("CLAUDE_API_KEY"))
INFOBIP_API_KEY = os.getenv("INFOBIP_API_KEY")
INFOBIP_BASE_URL = "https://api.infobip.com"  # ajustez selon votre région

init_db()
db = SessionLocal()  # pour simplifier (utilisez un context manager en prod)

# ---------- Géocodage gratuit (Nominatim) ----------
def geocode_ville(ville):
    """Retourne (lat, lon) pour une ville donnée."""
    try:
        url = "https://nominatim.openstreetmap.org/search"
        resp = requests.get(url, params={"q": ville, "format": "json", "limit": 1}, headers={"User-Agent": "BatiSwift/1.0"})
        data = resp.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except:
        pass
    return None, None

def haversine(lat1, lon1, lat2, lon2):
    """Distance en km entre deux points GPS."""
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

# ---------- Qualification Claude ----------
def qualifier_lead(description):
    """Appelle Claude pour extraire type_travaux, urgence, et un résumé."""
    prompt = f"""Tu es un assistant qui analyse une demande de travaux.
Réponds UNIQUEMENT avec un objet JSON valide contenant :
- "type_travaux": parmi plomberie, électricité, peinture, menuiserie, toiture, chauffage, serrurerie, général
- "urgence": immédiate, normale, faible
- "resume": une phrase résumant la demande (max 100 caractères)

Demande client : "{description}"
JSON :"""
    message = claude.messages.create(
        model="claude-3-haiku-20240307",
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}]
    )
    try:
        # Extraction du JSON (parfois Claude ajoute des backticks)
        content = message.content[0].text
        json_start = content.find("{")
        json_end = content.rfind("}")+1
        return json.loads(content[json_start:json_end])
    except:
        return {"type_travaux": "général", "urgence": "normale", "resume": description[:100]}

# ---------- FAQ dynamique ----------
FAQ_KNOWLEDGE = """
BâtiSwift est une plateforme qui met en relation des clients ayant des travaux et des artisans qualifiés.
Les artisans paient 10€ par lead (client intéressé). Les clients déposent leur demande gratuitement.
Les délais de réponse varient selon les artisans, mais en moyenne quelques heures.
Pour tout problème technique, contactez support@batiswift.fr.
"""

@app.route("/api/faq", methods=["POST"])
def faq():
    data = request.json
    question = data.get("question", "")
    if not question:
        return jsonify({"error": "Question requise"}), 400
    prompt = f"""Tu es l'assistant de BâtiSwift. Base-toi UNIQUEMENT sur la documentation suivante pour répondre :
{FAQ_KNOWLEDGE}
Question : {question}
Réponse (courte et utile) :"""
    message = claude.messages.create(
        model="claude-3-haiku-20240307",
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}]
    )
    return jsonify({"reponse": message.content[0].text.strip()})

# ---------- Routes existantes (inscription, connexion, ...) ----------
# [Les routes register, login, me, logout, client/request, leads, stats restent inchangées, 
# mais nous allons enrichir client/request avec le géocodage et la qualification Claude, 
# et artisan/leads avec calcul de distance.]

@app.route("/api/artisan/register", methods=["POST"])
def register_artisan():
    data = request.json
    # Récupération des champs + géocodage de la ville
    nom = data.get("nom","").strip()
    email = data.get("email","").strip().lower()
    password = data.get("password","")
    telephone = data.get("telephone","").strip()
    ville = data.get("ville","").strip()
    rayon = data.get("rayon", 30)
    lat, lon = None, None
    if ville:
        lat, lon = geocode_ville(ville)
    # Vérifications...
    existant = db.query(Artisan).filter_by(email=email).first()
    if existant:
        return jsonify({"error": "Un compte existe déjà avec cet email."}), 409
    artisan = Artisan(
        nom=nom, email=email, password=generate_password_hash(password),
        telephone=telephone, ville=ville, latitude=lat, longitude=lon, rayon=rayon
    )
    db.add(artisan)
    db.commit()
    session.permanent = True
    session["artisan_id"] = artisan.id
    return jsonify({"message": "Inscription réussie.", "artisan": {"id": artisan.id, "nom": artisan.nom, "email": artisan.email}}), 201

# login, me, logout identiques (inchangés)

@app.route("/api/client/request", methods=["POST"])
def client_request():
    nom = request.form.get("nom","").strip()
    telephone = request.form.get("telephone","").strip()
    ville = request.form.get("ville","").strip()
    description = request.form.get("description","").strip()
    photos_files = request.files.getlist("photos")
    # Validation...
    lat, lon = geocode_ville(ville) if ville else (None, None)
    # Qualification par Claude
    qualif = qualifier_lead(description)
    # Photos en base64
    photos_base64 = []
    for file in photos_files:
        if file.filename:
            b64 = base64.b64encode(file.read()).decode("utf-8")
            photos_base64.append(f"data:{file.mimetype};base64,{b64}")
    lead = Lead(
        client_nom=nom, client_telephone=telephone, client_ville=ville,
        latitude=lat, longitude=lon, description=description,
        type_travaux=qualif.get("type_travaux", "général"),
        urgence=qualif.get("urgence", "normale"),
        photos="||".join(photos_base64) if photos_base64 else None,
        historique=json.dumps([{"role": "client", "content": description}], ensure_ascii=False)
    )
    db.add(lead)
    db.commit()

    # Notifier les artisans compatibles
    notifier_artisans_proches(lead)

    return jsonify({"message": "Demande enregistrée.", "lead_id": lead.id}), 201

def notifier_artisans_proches(lead):
    """Envoie une notification Infobip aux artisans dans le rayon."""
    artisans = db.query(Artisan).all()
    for artisan in artisans:
        if lead.latitude and lead.longitude and artisan.latitude and artisan.longitude:
            dist = haversine(lead.latitude, lead.longitude, artisan.latitude, artisan.longitude)
            if dist <= artisan.rayon:
                envoyer_sms(artisan.telephone, f"Nouveau lead BâtiSwift à {lead.client_ville} ({dist:.0f} km): {lead.description[:60]}... Connectez-vous pour l'acheter.")
        elif artisan.ville and lead.client_ville and artisan.ville.lower() == lead.client_ville.lower():
            # Fallback si pas de coordonnées
            envoyer_sms(artisan.telephone, f"Nouveau lead BâtiSwift à {lead.client_ville}: {lead.description[:60]}... Connectez-vous.")

def envoyer_sms(numero, texte):
    if not INFOBIP_API_KEY or not numero:
        return
    try:
        requests.post(
            f"{INFOBIP_BASE_URL}/sms/2/text/advanced",
            json={
                "messages": [{
                    "from": "BatiSwift",
                    "destinations": [{"to": numero}],
                    "text": texte
                }]
            },
            headers={"Authorization": f"App {INFOBIP_API_KEY}"}
        )
    except Exception as e:
        print("Erreur notification Infobip:", e)

@app.route("/api/artisan/leads", methods=["GET"])
def artisan_leads():
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401
    leads = db.query(Lead).filter_by(statut="disponible").all()
    result = []
    for l in leads:
        # Calcul de la distance
        dist = None
        if artisan.latitude and artisan.longitude and l.latitude and l.longitude:
            dist = haversine(artisan.latitude, artisan.longitude, l.latitude, l.longitude)
            if dist > artisan.rayon:
                continue
        elif artisan.ville and l.client_ville and artisan.ville.lower() != l.client_ville.lower():
            continue
        result.append({
            "id": l.id,
            "client_ville": l.client_ville,
            "description": l.description[:100] + "…" if len(l.description)>100 else l.description,
            "type_travaux": l.type_travaux,
            "urgence": l.urgence,
            "date_creation": l.date_creation.isoformat(),
            "distance_km": round(dist, 1) if dist else None
        })
    return jsonify(result)

# Route pour tagger un lead acheté
@app.route("/api/leads/<int:lead_id>/tag", methods=["PATCH"])
def tag_lead(lead_id):
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401
    lead = db.query(Lead).filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable ou non acheté"}), 404
    tags = request.json.get("tags")
    if isinstance(tags, list):
        lead.tags = json.dumps(tags)
        db.commit()
    return jsonify({"message": "Tags mis à jour", "tags": tags})

# Ajout d'une note dans l'historique (pour l'artisan)
@app.route("/api/leads/<int:lead_id>/note", methods=["POST"])
def add_note(lead_id):
    artisan = artisan_from_session()
    if not artisan:
        return jsonify({"error": "Non connecté"}), 401
    lead = db.query(Lead).filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable ou non acheté"}), 404
    note = request.json.get("note", "").strip()
    if note:
        historique = json.loads(lead.historique) if lead.historique else []
        historique.append({"role": "artisan", "content": note})
        lead.historique = json.dumps(historique, ensure_ascii=False)
        db.commit()
    return jsonify({"message": "Note ajoutée"})

# Stats inchangées
@app.route("/api/stats")
def stats():
    nb_leads = db.query(Lead).filter_by(statut="disponible").count()
    nb_artisans = db.query(Artisan).count()
    return jsonify({"leads_disponibles": nb_leads, "artisans_inscrits": nb_artisans})

# ... (le reste des routes : create-payment-intent, webhook stripe, etc.)

if __name__ == "__main__":
    app.run(debug=True, port=5000)
