"""
BâtiSwift — Backend API
Flask + SQLAlchemy + Gemini + Infobip + Stripe + JWT + Brevo
Version corrigée et durcie.

Important : ce fichier suppose que database.py expose :
    db, Artisan, Lead, Avis, init_db
avec les champs utilisés ci-dessous.
"""
import os
import json
import math
import secrets
import logging
import hmac
import hashlib
from datetime import datetime, timedelta, timezone
from functools import wraps, lru_cache

import requests
from flask import Flask, request, jsonify, redirect
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
import google.generativeai as genai
import stripe
import jwt

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from database import db, Artisan, Lead, Avis, LeadAccessLog, ArtisanAISubscription, init_db
from ai_routes import init_ai_blueprint, ai_bp

load_dotenv()

# ============================================================
# LOGGING
# ============================================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("batiswift")

# ============================================================
# APP CONFIG
# ============================================================
app = Flask(__name__)

app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "batiswift-dev-secret-change-in-prod"),
    SQLALCHEMY_DATABASE_URI=os.environ.get("DATABASE_URL", "sqlite:///batiswift.db"),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
)

# ============================================================
# DIAGNOSTIC DATABASE_URL (non sensible)
# ============================================================
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
logger.info("🔎 DATABASE_URL présente : %s", "OUI" if DATABASE_URL else "NON")
if DATABASE_URL:
    # On log seulement le schéma (postgresql://, postgres://, sqlite:///, etc.)
    # sans jamais exposer le mot de passe ou l'hôte complet
    scheme = DATABASE_URL.split("://", 1)[0]
    logger.info("🔎 Schéma DATABASE_URL : %s", scheme)

# ============================================================
# RATE LIMITING (protection des routes publiques)
# ============================================================
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://",
    strategy="fixed-window",
)

@app.errorhandler(429)
def rate_limit_exceeded(e):
    """Réponse JSON propre en cas de dépassement du rate limit."""
    return jsonify({
        "error": "Trop de requêtes. Veuillez réessayer dans quelques minutes.",
        "retry_after": getattr(e, "description", None),
    }), 429

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://batiswift.com").rstrip("/")
BACKEND_URL = os.environ.get("BACKEND_URL", "https://agent-btp.onrender.com").rstrip("/")

CORS_ORIGINS = [
    FRONTEND_URL,
    "https://batiswift.com",
    "https://www.batiswift.com",
    "https://batiswift.onrender.com",
    "https://batiswift-admin.onrender.com",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

CORS(
    app,
    supports_credentials=True,
    origins=list(dict.fromkeys(CORS_ORIGINS)),
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-Requested-With",
        "Accept",
        "X-Admin-Secret",
    ],
    expose_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    max_age=3600,
)
# ============================================================
# MIDDLEWARE CORS EXPLICITE (complément à Flask-CORS)
# ============================================================
@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin", "")
    if origin and origin in CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, Authorization, X-Requested-With, Accept, X-Admin-Secret"
    )
    return response


@app.route("/api/admin/stats", methods=["OPTIONS"])
@app.route("/api/admin/leads", methods=["OPTIONS"])
@app.route("/api/admin/artisans", methods=["OPTIONS"])
@app.route("/api/admin/capacity", methods=["OPTIONS"])
@app.route("/api/admin/stripe/overview", methods=["OPTIONS"])
@app.route("/api/admin/stripe/payments", methods=["OPTIONS"])
@app.route("/api/admin/stripe/subscriptions", methods=["OPTIONS"])
def admin_preflight():
    """Réponse explicite aux requêtes préflight OPTIONS pour les routes admin."""
    return ("", 204)


@app.route("/api/artisan/stripe/connect", methods=["OPTIONS"])
@app.route("/api/artisan/stripe/connect/refresh", methods=["OPTIONS"])
@app.route("/api/artisan/stripe/status", methods=["OPTIONS"])
def stripe_preflight():
    """Réponse explicite aux requêtes préflight OPTIONS pour les routes Stripe."""
    return ("", 204)
IS_TEST_MODE = os.environ.get("IS_TEST_MODE", "false").lower() == "true"


# ============================================================
# INITIALISATION DE LA BASE — EN ARRIÈRE-PLAN
# ============================================================
# Sur Render (Gunicorn), le chargement du module DOIT être rapide :
# sinon le port-scan timeout et le déploiement échoue.
# On lance donc `init_db` dans un thread daemon qui ne bloque PAS
# l'ouverture du port. Un Event sert de filet de sécurité pour
# les toutes premières requêtes si l'init n'est pas encore finie.

import threading

_db_init_done = False
_db_init_lock = threading.Lock()


def _run_init_db():
    """Initialise la base + log le moteur utilisé. Idempotent."""
    global _db_init_done
    if _db_init_done:
        return
    with _db_init_lock:
        if _db_init_done:
            return
        try:
            with app.app_context():
                logger.info("🔄 Initialisation de la base en arrière-plan…")
                init_db(app)
                try:
                    logger.info(
                        "🔎 Moteur SQLAlchemy utilisé : %s",
                        db.engine.dialect.name,
                    )
                except Exception as exc:
                    logger.warning("Diagnostic moteur indisponible : %s", exc)
            _db_init_done = True
            logger.info("✅ Base de données initialisée et schéma vérifié.")
        except Exception:
            logger.exception("❌ Erreur d'initialisation de la base.")


# Lancement en arrière-plan : Gunicorn peut ouvrir le port immédiatement.
threading.Thread(
    target=_run_init_db,
    daemon=True,
    name="batiswift-db-init",
).start()


@app.before_request
def _ensure_db_ready():
    """Filet de sécurité : si le thread d'init a été perdu (fork Gunicorn)
    ou n'a pas encore fini, on init de manière synchrone ici.
    Au pire, la première requête est un peu plus lente.
    """
    if not _db_init_done:
        _run_init_db()


# ============================================================
# JWT
# ============================================================
JWT_SECRET = os.environ.get("JWT_SECRET", app.config["SECRET_KEY"])
JWT_EXPIRATION_HOURS = int(os.environ.get("JWT_EXPIRATION_HOURS", "720"))


def create_token(artisan_id):
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(artisan_id),
        "iat": now,
        "exp": now + timedelta(hours=JWT_EXPIRATION_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Token manquant."}), 401

        token = auth_header[7:].strip()
        if not token:
            return jsonify({"error": "Token manquant."}), 401

        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
            artisan_id = payload.get("sub")
            if not artisan_id:
                return jsonify({"error": "Token invalide."}), 401
            request.artisan_id = int(artisan_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Token invalide."}), 401
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Token expiré."}), 401
        except jwt.InvalidTokenError:
            return jsonify({"error": "Token invalide."}), 401

        return f(*args, **kwargs)

    return decorated


def require_artisan(f):
    """Auth + vérification du rôle artisan pour les routes réservées aux artisans."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        artisan = db.session.get(Artisan, request.artisan_id)
        if not artisan:
            return jsonify({"error": "Compte introuvable."}), 404
        if getattr(artisan, "role", "artisan") != "artisan":
            return jsonify({"error": "Cette fonctionnalité est réservée aux artisans."}), 403
        if not getattr(artisan, "confirmed", True):
            return jsonify({"error": "Veuillez confirmer votre adresse email."}), 403
        return f(*args, **kwargs)

    return decorated

# ============================================================
# BLUEPRINT BÂTISWIFT AI
# ============================================================
# Les fonctions d'envoi sont résolues au moment de l'appel (elles sont définies plus bas dans ce fichier).
ai_blueprint = init_ai_blueprint(require_artisan, services={
    "send_sms": lambda to, msg: send_sms(to, msg),
    "send_whatsapp": lambda to, msg: send_whatsapp(to, msg),
    "send_email": lambda to, subject, html_content: send_brevo_email(to, subject, html_content),
})
app.register_blueprint(ai_blueprint, url_prefix="/api/ai")


def require_pro(f):
    """Auth + rôle artisan + abonnement Pro actif (19€/mois)."""
    @wraps(f)
    @require_artisan
    def decorated(*args, **kwargs):
        artisan = db.session.get(Artisan, request.artisan_id)
        if not artisan:
            return jsonify({"error": "Compte introuvable."}), 404
        is_pro = getattr(artisan, "plan", "free") == "pro" and getattr(artisan, "subscription_active", False)
        if not is_pro:
            return jsonify({"error": "Cette fonctionnalité est réservée aux abonnés BâtiSwift Pro (19€/mois)."}), 403
        return f(*args, **kwargs)

    return decorated

# ============================================================
# SERVICES EXTERNES
# ============================================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    gemini_model = genai.GenerativeModel(os.environ.get("GEMINI_MODEL", "gemini-3.6-flash"))
else:
    gemini_model = None
    logger.warning("GEMINI_API_KEY non définie. L'agent IA ne fonctionnera pas.")

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")

INFOBIP_API_KEY = os.environ.get("INFOBIP_API_KEY", "")
INFOBIP_BASE_URL = os.environ.get("INFOBIP_BASE_URL", "https://api.infobip.com").rstrip("/")
INFOBIP_SENDER = os.environ.get("INFOBIP_SENDER", "447860099299")

DEEPL_API_KEY = os.environ.get("DEEPL_API_KEY", "")
DEEPL_BASE_URL = os.environ.get("DEEPL_BASE_URL", "https://api-free.deepl.com").rstrip("/")

BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "contact@batiswift.com")
BREVO_SENDER_NAME = os.environ.get("BREVO_SENDER_NAME", "BâtiSwift")

# ============================================================
# GÉOCODAGE & DISTANCE
# ============================================================
@lru_cache(maxsize=512)
def geocode_ville(ville):
    """Géocode une ville avec un petit cache mémoire pour éviter les appels répétitifs."""
    ville = (ville or "").strip()
    if not ville:
        return None, None

    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": ville, "format": "json", "limit": 1, "countrycodes": "fr"},
            headers={"User-Agent": "BatiSwift/2.3 contact@batiswift.com"},
            timeout=5,
        )
        response.raise_for_status()
        data = response.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as exc:
        logger.warning("Erreur géocodage %s: %s", ville, exc)

    return None, None


def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def artisan_can_access_lead_contact(artisan, lead):
    """Contrôle d'accès centralisé aux coordonnées privées d'un lead."""
    if not artisan or not lead:
        return False
    if lead.artisan_id is None:
        return False
    if lead.artisan_id != artisan.id:
        return False
    if lead.statut != "acheté":
        return False
    return True


def log_lead_access(artisan_id, lead_id):
    """Ajoute une ligne dans lead_access_logs.

    On ne commit PAS ici : c'est à l'appelant de décider quand
    valider la transaction, pour regrouper plusieurs logs en un
    seul commit si nécessaire.

    La fonction est silencieuse en cas d'erreur : un échec de log
    ne doit JAMAIS bloquer la consultation ou l'achat du lead.
    """
    try:
        entry = LeadAccessLog(
            artisan_id=artisan_id,
            lead_id=lead_id,
        )
        db.session.add(entry)
    except Exception as exc:
        logger.warning(
            "Impossible de tracer l'accès artisan=%s lead=%s : %s",
            artisan_id, lead_id, exc,
        )
# ============================================================
# GEMINI — QUALIFICATION
# ============================================================
QUALIFICATION_PROMPT = """Tu es l'assistant IA de BâtiSwift, plateforme de mise en relation entre clients et artisans BTP qualifiés (plombiers, électriciens, peintres, maçons, chauffagistes, serruriers).

Ton rôle : qualifier la demande du client de façon naturelle, chaleureuse et professionnelle en français.

RÈGLES :
1. Réponds en 2-3 phrases maximum, ton professionnel et rassurant.
2. Si le problème et la ville sont clairs → qualification_complete: true
3. Sinon → pose UNE seule question précise et qualification_complete: false
4. Pour les urgences (fuite d'eau active, coupure électrique dangereuse) → urgence: "immediate"
5. Ne mentionne JAMAIS le JSON dans ta réponse.

TERMINE TOUJOURS ta réponse par :
DATA:{"type_travaux":"plomberie|electricite|peinture|maconnerie|chauffage|serrurerie|autre","urgence":"immediate|normale|faible","localisation":"ville ou null","contact":"telephone ou null","description_qualifiee":"résumé en 1 phrase","qualification_complete":true ou false}

Le JSON doit être sur UNE SEULE LIGNE sans espace après DATA:"""


def parse_ai_response(full_text):
    """Sépare le texte utilisateur du bloc DATA JSON généré par Gemini."""
    if "DATA:" not in full_text:
        return full_text.strip(), {}

    text_part, json_part = full_text.split("DATA:", 1)
    json_line = json_part.strip().splitlines()[0].strip()
    try:
        qualification = json.loads(json_line)
    except (json.JSONDecodeError, TypeError):
        logger.warning("JSON de qualification Gemini invalide: %s", json_line)
        qualification = {}
    return text_part.strip(), qualification


parse_claude_response = parse_ai_response

# ============================================================
# DEEPL
# ============================================================
def translate_text(text, target_lang="FR", source_lang=None):
    if not DEEPL_API_KEY:
        return text

    params = {
        "auth_key": DEEPL_API_KEY,
        "text": text,
        "target_lang": target_lang,
    }
    if source_lang:
        params["source_lang"] = source_lang

    try:
        response = requests.post(
            f"{DEEPL_BASE_URL}/v2/translate",
            data=params,
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("translations", [{}])[0].get("text", text)
    except Exception as exc:
        logger.error("DeepL error: %s", exc)
        return text

# ============================================================
# NOTIFICATIONS
# ============================================================
def send_whatsapp(to: str, message: str) -> bool:
    if not INFOBIP_API_KEY or not to:
        return False

    try:
        response = requests.post(
            f"{INFOBIP_BASE_URL}/whatsapp/1/message/text",
            headers={
                "Authorization": f"App {INFOBIP_API_KEY}",
                "Content-Type": "application/json",
            },
            json={"from": INFOBIP_SENDER, "to": to, "content": {"text": message}},
            timeout=10,
        )
        if response.status_code not in (200, 201, 202):
            logger.error("Infobip WhatsApp %s: %s", response.status_code, response.text)
            return False
        return True
    except requests.RequestException as exc:
        logger.error("Infobip WhatsApp error: %s", exc)
        return False


def send_sms(to: str, message: str) -> bool:
    if not INFOBIP_API_KEY or not to:
        return False

    try:
        response = requests.post(
            f"{INFOBIP_BASE_URL}/sms/2/text/advanced",
            headers={
                "Authorization": f"App {INFOBIP_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "messages": [{
                    "from": INFOBIP_SENDER,
                    "destinations": [{"to": to}],
                    "text": message,
                }]
            },
            timeout=10,
        )
        if response.status_code not in (200, 201, 202):
            logger.error("Infobip SMS %s: %s", response.status_code, response.text)
            return False
        return True
    except requests.RequestException as exc:
        logger.error("Infobip SMS error: %s", exc)
        return False

# ============================================================
# TOKENS
# ============================================================
def generate_confirmation_token():
    return secrets.token_urlsafe(32)


def generate_reset_token():
    return secrets.token_urlsafe(32)

# ============================================================
# BREVO
# ============================================================
def send_brevo_email(to_email: str, subject: str, html_content: str) -> bool:
    if not BREVO_API_KEY or not to_email:
        logger.warning("BREVO_API_KEY manquant ou email absent, email non envoyé.")
        return False

    try:
        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": BREVO_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "sender": {"name": BREVO_SENDER_NAME, "email": BREVO_SENDER_EMAIL},
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": html_content,
            },
            timeout=10,
        )
        if response.status_code in (200, 201, 202):
            logger.info("Email envoyé à %s — %s", to_email, subject)
            return True
        logger.error("Brevo %s: %s", response.status_code, response.text)
        return False
    except requests.RequestException as exc:
        logger.error("Exception Brevo: %s", exc)
        return False


def send_confirmation_email(artisan):
    if not getattr(artisan, "email", None) or not getattr(artisan, "confirmation_token", None):
        return False

    confirmation_link = f"{BACKEND_URL}/api/confirm/{artisan.confirmation_token}"
    subject = "✅ Confirmez votre inscription – BâtiSwift"
    html_content = f"""
    <!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
    <body style="font-family:Arial,sans-serif;background:#F5F0EB;padding:40px 20px;">
      <div style="max-width:520px;margin:0 auto;background:#fff;border-radius:22px;padding:48px 36px;">
        <h1 style="color:#2B2B2B;">✅ Bienvenue, {artisan.nom} !</h1>
        <p>Merci de vous être inscrit sur <strong>BâtiSwift</strong>.</p>
        <p>Pour activer votre compte et recevoir des leads qualifiés, confirmez votre adresse email :</p>
        <p style="text-align:center;margin:32px 0;"><a href="{confirmation_link}" style="background:#2B2B2B;color:#fff;padding:14px 32px;border-radius:50px;text-decoration:none;">Confirmer mon email</a></p>
        <p style="font-size:13px;color:#8B8B8B;">Si vous n'avez pas créé de compte, ignorez cet email.</p>
        <p style="font-size:12px;color:#8B8B8B;text-align:center;margin-top:32px;">© 2026 BâtiSwift</p>
      </div>
    </body></html>
    """
    return send_brevo_email(artisan.email, subject, html_content)


def generate_json_email(prompt, fallback_subject, fallback_html):
    try:
        if not gemini_model:
            raise RuntimeError("Gemini non configuré")
        response = gemini_model.generate_content(prompt)
        content = response.text.strip()
        start = content.find("{")
        end = content.rfind("}")
        if start >= 0 and end > start:
            return json.loads(content[start:end + 1])
        return {"subject": fallback_subject, "html": content}
    except Exception as exc:
        logger.error("Erreur génération email Gemini: %s", exc)
        return {"subject": fallback_subject, "html": fallback_html}


def generate_welcome_content(artisan):
    prompt = f"""Rédige un email HTML de bienvenue pour un artisan qui vient de confirmer son compte BâtiSwift.
Artisan : {artisan.nom}
Spécialité : {getattr(artisan, 'specialite', '')}
Présente brièvement : leads géolocalisés, agent IA 24h/24, alertes WhatsApp et dashboard simple.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
    return generate_json_email(
        prompt,
        "🎉 Bienvenue sur BâtiSwift !",
        f"<p>Bonjour {artisan.nom},</p><p>Votre compte BâtiSwift est désormais actif.</p><p><a href=\"{FRONTEND_URL}/dashboard.html\">Accéder au dashboard</a></p>",
    )


def send_welcome_email(artisan):
    if not getattr(artisan, "email", None):
        return False
    content = generate_welcome_content(artisan)
    return send_brevo_email(artisan.email, content.get("subject", "Bienvenue sur BâtiSwift"), content.get("html", "<p>Bienvenue sur BâtiSwift.</p>"))


def generate_email_content(type_email, artisan, lead=None, extra=None):
    if type_email == "new_lead":
        prompt = f"""Rédige un email HTML court pour l'artisan {artisan.nom} concernant un nouveau lead disponible.
Lead : {lead.client_ville} — {lead.type_travaux} — urgence {lead.urgence} — {(lead.description or '')[:160]}.
Invite à consulter le dashboard pour acheter le lead (10€).
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = ("🔔 Nouveau lead BâtiSwift", f"<p>Nouveau lead à {lead.client_ville} pour {lead.type_travaux}.</p><p><a href=\"{FRONTEND_URL}/dashboard.html\">Voir le lead</a></p>")
    elif type_email == "lead_purchased":
        prompt = f"""Rédige un email HTML de confirmation pour {artisan.nom} qui vient d'acheter un lead.
Client : {lead.client_nom} — téléphone : {lead.client_telephone} — ville : {lead.client_ville} — travaux : {lead.type_travaux} — description : {lead.description}.
Inclure toutes les coordonnées et les prochaines étapes.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = ("✅ Lead acheté – BâtiSwift", f"<p>Client : {lead.client_nom}</p><p>Téléphone : {lead.client_telephone}</p><p>Ville : {lead.client_ville}</p><p>Travaux : {lead.type_travaux}</p>")
    elif type_email == "relance_devis":
        client_nom = (extra or {}).get("client_nom", "le client")
        days = (extra or {}).get("days", 4)
        prompt = f"""Rédige un email HTML de relance pour l'artisan {artisan.nom} concernant un devis envoyé à {client_nom} il y a {days} jours. Encourage une relance rapide et propose un court modèle de message.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = (f"📧 Relance devis J+{days}", f"<p>Pensez à relancer {client_nom} pour votre devis envoyé il y a {days} jours.</p>")
    elif type_email == "demande_avis":
        prompt = f"""Rédige un email HTML pour demander à {lead.client_nom} de laisser un avis après un chantier réalisé par {artisan.nom}. Travaux : {lead.type_travaux}. Utilise ce lien : {FRONTEND_URL}/avis.html?lead_id={lead.id}&artisan_id={artisan.id}.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = ("⭐ Votre avis compte pour BâtiSwift", f"<p>Merci pour votre confiance. <a href=\"{FRONTEND_URL}/avis.html?lead_id={lead.id}&artisan_id={artisan.id}\">Laisser un avis</a></p>")
    else:
        return {"subject": "Message de BâtiSwift", "html": "<p>Bonjour, voici un message de BâtiSwift.</p>"}

    return generate_json_email(prompt, fallback[0], fallback[1])


def send_new_lead_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("new_lead", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Nouveau lead"), content.get("html", "<p>Nouveau lead disponible.</p>"))


def send_lead_purchased_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("lead_purchased", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Lead acheté"), content.get("html", "<p>Votre lead a été acheté.</p>"))


def send_relance_email(artisan, lead, statut_lead, days):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("relance_devis", artisan, lead, {"client_nom": lead.client_nom, "days": days, "statut_lead": statut_lead})
        send_brevo_email(artisan.email, content.get("subject", "Relance"), content.get("html", "<p>Pensez à relancer votre client.</p>"))


def send_avis_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("demande_avis", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Demande d'avis"), content.get("html", "<p>Pensez à demander un avis.</p>"))

# ============================================================
# NOTIFICATION ARTISANS
# ============================================================
def notify_artisans(lead):
    """Notifie les artisans dont la zone d'intervention couvre le lead."""
    artisans = Artisan.query.filter_by(role="artisan", confirmed=True).all()

    for artisan in artisans:
        has_coords = (
            artisan.latitude is not None
            and artisan.longitude is not None
            and lead.latitude is not None
            and lead.longitude is not None
        )

        if has_coords:
            distance = haversine(
                artisan.latitude, artisan.longitude,
                lead.latitude, lead.longitude,
            )
            if distance > (artisan.rayon or 30):
                continue
        else:
            if not artisan.ville or not lead.client_ville:
                continue
            if artisan.ville.strip().casefold() != lead.client_ville.strip().casefold():
                continue

        message_wa = (
            f"🔔 *BâtiSwift* — Nouveau lead !\n\n"
            f"📍 Ville : {lead.client_ville}\n"
            f"🔧 Travaux : {lead.type_travaux}\n"
            f"⚡ Urgence : {lead.urgence}\n"
            f"📝 {(lead.description or '')[:120]}...\n\n"
            f"💶 Lead : 10€ → {FRONTEND_URL}/dashboard.html"
        )

        if getattr(artisan, "notif_whatsapp", True):
            send_whatsapp(artisan.telephone, message_wa)
        if getattr(artisan, "notif_email", True):
            send_new_lead_email(artisan, lead)
        if getattr(artisan, "notif_sms", True):
            send_sms(
                artisan.telephone,
                f"🔔 BâtiSwift: Nouveau lead {lead.client_ville} - "
                f"{lead.type_travaux}. {FRONTEND_URL}/dashboard.html",
            )

# ============================================================
# ROUTES — SANTÉ
# ============================================================
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "BâtiSwift API", "version": "2.3.0"})

# ============================================================
# AUTHENTIFICATION
# ============================================================
@app.route("/api/artisan/register", methods=["POST"])
def artisan_register():
    data = request.get_json(silent=True) or {}
    required = ["nom", "email", "password", "telephone", "ville", "role"]

    for field in required:
        if not str(data.get(field, "")).strip():
            return jsonify({"error": f"Le champ « {field} » est obligatoire."}), 400

    role = str(data["role"]).strip().lower()
    if role not in ("artisan", "client"):
        return jsonify({"error": 'Le rôle doit être "artisan" ou "client".'}), 400

    if role == "artisan":
        current_artisans = Artisan.query.filter_by(role="artisan").count()
        if current_artisans >= ARTISAN_LIMIT:
            logger.warning(
                "Inscription artisan refusée : limite atteinte (%s/%s)",
                current_artisans,
                ARTISAN_LIMIT,
            )
            return jsonify({
                "error": (
                    "Capacité maximale d'artisans atteinte. "
                    "Contactez le support à contact@batiswift.com."
                )
            }), 503

    email = str(data["email"]).strip().lower()
    if Artisan.query.filter_by(email=email).first():
        return jsonify({"error": "Un compte existe déjà avec cet e-mail. Connectez-vous."}), 409

    password = str(data["password"])
    if len(password) < 6:
        return jsonify({"error": "Le mot de passe doit contenir au moins 6 caractères."}), 400

    country = str(data.get("country", "")).strip()
    registration_type = str(data.get("registration_type", "")).strip()
    registration_number = str(data.get("registration_number", "")).strip()

    if role == "artisan" and not IS_TEST_MODE:
        if not country:
            return jsonify({"error": "Le pays est obligatoire pour un artisan."}), 400
        if not registration_type:
            return jsonify({"error": "Le type d'immatriculation est obligatoire pour un artisan."}), 400
        if not registration_number:
            return jsonify({"error": "Le numéro d'immatriculation est obligatoire pour un artisan."}), 400

    try:
        rayon = int(data.get("rayon", 30)) if role == "artisan" else None
    except (TypeError, ValueError):
        return jsonify({"error": "Le rayon doit être un nombre entier."}), 400
    rayon = max(1, min(rayon, 500)) if rayon is not None else None

    artisan = Artisan(
        nom=str(data["nom"]).strip(),
        email=email,
        telephone=str(data["telephone"]).strip(),
        ville=str(data["ville"]).strip(),
        rayon=rayon,
        specialite=str(data.get("specialite", "")).strip() if role == "artisan" else "",
        role=role,
        country=country or None,
        registration_type=registration_type or None,
        registration_number=registration_number or None,
        confirmed=False,
        confirmation_token=generate_confirmation_token(),
    )
    artisan.set_password(password)

    lat, lon = geocode_ville(artisan.ville)
    artisan.latitude = lat
    artisan.longitude = lon

    try:
        db.session.add(artisan)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur création compte: %s", exc)
        return jsonify({"error": "Impossible de créer le compte."}), 500

    send_confirmation_email(artisan)
    token = create_token(artisan.id)

    return jsonify({
        "success": True,
        "message": f"Bienvenue, {artisan.nom} ! Un email de confirmation vous a été envoyé.",
        "token": token,
        "artisan": artisan.to_dict(private=True),
    }), 201


@app.route("/api/confirm/<token>", methods=["GET"])
def confirm_account(token):
    artisan = Artisan.query.filter_by(confirmation_token=token).first()

    if not artisan:
        return """
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>Lien invalide</title>
            <style>
                body {
                    font-family: Arial, sans-serif;
                    background: #F5F0EB;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    min-height: 100vh;
                    margin: 0;
                    padding: 20px;
                }

                .box {
                    max-width: 480px;
                    background: #fff;
                    border-radius: 22px;
                    padding: 48px 36px;
                    text-align: center;
                    box-shadow: 0 8px 32px rgba(43,43,43,.1);
                }

                h1 {
                    color: #2B2B2B;
                }

                p {
                    color: #8B8B8B;
                    line-height: 1.6;
                }
            </style>
        </head>

        <body>
            <div class="box">
                <h1>❌ Lien invalide</h1>
                <p>
                    Ce lien de confirmation est invalide ou a déjà été utilisé.
                </p>
            </div>
        </body>
        </html>
        """, 404

    if artisan.confirmed:
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta http-equiv="refresh" content="3;url={FRONTEND_URL}/connexion.html">
            <title>Compte déjà confirmé</title>
        </head>

        <body style="
            font-family:Arial,sans-serif;
            background:#F5F0EB;
            display:flex;
            align-items:center;
            justify-content:center;
            min-height:100vh;
            margin:0;
            padding:20px;
        ">
            <div style="
                max-width:480px;
                background:#fff;
                border-radius:22px;
                padding:48px 36px;
                text-align:center;
                box-shadow:0 8px 32px rgba(43,43,43,.1);
            ">
                <h1 style="color:#2B2B2B;">✅ Compte déjà confirmé</h1>

                <p style="color:#8B8B8B;line-height:1.6;">
                    Votre adresse email est déjà vérifiée.
                    <br>
                    Redirection vers la connexion…
                </p>
            </div>
        </body>
        </html>
        """

    artisan.confirmed = True
    artisan.confirmation_token = None

    try:
        db.session.commit()

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur confirmation compte artisan %s: %s",
            artisan.id,
            exc,
        )

        return jsonify({
            "error": "Impossible de confirmer le compte."
        }), 500

    try:
        send_welcome_email(artisan)
    except Exception as exc:
        logger.exception(
            "Erreur email de bienvenue artisan %s: %s",
            artisan.id,
            exc,
        )

    if getattr(artisan, "notif_sms", True):
        try:
            send_sms(
                artisan.telephone,
                f"🎉 Bienvenue {artisan.nom} sur BâtiSwift ! "
                f"Votre compte est activé. "
                f"{FRONTEND_URL}/dashboard.html"
            )
        except Exception as exc:
            logger.exception(
                "Erreur SMS de bienvenue artisan %s: %s",
                artisan.id,
                exc,
            )

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <meta http-equiv="refresh" content="3;url={FRONTEND_URL}/dashboard.html">
        <title>Confirmation réussie</title>

        <style>
            body {{
                font-family: Arial, sans-serif;
                background: #F5F0EB;
                display: flex;
                align-items: center;
                justify-content: center;
                min-height: 100vh;
                margin: 0;
                padding: 20px;
            }}

            .box {{
                max-width: 480px;
                background: #fff;
                border-radius: 22px;
                padding: 48px 36px;
                text-align: center;
                box-shadow: 0 8px 32px rgba(43,43,43,.1);
            }}

            h1 {{
                color: #2B2B2B;
            }}

            p {{
                color: #8B8B8B;
                line-height: 1.6;
            }}
        </style>
    </head>

    <body>
        <div class="box">
            <h1>✅ Compte confirmé !</h1>

            <p>
                Votre adresse email a bien été vérifiée.
                <br>
                Redirection vers votre tableau de bord…
            </p>
        </div>
    </body>
    </html>
    """


@app.route("/api/resend-confirmation", methods=["POST"])
def resend_confirmation():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    if not email:
        return jsonify({"error": "Email requis."}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan:
        return jsonify({"success": True, "message": "Si ce compte existe et n'est pas confirmé, un lien a été envoyé."})

    if artisan.confirmed:
        return jsonify({"message": "Ce compte est déjà confirmé. Connectez-vous."}), 200

    artisan.confirmation_token = generate_confirmation_token()
    db.session.commit()
    send_confirmation_email(artisan)
    return jsonify({"success": True, "message": "Un nouveau lien de confirmation vous a été envoyé."})


@app.route("/api/resend-welcome", methods=["POST"])
@require_auth
def resend_welcome():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    if not artisan.confirmed:
        return jsonify({"error": "Veuillez d'abord confirmer votre compte."}), 403
    send_welcome_email(artisan)
    return jsonify({"success": True, "message": "Email de bienvenue renvoyé."})


@app.route("/api/artisan/login", methods=["POST"])
def artisan_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    if not email or not password:
        return jsonify({"error": "E-mail et mot de passe requis."}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan or not artisan.check_password(password):
        return jsonify({"error": "E-mail ou mot de passe incorrect."}), 401

    if not artisan.confirmed:
        return jsonify({
            "error": "Veuillez confirmer votre email avant de vous connecter.",
            "need_confirmation": True,
            "email": artisan.email,
        }), 403

    token = create_token(artisan.id)
    return jsonify({
        "success": True,
        "message": f"Bienvenue, {artisan.nom} !",
        "token": token,
        "artisan": artisan.to_dict(private=True),
    })


@app.route("/api/artisan/logout", methods=["POST"])
def artisan_logout():
    return jsonify({"success": True, "message": "Déconnexion réussie."})


@app.route("/api/me", methods=["GET"])
@require_auth
def get_me():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable.", "authenticated": False}), 404
    return jsonify({"authenticated": True, "artisan": artisan.to_dict(private=True)})

# ============================================================
# PROFIL & NOTIFICATIONS
# ============================================================

@app.route("/api/artisan/settings", methods=["PUT"])
@require_artisan
def update_settings():
    """Enregistre TOUS les paramètres de l'artisan en une seule opération."""

    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    data = request.get_json(silent=True) or {}

    try:
        for field in (
            "nom",
            "telephone",
            "specialite",
            "nom_entreprise",
            "adresse",
            "siret",
            "tva_number",
        ):
            if field in data and data[field] is not None:
                setattr(artisan, field, str(data[field]).strip())

        if "ville" in data and data["ville"] is not None:
            artisan.ville = str(data["ville"]).strip()
            artisan.latitude, artisan.longitude = geocode_ville(artisan.ville)

        if "rayon" in data and data["rayon"] is not None:
            try:
                artisan.rayon = max(1, min(int(data["rayon"]), 500))
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le rayon doit être un nombre entier."
                }), 400

        if "budget_minimum" in data and data["budget_minimum"] is not None:
            try:
                artisan.budget_minimum = int(data["budget_minimum"])
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le budget minimum doit être un nombre entier."
                }), 400

        if "departements" in data:
            artisan.departements = json.dumps(
                data["departements"] or [],
                ensure_ascii=False
            )

        if "agent_tone" in data and data["agent_tone"] is not None:
            artisan.agent_tone = str(data["agent_tone"]).strip()

        if "deepl_enabled" in data:
            artisan.deepl_enabled = bool(data["deepl_enabled"])

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        for field in (
            "notif_sms",
            "notif_whatsapp",
            "notif_email",
        ):
            if field in data:
                setattr(artisan, field, bool(data[field]))

        for field in (
            "horaires_debut",
            "horaires_fin",
        ):
            if field in data and data[field] is not None:
                setattr(artisan, field, str(data[field]).strip())

        if data.get("password"):
            password = str(data["password"])

            if len(password) < 6:
                return jsonify({
                    "error": "Le mot de passe doit contenir au moins 6 caractères."
                }), 400

            artisan.set_password(password)

        for field in (
            "country",
            "registration_type",
            "registration_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Tous les paramètres ont été enregistrés.",
            "artisan": artisan.to_dict(private=True),
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur sauvegarde paramètres artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible d'enregistrer les paramètres."
        }), 500


@app.route("/api/artisan/profile", methods=["PUT"])
@require_auth
def update_profile():
    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Non authentifié."}), 401

    data = request.get_json(silent=True) or {}

    try:
        for field in (
            "nom",
            "telephone",
            "specialite",
            "nom_entreprise",
            "adresse",
            "siret",
            "tva_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        if "ville" in data and data["ville"] is not None:
            artisan.ville = str(data["ville"]).strip()
            artisan.latitude, artisan.longitude = geocode_ville(
                artisan.ville
            )

        if "rayon" in data and data["rayon"] is not None:
            try:
                artisan.rayon = max(
                    1,
                    min(int(data["rayon"]), 500)
                )
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le rayon doit être un nombre entier."
                }), 400

        if "budget_minimum" in data and data["budget_minimum"] is not None:
            try:
                artisan.budget_minimum = int(
                    data["budget_minimum"]
                )
            except (TypeError, ValueError):
                return jsonify({
                    "error": "budget_minimum doit être un entier."
                }), 400

        if "departements" in data:
            artisan.departements = json.dumps(
                data["departements"] or [],
                ensure_ascii=False
            )

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        if "agent_tone" in data and data["agent_tone"] is not None:
            artisan.agent_tone = str(
                data["agent_tone"]
            ).strip()

        if "deepl_enabled" in data:
            artisan.deepl_enabled = bool(
                data["deepl_enabled"]
            )

        if data.get("password"):
            password = str(data["password"])

            if len(password) < 6:
                return jsonify({
                    "error": "Le mot de passe doit contenir au moins 6 caractères."
                }), 400

            artisan.set_password(password)

        for field in (
            "country",
            "registration_type",
            "registration_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        db.session.commit()

        return jsonify({
            "success": True,
            "artisan": artisan.to_dict(private=True)
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur mise à jour profil artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible de mettre à jour le profil."
        }), 500


@app.route("/api/artisan/notifications", methods=["PUT"])
@require_artisan
def update_notifications():
    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    data = request.get_json(silent=True) or {}

    try:
        for field in (
            "notif_sms",
            "notif_whatsapp",
            "notif_email",
            "deepl_enabled",
        ):
            if field in data:
                setattr(
                    artisan,
                    field,
                    bool(data[field])
                )

        for field in (
            "horaires_debut",
            "horaires_fin",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        db.session.commit()

        return jsonify({
            "success": True,
            "artisan": artisan.to_dict(private=True)
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur mise à jour notifications artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible de mettre à jour les notifications."
        }), 500

# ============================================================
# CLIENT — QUALIFICATION IA
# ============================================================
def _process_client_request(data):
    """Logique métier du traitement d'une demande client."""
    description = str(data.get("description", "")).strip()
    if not description:
        return jsonify({"error": "Veuillez décrire votre problème."}), 400

    historique = list(data.get("historique") or [])
    historique.append({"role": "user", "content": description})

    if not gemini_model:
        return jsonify({
            "response": "Bonjour ! Décrivez-moi votre problème et indiquez votre ville afin que je puisse organiser la mise en relation avec un artisan.",
            "qualification": {},
            "historique": historique,
            "lead_created": False,
        }), 503

    try:
        conversation = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}"
            for m in historique[-10:]
            if isinstance(m, dict)
        )
        full_prompt = f"{QUALIFICATION_PROMPT}\n\nConversation récente :\n{conversation}"
        response = gemini_model.generate_content(full_prompt)
        full_text = response.text.strip()
    except Exception as exc:
        logger.exception("Gemini erreur: %s", exc)
        return jsonify({
            "response": "Je rencontre momentanément un problème avec l'assistant. Réessayez dans quelques instants.",
            "qualification": {},
            "historique": historique,
            "lead_created": False,
        }), 503

    response_text, qualification = parse_ai_response(full_text)
    historique.append({"role": "assistant", "content": response_text})

    lead_id = None
    complete = qualification.get("qualification_complete") is True
    ville = str(qualification.get("localisation") or "").strip()

    if complete and ville:
        lat, lon = geocode_ville(ville)
        lead = Lead(
            client_id=data.get("_client_id"),
            client_nom=str(data.get("nom", "Anonyme")).strip() or "Anonyme",
            client_telephone=str(data.get("telephone", qualification.get("contact", ""))).strip(),
            client_ville=ville,
            description=str(qualification.get("description_qualifiee") or description).strip(),
            type_travaux=qualification.get("type_travaux", "autre"),
            urgence=qualification.get("urgence", "normale"),
            statut="disponible",
            latitude=lat,
            longitude=lon,
            surface_estimee=data.get("surface_estimee"),
            materiau_checklist=json.dumps(data.get("materiaux", []), ensure_ascii=False) if data.get("materiaux") else None,
            budget_estime=data.get("budget_estime"),
        )
        lead.set_historique(historique)
        try:
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id
        except Exception as exc:
            db.session.rollback()
            logger.exception("Erreur création lead: %s", exc)
            return jsonify({
                "response": response_text,
                "qualification": qualification,
                "historique": historique,
                "lead_created": False,
                "error": "La demande a été qualifiée mais le lead n'a pas pu être enregistré.",
            }), 500

        try:
            notify_artisans(lead)
        except Exception as exc:
            logger.exception("Erreur notifications lead %s: %s", lead.id, exc)

    return jsonify({
        "response": response_text,
        "qualification": qualification,
        "historique": historique,
        "lead_created": lead_id is not None,
        "lead_id": lead_id,
    })


@app.route("/api/client/request", methods=["POST"])
@limiter.limit("10 per hour")
def client_request():
    data = request.get_json(silent=True) or {}
    # Associe la demande au compte connecté si un JWT valide est fourni.
    # La valeur provient du JWT signé, jamais d'un client_id envoyé dans le JSON.
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            payload = jwt.decode(auth[7:].strip(), JWT_SECRET, algorithms=["HS256"])
            account_id = payload.get("sub")
            if account_id is not None:
                data["_client_id"] = int(account_id)
        except (jwt.InvalidTokenError, TypeError, ValueError):
            pass  # les demandes publiques restent possibles sans compte valide
    return _process_client_request(data)


@app.route("/api/client/leads", methods=["GET"])
@require_auth
def client_leads():
    """Retourne uniquement les demandes créées depuis le compte authentifié."""
    account = db.session.get(Artisan, request.artisan_id)
    if not account:
        return jsonify({"error": "Compte introuvable."}), 404
    leads = (Lead.query.filter_by(client_id=account.id)
             .order_by(Lead.date_creation.desc()).all())
    return jsonify({"leads": [lead.to_dict() for lead in leads], "total": len(leads)})

# ============================================================
# LEADS
# ============================================================
@app.route("/api/leads/available", methods=["GET"])
def leads_available():
    leads = Lead.query.filter_by(statut="disponible").order_by(Lead.date_creation.desc()).all()
    return jsonify({"leads": [lead.to_dict() for lead in leads], "total": len(leads)})


@app.route("/api/artisan/leads", methods=["GET"])
@require_artisan
def artisan_leads():
    artisan = db.session.get(Artisan, request.artisan_id)

    available_raw = Lead.query.filter_by(statut="disponible").order_by(Lead.date_creation.desc()).all()
    available = []
    for lead in available_raw:
        distance = None
        if artisan.latitude is not None and artisan.longitude is not None and lead.latitude is not None and lead.longitude is not None:
            distance = haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude)
            if distance > (artisan.rayon or 30):
                continue

        lead_dict = lead.to_dict()
        # Lead Lock : la distance est arrondie à 5 km près pour les leads
        # non achetés. Sans cet arrondi, un artisan peut trianguler la
        # position GPS exacte du client en modifiant plusieurs fois sa
        # propre ville (chaque modification redéclenche un géocodage et
        # renvoie une nouvelle distance au 0,1 km près).
        lead_dict["distance_km"] = (
            round(distance / 5) * 5 if distance is not None else None
        )
        available.append(lead_dict)

    purchased_all = (
        Lead.query
        .filter_by(artisan_id=artisan.id)
        .order_by(Lead.date_creation.desc())
        .all()
    )

    # Contrôle d'accès centralisé : ne renvoyer les coordonnées que pour
    # les leads effectivement payés. Un lead attribué sans statut "acheté"
    # est anormal : on le filtre et on le signale dans les logs.
    purchased = []
    for lead in purchased_all:
        if artisan_can_access_lead_contact(artisan, lead):
            purchased.append(lead)
            # Traçabilité : on note qu'un artisan a consulté les
            # coordonnées de ce lead.
            log_lead_access(artisan.id, lead.id)
        else:
            logger.warning(
                "Lead %s attribué à l'artisan %s mais filtré (statut=%s)",
                lead.id, artisan.id, lead.statut,
            )

    if purchased:
        try:
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning("Impossible d'enregistrer les logs d'accès : %s", exc)

    return jsonify({
        "success": True,
        "available": available,
        "purchased": [lead.to_dict(include_contact=True) for lead in purchased],
        "total_available": len(available),
        "total_purchased": len(purchased),
        "radius_km": artisan.rayon or 30,
        "price_eur": 10,
    })

# ============================================================
# CARTES
# ============================================================

@app.route("/api/artisan/purchases", methods=["GET"])
@require_artisan
def artisan_purchases():
    """Retourne l'historique d'achats de l'artisan : leads + abonnement Pro."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    purchased_all = (
        Lead.query
        .filter_by(artisan_id=artisan.id, statut="acheté")
        .order_by(Lead.date_creation.desc())
        .all()
    )
    purchased = [
        lead for lead in purchased_all
        if artisan_can_access_lead_contact(artisan, lead)
    ]

    # Traçabilité : on note chaque consultation de coordonnées
    # via cette route.
    for lead in purchased:
        log_lead_access(artisan.id, lead.id)

    if purchased:
        try:
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning("Impossible d'enregistrer les logs d'accès : %s", exc)

    subscription = {
        "active": bool(getattr(artisan, "subscription_active", False)),
        "plan": getattr(artisan, "plan", "standard"),
        "subscription_id": getattr(artisan, "stripe_subscription_id", None),
        "customer_id": getattr(artisan, "stripe_customer_id", None),
        "price_eur": 19,
        "interval": "month",
        "current_period_end": None,
        "cancel_at_period_end": False,
        "status": "inactive",
    }

    subscription_id = getattr(artisan, "stripe_subscription_id", None)
    if stripe.api_key and subscription_id:
        try:
            stripe_sub = stripe.Subscription.retrieve(subscription_id)
            period_end = stripe_sub.get("current_period_end")
            subscription.update({
                "active": stripe_sub.get("status") in ("active", "trialing"),
                "status": stripe_sub.get("status", "unknown"),
                "current_period_end": (
                    datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
                    if period_end else None
                ),
                "cancel_at_period_end": bool(stripe_sub.get("cancel_at_period_end", False)),
            })
        except Exception as exc:
            logger.warning("Impossible de récupérer l'abonnement Stripe %s: %s", subscription_id, exc)

    return jsonify({
        "success": True,
        "subscription": subscription,
        "leads": [lead.to_dict(include_contact=True) for lead in purchased],
        "total_leads": len(purchased),
    })

@app.route("/api/leads/map", methods=["GET"])
def leads_map():
    rayon = request.args.get("rayon", type=int)
    lat = request.args.get("lat", type=float)
    lon = request.args.get("lon", type=float)

    leads = Lead.query.filter_by(statut="disponible").all()
    if rayon is not None and lat is not None and lon is not None:
        leads = [
            lead for lead in leads
            if lead.latitude is not None and lead.longitude is not None
            and haversine(lat, lon, lead.latitude, lead.longitude) <= rayon
        ]

    zones = {}
    for lead in leads:
        ville = lead.client_ville or "Inconnu"
        if ville not in zones:
            lat_ville, lon_ville = lead.latitude, lead.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                "count": 0,
                "lat": lat_ville if lat_ville is not None else 46.6,
                "lon": lon_ville if lon_ville is not None else 2.5,
                "type_travaux": [],
            }
        zones[ville]["count"] += 1
        if lead.type_travaux not in zones[ville]["type_travaux"]:
            zones[ville]["type_travaux"].append(lead.type_travaux)

    return jsonify({"zones": zones, "total": sum(z["count"] for z in zones.values())})


@app.route("/api/artisans/map", methods=["GET"])
def artisans_map():
    artisans = Artisan.query.filter_by(role="artisan", confirmed=True).all()
    zones = {}

    for artisan in artisans:
        ville = artisan.ville or "Inconnu"
        if ville not in zones:
            lat_ville, lon_ville = artisan.latitude, artisan.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                "count": 0,
                "lat": lat_ville if lat_ville is not None else 46.6,
                "lon": lon_ville if lon_ville is not None else 2.5,
                "specialites": [],
            }
        zones[ville]["count"] += 1
        if artisan.specialite and artisan.specialite not in zones[ville]["specialites"]:
            zones[ville]["specialites"].append(artisan.specialite)

    return jsonify({"zones": zones, "total": sum(z["count"] for z in zones.values())})


@app.route("/api/map/stats", methods=["GET"])
def map_stats():
    return jsonify({
        "total_artisans": Artisan.query.filter_by(role="artisan", confirmed=True).count(),
        "total_leads": Lead.query.filter_by(statut="disponible").count(),
    })

# ============================================================
# AVIS
# ============================================================
@app.route("/api/avis", methods=["POST"])
@require_auth
def deposer_avis():
    data = request.get_json(silent=True) or {}
    artisan_id = data.get("artisan_id")
    lead_id = data.get("lead_id")
    commentaire = str(data.get("commentaire", "")).strip()
    client_nom = str(data.get("client_nom", "Anonyme")).strip() or "Anonyme"

    try:
        note = int(data.get("note"))
    except (TypeError, ValueError):
        return jsonify({"error": "La note doit être comprise entre 1 et 5."}), 400

    if not artisan_id:
        return jsonify({"error": "artisan_id est requis."}), 400
    if note < 1 or note > 5:
        return jsonify({"error": "La note doit être comprise entre 1 et 5."}), 400

    artisan = db.session.get(Artisan, artisan_id)
    if not artisan:
        return jsonify({"error": "Artisan introuvable."}), 404

    if lead_id:
        lead = db.session.get(Lead, lead_id)
        if not lead or lead.artisan_id != artisan.id:
            return jsonify({"error": "Lead invalide pour cet artisan."}), 400

    avis = Avis(
        artisan_id=artisan.id,
        lead_id=lead_id,
        client_nom=client_nom,
        note=note,
        commentaire=commentaire,
    )
    db.session.add(avis)
    db.session.commit()
    return jsonify({"success": True, "message": "Avis déposé avec succès.", "avis": avis.to_dict()}), 201


@app.route("/api/artisan/avis", methods=["GET"])
@require_artisan
def get_avis():
    avis_list = Avis.query.filter_by(artisan_id=request.artisan_id).order_by(Avis.date_creation.desc()).all()
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None
    return jsonify({"avis": [a.to_dict() for a in avis_list], "moyenne": moyenne, "total": len(avis_list)})


@app.route("/api/artisan/note/<int:artisan_id>", methods=["GET"])
def get_note_artisan(artisan_id):
    artisan = db.session.get(Artisan, artisan_id)
    if not artisan:
        return jsonify({"error": "Artisan introuvable."}), 404
    avis_list = Avis.query.filter_by(artisan_id=artisan_id).all()
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None
    return jsonify({"moyenne": moyenne, "total": len(avis_list)})

# ============================================================
# TAGS / STATUT / NOTES / TEMPS
# ============================================================
@app.route("/api/leads/<int:lead_id>/tag", methods=["POST"])
@require_artisan
def add_tag(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    tag = str(data.get("tag", "")).strip()
    if tag:
        tags = lead.get_tags()
        if tag not in tags:
            tags.append(tag)
            lead.set_tags(tags)
            db.session.commit()
    return jsonify({"success": True, "tags": lead.get_tags()})


@app.route("/api/leads/<int:lead_id>/statut", methods=["PUT"])
@require_artisan
def update_lead_statut(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    new_statut = str(data.get("statut_lead", "")).strip()
    allowed = {"nouveau", "contacté", "devis envoyé", "gagné", "perdu", "terminé"}
    if new_statut and new_statut not in allowed:
        return jsonify({"error": "Statut invalide."}), 400

    if new_statut:
        lead.statut_lead = new_statut
        db.session.commit()
        if new_statut == "terminé":
            artisan = db.session.get(Artisan, request.artisan_id)
            if artisan:
                send_avis_email(artisan, lead)
                if getattr(artisan, "notif_sms", True):
                    send_sms(artisan.telephone, f"📝 BâtiSwift: Pensez à demander un avis à {lead.client_nom} pour le chantier terminé.")

    return jsonify({"success": True, "statut_lead": lead.statut_lead})


@app.route("/api/leads/<int:lead_id>/note", methods=["POST"])
@require_artisan
def add_lead_note(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    note = str(data.get("note", "")).strip()
    if note:
        historique = lead.get_historique()
        historique.append({"role": "artisan", "content": note, "date": datetime.now(timezone.utc).isoformat()})
        lead.set_historique(historique)
        db.session.commit()
    return jsonify({"success": True})


@app.route("/api/leads/<int:lead_id>/temps", methods=["PUT"])
@require_artisan
def update_lead_temps(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    if data.get("temps_reel") is not None:
        try:
            temps = int(data["temps_reel"])
            if temps < 0:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"error": "temps_reel doit être un entier positif."}), 400
        lead.temps_reel = temps
        db.session.commit()
    return jsonify({"success": True, "temps_reel": lead.temps_reel})


@app.route("/api/leads/<int:lead_id>/avis", methods=["POST"])
@require_artisan
def request_avis(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    artisan = db.session.get(Artisan, request.artisan_id)
    send_avis_email(artisan, lead)
    if getattr(artisan, "notif_sms", True):
        send_sms(artisan.telephone, f"📝 BâtiSwift: Demande d'avis envoyée pour {lead.client_nom}.")
    return jsonify({"success": True, "message": "Demande d'avis envoyée."})

# ============================================================
# DEVIS PAR IA (GEMINI) — RÉSERVÉ PRO
# ============================================================
QUOTE_PROMPT = """Tu es l'assistant de rédaction de devis de BâtiSwift, pour un artisan du BTP.
À partir des informations qualifiées ci-dessous, rédige une ÉBAUCHE de devis clair et professionnel
en français, à destination du client final. Ne facture jamais un montant précis si le budget n'est
pas connu : indique alors une fourchette réaliste ou "à confirmer sur place".

Structure attendue (texte brut, pas de markdown) :
1. Objet des travaux
2. Description succincte de l'intervention prévue
3. Estimation de durée
4. Estimation budgétaire (fourchette si besoin)
5. Une phrase de politesse invitant le client à valider ou poser des questions

Informations sur la demande :
- Type de travaux : {type_travaux}
- Ville : {ville}
- Urgence : {urgence}
- Description : {description}
- Surface estimée : {surface}
- Budget estimé indiqué par le client : {budget}
- Durée estimée (minutes) : {duree}

Rédige uniquement le texte du devis, sans préambule ni signature d'IA."""


@app.route("/api/leads/<int:lead_id>/generate-quote", methods=["POST"])
@require_pro
def generate_quote(lead_id):
    """Génère une ébauche de devis via Gemini pour un lead déjà acheté par l'artisan Pro connecté."""
    artisan = db.session.get(Artisan, request.artisan_id)
    lead = db.session.get(Lead, lead_id)

    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if lead.artisan_id != artisan.id:
        return jsonify({"error": "Ce lead ne vous appartient pas."}), 403
    if not gemini_model:
        return jsonify({"error": "Le générateur de devis IA n'est pas configuré (GEMINI_API_KEY manquante)."}), 503

    prompt = QUOTE_PROMPT.format(
        type_travaux=lead.type_travaux or "non précisé",
        ville=lead.client_ville or "non précisée",
        urgence=lead.urgence or "normale",
        description=lead.description or "aucune description fournie",
        surface=lead.surface_estimee or "non précisée",
        budget=f"{lead.budget_estime} €" if lead.budget_estime else "non précisé",
        duree=lead.temps_estime or "non précisée",
    )

    try:
        response = gemini_model.generate_content(prompt)
        quote_draft = response.text.strip()
    except Exception as exc:
        logger.exception("Erreur génération devis Gemini pour lead %s: %s", lead_id, exc)
        return jsonify({"error": "Impossible de générer le devis pour le moment."}), 502

    return jsonify({"success": True, "lead_id": lead.id, "quote_draft": quote_draft})


@app.route("/api/leads/<int:lead_id>/send-quote", methods=["POST"])
@require_pro
def send_quote(lead_id):
    """Envoie le texte du devis au client par SMS/WhatsApp."""
    artisan = db.session.get(Artisan, request.artisan_id)
    lead = db.session.get(Lead, lead_id)

    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if lead.artisan_id != artisan.id:
        return jsonify({"error": "Ce lead ne vous appartient pas."}), 403

    data = request.get_json(silent=True) or {}
    quote_text = str(data.get("quote_text", "")).strip()
    if not quote_text:
        return jsonify({"error": "Le texte du devis est requis."}), 400
    if not lead.client_telephone:
        return jsonify({"error": "Aucun numéro de téléphone client enregistré pour ce lead."}), 400

    message = f"📄 Devis de {artisan.nom_entreprise or artisan.nom} — BâtiSwift\n\n{quote_text}"
    sent = send_whatsapp(lead.client_telephone, message)
    if not sent:
        sent = send_sms(lead.client_telephone, message)

    if not sent:
        return jsonify({"error": "Envoi du devis impossible (SMS/WhatsApp indisponible)."}), 502

    lead.devis_envoye_at = datetime.now(timezone.utc)
    lead.relance_client_envoyee = False
    historique = lead.get_historique()
    historique.append({
        "role": "system",
        "content": "devis_envoye",
        "date": lead.devis_envoye_at.isoformat(),
    })
    lead.set_historique(historique)

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur enregistrement envoi devis lead %s: %s", lead_id, exc)
        return jsonify({"error": "Le devis a été envoyé mais n'a pas pu être enregistré."}), 500

    return jsonify({"success": True, "message": "Devis envoyé au client.", "devis_envoye_at": lead.devis_envoye_at.isoformat()})

# ============================================================
# RAPPORT ROI MENSUEL — RÉSERVÉ PRO
# ============================================================
def build_roi_report(artisan, period_start, period_end):
    """Calcule les indicateurs ROI d'un artisan Pro sur une période donnée."""
    leads_periode = Lead.query.filter(
        Lead.artisan_id == artisan.id,
        Lead.date_creation >= period_start,
        Lead.date_creation < period_end,
    ).all()

    devis_envoyes = [
        lead for lead in leads_periode
        if lead.devis_envoye_at and period_start <= lead.devis_envoye_at.replace(
            tzinfo=lead.devis_envoye_at.tzinfo or timezone.utc
        ) < period_end
    ]

    ca_estime = sum((lead.budget_estime or 0) for lead in devis_envoyes)

    return {
        "periode_debut": period_start.isoformat(),
        "periode_fin": period_end.isoformat(),
        "appels_recuperes": len(leads_periode),
        "devis_generes": len(devis_envoyes),
        "chiffre_affaires_estime": ca_estime,
    }


@app.route("/api/artisan/roi", methods=["GET"])
@require_pro
def artisan_roi():
    """Rapport ROI à la demande pour le mois en cours."""
    artisan = db.session.get(Artisan, request.artisan_id)
    now = datetime.now(timezone.utc)
    period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    report = build_roi_report(artisan, period_start, now)
    return jsonify({"success": True, "roi": report})


def send_monthly_roi_reports():
    """Envoie par email le rapport ROI du mois écoulé à chaque artisan Pro actif."""
    with app.app_context():
        now = datetime.now(timezone.utc)
        this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_end = this_month_start
        last_month_start = (this_month_start - timedelta(days=1)).replace(day=1)

        pro_artisans = Artisan.query.filter_by(plan="pro", subscription_active=True).all()
        for artisan in pro_artisans:
            try:
                report = build_roi_report(artisan, last_month_start, last_month_end)
                html_content = f"""
                <h2>Votre rapport BâtiSwift — {last_month_start.strftime('%B %Y')}</h2>
                <ul>
                    <li>📞 Appels/leads récupérés : <strong>{report['appels_recuperes']}</strong></li>
                    <li>📄 Devis générés : <strong>{report['devis_generes']}</strong></li>
                    <li>💶 Chiffre d'affaires estimé : <strong>{report['chiffre_affaires_estime']} €</strong></li>
                </ul>
                <p><em>Chiffre d'affaires estimé à partir des budgets déclarés lors de la qualification, pas un montant facturé encaissé.</em></p>
                """
                send_brevo_email(artisan.email, "📊 Votre rapport ROI mensuel BâtiSwift", html_content)
                logger.info("Rapport ROI mensuel envoyé à %s", artisan.email)
            except Exception as exc:
                logger.exception("Erreur envoi rapport ROI pour artisan %s: %s", artisan.id, exc)


def check_monthly_roi_job():
    """Job planifié : n'envoie réellement les rapports que le 1er jour du mois."""
    if datetime.now(timezone.utc).day == 1:
        send_monthly_roi_reports()

# ============================================================
# FAQ
# ============================================================
FAQ_KNOWLEDGE = """
BâtiSwift est une plateforme qui met en relation des clients ayant des travaux et des artisans qualifiés.
Les artisans paient 10€ par lead (client intéressé). Les clients déposent leur demande gratuitement.
Les délais de réponse varient selon les artisans.
Pour tout problème technique, contactez support@batiswift.fr.
"""


@app.route("/api/faq", methods=["POST"])
@limiter.limit("30 per hour")
def faq():
    data = request.get_json(silent=True) or {}
    question = str(data.get("question", "")).strip()
    if not question:
        return jsonify({"error": "Question requise"}), 400
    if not gemini_model:
        return jsonify({"error": "Service FAQ indisponible"}), 503

    prompt = f"""Tu es l'assistant de BâtiSwift. Base-toi UNIQUEMENT sur la documentation suivante.
Si la documentation ne permet pas de répondre, dis clairement que l'information n'est pas disponible.
Documentation :
{FAQ_KNOWLEDGE}
Question : {question}
Réponse courte et utile :"""
    try:
        response = gemini_model.generate_content(prompt)
        return jsonify({"reponse": response.text.strip()})
    except Exception as exc:
        logger.error("FAQ Gemini error: %s", exc)
        return jsonify({"error": "Service FAQ indisponible"}), 503

# ============================================================
# STATS
# ============================================================
@app.route("/api/stats", methods=["GET"])
def stats():
    return jsonify({
        "leads_disponibles": Lead.query.filter_by(statut="disponible").count(),
        "artisans_inscrits": Artisan.query.filter_by(role="artisan").count(),
        "leads_total": Lead.query.count(),
        "leads_vendus": Lead.query.filter_by(statut="acheté").count(),
    })

# ============================================================
# STRIPE — ACHAT LEAD
# ============================================================
@app.route("/api/create-payment-intent", methods=["POST"])
@require_artisan
def create_payment_intent():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    data = request.get_json(silent=True) or {}
    try:
        lead_id = int(data.get("lead_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "lead_id invalide."}), 400

    lead = db.session.get(Lead, lead_id)
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if lead.statut != "disponible":
        return jsonify({"error": "Ce lead n'est plus disponible."}), 409

    if (
        artisan.latitude is not None
        and artisan.longitude is not None
        and lead.latitude is not None
        and lead.longitude is not None
    ):
        distance = haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude)
        if distance > (artisan.rayon or 30):
            return jsonify({"error": "Ce lead est hors de votre rayon."}), 403

    try:
        intent = stripe.PaymentIntent.create(
            amount=1000,
            currency="eur",
            metadata={"lead_id": str(lead.id), "artisan_id": str(artisan.id)},
            description=f"BâtiSwift — achat lead #{lead.id}",
        )
        return jsonify({
            "client_secret": intent.client_secret,
            "publishable_key": os.environ.get("STRIPE_PUBLISHABLE_KEY", ""),
        })
    except Exception as exc:
        logger.exception("Erreur Stripe PaymentIntent: %s", exc)
        return jsonify({"error": "Erreur lors de la création du paiement Stripe."}), 502

# ============================================================
# STRIPE — ABONNEMENT
# ============================================================
@app.route("/api/create-subscription", methods=["POST"])
@require_artisan
def create_subscription():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "eur",
                    "product_data": {
                        "name": "BâtiSwift Pro - Agent IA 24h/24",
                        "description": "Abonnement mensuel sans engagement.",
                    },
                    "recurring": {"interval": "month", "interval_count": 1},
                    "unit_amount": 1900,
                },
                "quantity": 1,
            }],
            mode="subscription",
            success_url=f"{FRONTEND_URL}/dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/tarifs.html",
            client_reference_id=str(artisan.id),
            metadata={"artisan_id": str(artisan.id)},
        )
        return jsonify({"checkout_url": session.url, "session_id": session.id})
    except Exception as exc:
        logger.exception("Erreur création abonnement Stripe: %s", exc)
        return jsonify({"error": "Erreur lors de la création de l'abonnement."}), 502

# ============================================================
# FACTURATION / PORTAIL STRIPE
# ============================================================
@app.route("/api/artisan/billing", methods=["GET"])
@require_artisan
def get_billing_info():
    artisan = db.session.get(Artisan, request.artisan_id)
    customer_id = getattr(artisan, "stripe_customer_id", None)
    if not customer_id:
        return jsonify({"card": None, "invoices": []})

    try:
        payment_methods = stripe.PaymentMethod.list(customer=customer_id, type="card", limit=1)
        card = None
        if payment_methods.data:
            pm = payment_methods.data[0]
            card = {
                "brand": pm.card.brand,
                "last4": pm.card.last4,
                "exp_month": pm.card.exp_month,
                "exp_year": pm.card.exp_year,
            }

        invoices = stripe.Invoice.list(customer=customer_id, limit=12, status="paid")
        invoice_list = []
        for invoice in invoices.auto_paging_iter():
            invoice_list.append({
                "id": invoice.id,
                "date": datetime.fromtimestamp(invoice.created, tz=timezone.utc).strftime("%d/%m/%Y"),
                "description": invoice.lines.data[0].description if invoice.lines.data else "Facture BâtiSwift",
                "amount_paid": invoice.amount_paid / 100,
                "currency": invoice.currency,
                "invoice_pdf": invoice.invoice_pdf,
            })
        return jsonify({"card": card, "invoices": invoice_list})
    except Exception as exc:
        logger.exception("Erreur facturation Stripe: %s", exc)
        return jsonify({"error": "Impossible de récupérer les informations de facturation."}), 502


@app.route("/api/artisan/portal", methods=["POST"])
@require_artisan
def stripe_portal():
    artisan = db.session.get(Artisan, request.artisan_id)
    customer_id = getattr(artisan, "stripe_customer_id", None)
    if not customer_id:
        return jsonify({"error": "Aucun abonnement Stripe associé à ce compte."}), 400

    try:
        session = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=f"{FRONTEND_URL}/parametres.html",
        )
        return jsonify({"portal_url": session.url})
    except Exception as exc:
        logger.exception("Erreur portail Stripe: %s", exc)
        return jsonify({"error": "Impossible d'ouvrir le portail Stripe."}), 502            

# ============================================================
# STRIPE CONNECT — ONBOARDING ARTISAN
# ============================================================
# Stripe Connect Express : l'artisan remplit un formulaire hébergé
# par Stripe (IBAN, identité, etc.). BâtiSwift ne stocke que
# l'identifiant de compte et le statut.
STRIPE_CONNECT_COUNTRY = os.environ.get("STRIPE_CONNECT_COUNTRY", "FR")


def _sign_refresh_token(artisan_id):
    """Signe un token HMAC pour l'URL de refresh.

    Stripe revient en GET sans header Authorization : on ne peut pas
    utiliser le JWT habituel. On signe donc un token court qui contient
    l'artisan_id et qu'on peut vérifier en retour.
    """
    msg = str(artisan_id).encode()
    sig = hmac.new(JWT_SECRET.encode(), msg, hashlib.sha256).hexdigest()
    return f"{artisan_id}.{sig}"


def _verify_refresh_token(token):
    """Vérifie un token de refresh. Retourne l'artisan_id ou None."""
    try:
        parts = (token or "").split(".")
        if len(parts) != 2:
            return None
        artisan_id_str, sig = parts
        expected = hmac.new(
            JWT_SECRET.encode(),
            artisan_id_str.encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        return int(artisan_id_str)
    except Exception:
        return None


def _create_express_account(artisan):
    """Crée un compte Stripe Connect Express (API v2) pour l'artisan."""
    account = stripe.v2.core.accounts.create({
        "contact_email": artisan.email,
        "display_name": artisan.nom,
        "identity": {
            "country": STRIPE_CONNECT_COUNTRY,
            "entity_type": "individual",
        },
        "dashboard": "express",
        "defaults": {
            "responsibilities": {
                "fees_collector": "application",
                "losses_collector": "application",
            }
        },
        "configuration": {
            "recipient": {
                "capabilities": {
                    "stripe_transfers": {"requested": True}
                }
            }
        },
        "metadata": {"artisan_id": str(artisan.id)},
    })
    artisan.stripe_account_id = account.id
    artisan.stripe_account_status = "pending"
    db.session.commit()
    return account


def _create_account_link(artisan):
    """Génère un lien d'onboarding Stripe (API v2) pour l'artisan."""
    refresh_token = _sign_refresh_token(artisan.id)
    link = stripe.v2.core.account_links.create({
        "account": artisan.stripe_account_id,
        "use_case": {
            "type": "account_onboarding",
            "account_onboarding": {
                "configurations": ["recipient"],
                "refresh_url": (
                    f"{BACKEND_URL}/api/artisan/stripe/connect/refresh"
                    f"?token={refresh_token}"
                ),
                "return_url": f"{FRONTEND_URL}/stripe.html?stripe=success",
            }
        }
    })
    return link.url


def _compute_stripe_status(account):
    """Calcule le statut BâtiSwift à partir de l'objet Stripe Account."""
    if not account.get("details_submitted"):
        return "pending"
    if account.get("charges_enabled") and account.get("payouts_enabled"):
        return "verified"
    if account.get("requirements", {}).get("disabled_reason"):
        return "restricted"
    return "pending"


@app.route("/api/artisan/stripe/connect", methods=["POST"])
@require_artisan
def stripe_connect():
    """Crée le compte Stripe Express de l'artisan (si pas déjà créé)
    et renvoie l'URL d'onboarding à ouvrir dans le navigateur."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    try:
        if not artisan.stripe_account_id:
            _create_express_account(artisan)

        url = _create_account_link(artisan)
        return jsonify({
            "success": True,
            "onboarding_url": url,
            "status": artisan.stripe_account_status or "pending",
        })
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe Connect artisan %s: %s", artisan.id, exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502
    except Exception as exc:
        logger.exception(
            "Erreur inattendue Stripe Connect artisan %s: %s",
            artisan.id, exc,
        )
        return jsonify({"error": "Impossible de créer le compte Stripe."}), 500


@app.route("/api/artisan/stripe/connect/refresh", methods=["GET"])
def stripe_connect_refresh():
    """Stripe redirige ici quand le lien d'onboarding a expiré.

    On régénère un lien et on redirige automatiquement l'artisan
    vers Stripe. Il ne voit rien, l'expérience est fluide.
    """
    token = request.args.get("token", "")
    artisan_id = _verify_refresh_token(token)
    if not artisan_id:
        return jsonify({"error": "Lien invalide."}), 400

    artisan = db.session.get(Artisan, artisan_id)
    if not artisan or not artisan.stripe_account_id:
        return jsonify({"error": "Compte introuvable."}), 404

    try:
        url = _create_account_link(artisan)
        return redirect(url)
    except Exception as exc:
        logger.exception(
            "Erreur régénération lien onboarding artisan %s: %s",
            artisan.id, exc,
        )
        return jsonify({"error": "Impossible de régénérer le lien."}), 502


@app.route("/api/artisan/stripe/status", methods=["GET"])
@require_artisan
def stripe_status():
    """Renvoie le statut Stripe Connect de l'artisan connecté (API v2)."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    if not artisan.stripe_account_id:
        return jsonify({
            "success": True,
            "status": "not_created",
            "account_id": None,
            "charges_enabled": False,
            "payouts_enabled": False,
            "details_submitted": False,
        })

    try:
        account = stripe.v2.core.accounts.retrieve(artisan.stripe_account_id)

        # En v2, le statut se lit via les configurations et les exigences
        recipient_config = account.get("configuration", {}).get("recipient", {})
        capabilities = recipient_config.get("capabilities", {})
        requirements = account.get("requirements", {})

        transfers_enabled = capabilities.get("stripe_transfers", {}).get("status") == "active"
        details_submitted = requirements.get("summary", {}).get("minimum_deadline", {}).get("status") == "passed"

        if transfers_enabled:
            status = "verified"
        elif details_submitted:
            status = "pending"
        elif requirements.get("disabled_reason"):
            status = "restricted"
        else:
            status = "pending"

        if artisan.stripe_account_status != status:
            artisan.stripe_account_status = status
            db.session.commit()

        return jsonify({
            "success": True,
            "status": status,
            "account_id": artisan.stripe_account_id,
            "charges_enabled": transfers_enabled,
            "payouts_enabled": transfers_enabled,
            "details_submitted": details_submitted,
        })
    except stripe.error.StripeError as exc:
        logger.warning("Impossible de récupérer le compte Stripe artisan %s: %s", artisan.id, exc)
        return jsonify({
            "success": True,
            "status": artisan.stripe_account_status or "not_created",
            "account_id": artisan.stripe_account_id,
        })
    except Exception as exc:
        logger.exception("Erreur inattendue stripe_status artisan %s: %s", artisan.id, exc)
        return jsonify({"error": "Erreur interne."}), 500

# ============================================================
# WEBHOOK STRIPE
# ============================================================
@app.route("/api/webhook/stripe", methods=["POST"])
def stripe_webhook():
    payload = request.data
    signature = request.headers.get("Stripe-Signature", "")
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

    # Sécurité : ne jamais accepter un webhook Stripe sans secret de signature,
    # quel que soit FLASK_ENV (Render ne définit pas toujours cette variable).
    if not webhook_secret:
        logger.critical(
            "STRIPE_WEBHOOK_SECRET manquant : webhook Stripe refusé par sécurité."
        )
        return jsonify({"error": "Configuration webhook Stripe indisponible."}), 500

    try:
        if not signature:
            logger.warning("Webhook Stripe reçu sans en-tête Stripe-Signature.")
            return jsonify({"error": "Signature Stripe manquante."}), 400
        event = stripe.Webhook.construct_event(payload, signature, webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError) as exc:
        logger.warning("Signature ou payload webhook Stripe invalide : %s", exc)
        return jsonify({"error": "Webhook Stripe invalide."}), 400
    except Exception:
        logger.exception("Erreur inattendue lors de la validation du webhook Stripe.")
        return jsonify({"error": "Impossible de valider le webhook Stripe."}), 400

    event_type = event["type"]
    obj = event["data"]["object"]

    try:
        if event_type == "payment_intent.succeeded":
            intent = obj
            metadata = intent.get("metadata", {})
            lead_id = metadata.get("lead_id")
            artisan_id = metadata.get("artisan_id")

            if lead_id and artisan_id:
                lead_id_int = int(lead_id)
                artisan_id_int = int(artisan_id)

                # 1. Si ce paiement a déjà été traité (retry Stripe), on ignore.
                deja_traite = Lead.query.filter_by(
                    stripe_payment_id=intent["id"]
                ).first()
                if deja_traite:
                    logger.info(
                        "Webhook %s déjà traité (lead %s). Ignoré.",
                        intent["id"], deja_traite.id,
                    )
                    return jsonify({"received": True})

                # 2. Transition ATOMIQUE : un seul artisan peut gagner.
                result = (
                    Lead.query
                    .filter_by(id=lead_id_int, statut="disponible")
                    .update({
                        "statut": "acheté",
                        "artisan_id": artisan_id_int,
                        "stripe_payment_id": intent["id"],
                    })
                )
                db.session.commit()

                # 3. Si result == 0, un autre artisan a gagné la course.
                if result == 0:
                    logger.error(
                        "Course perdue sur lead %s. Paiement %s (artisan %s) "
                        "à rembourser d'urgence.",
                        lead_id_int, intent["id"], artisan_id_int,
                    )
                    return jsonify({"received": True})

                # 4. On est le gagnant : notifications.
                lead = db.session.get(Lead, lead_id_int)
                artisan = db.session.get(Artisan, artisan_id_int)

                if not lead or not artisan:
                    logger.error(
                        "Lead %s ou artisan %s introuvable après attribution.",
                        lead_id_int, artisan_id_int,
                    )
                    return jsonify({"received": True})

                # Traçabilité : on note l'achat comme un accès aux
                # coordonnées du lead (Option C : consultation + achat).
                try:
                    log_lead_access(artisan_id_int, lead_id_int)
                    db.session.commit()
                except Exception as exc:
                    db.session.rollback()
                    logger.warning(
                        "Impossible de tracer l'achat artisan=%s lead=%s : %s",
                        artisan_id_int, lead_id_int, exc,
                    )

                message = (
                    f"✅ *BâtiSwift* — Lead acheté !\n\n"
                    f"👤 Client : {lead.client_nom}\n"
                    f"📞 Tél : {lead.client_telephone}\n"
                    f"📍 Ville : {lead.client_ville}\n"
                    f"🔧 Travaux : {lead.type_travaux}\n"
                    f"📝 {(lead.description or '')[:200]}"
                )
                if getattr(artisan, "notif_whatsapp", True):
                    send_whatsapp(artisan.telephone, message)
                send_lead_purchased_email(artisan, lead)
                if getattr(artisan, "notif_sms", True):
                    send_sms(artisan.telephone, f"✅ BâtiSwift: Lead acheté ! Client: {lead.client_nom} - {lead.client_telephone}")

        elif event_type == "checkout.session.completed":
            session = obj
            metadata = session.get("metadata", {})

            # ─── Cas A : Souscription aux modules BâtiSwift AI ─────────
            # Toute session explicitement marquée ai_module reste dans cette
            # branche, même si ses métadonnées sont incomplètes : elle ne doit
            # jamais être interprétée comme un abonnement marketplace.
            if metadata.get("type") == "ai_module":
                artisan_id = (
                    metadata.get("artisan_id")
                    or session.get("client_reference_id")
                )

                # Format multi (module_ids JSON) ou legacy (module_id)
                module_ids = []
                raw_ids = metadata.get("module_ids")
                if raw_ids:
                    try:
                        parsed = json.loads(raw_ids)
                        if isinstance(parsed, list):
                            module_ids = [str(m) for m in parsed if m]
                    except (json.JSONDecodeError, TypeError):
                        logger.warning(
                            "metadata.module_ids illisible (session=%s) : %r",
                            session.get("id"), raw_ids,
                        )
                if not module_ids and metadata.get("module_id"):
                    module_ids = [metadata["module_id"]]

                allowed_modules = {
                    "qualification", "chantier", "achats",
                    "travaux_sup", "coordination",
                }
                module_ids = [m for m in module_ids if m in allowed_modules]

                if not module_ids or not artisan_id:
                    logger.error(
                        "Session Checkout ai_module malformée "
                        "(session=%s, module_ids=%r, artisan_id_present=%s).",
                        session.get("id"), module_ids, bool(artisan_id),
                    )
                    # Accuser réception pour éviter une boucle de retries,
                    # mais ne rien activer et surtout ne pas tomber dans le
                    # traitement des abonnements marketplace ci-dessous.
                    return jsonify({"received": True})

                # Une session « terminée » n'est pas forcément payée : on
                # n'active les modules que si Stripe confirme l'encaissement.
                if session.get("payment_status") not in (
                    "paid", "no_payment_required"
                ):
                    logger.warning(
                        "Session Checkout ai_module %s terminée sans "
                        "paiement confirmé (payment_status=%r) : "
                        "activation différée.",
                        session.get("id"), session.get("payment_status"),
                    )
                    return jsonify({"received": True})

                try:
                    artisan_id_int = int(artisan_id)
                    activated = []
                    for module_id in module_ids:
                        sub = ArtisanAISubscription.query.filter_by(
                            artisan_id=artisan_id_int,
                            module_id=module_id,
                        ).first()
                        if not sub:
                            sub = ArtisanAISubscription(
                                artisan_id=artisan_id_int,
                                module_id=module_id,
                            )
                            db.session.add(sub)
                        sub.status = "active"
                        sub.stripe_subscription_id = session.get("subscription")
                        sub.stripe_customer_id = session.get("customer")
                        sub.date_debut = datetime.utcnow()
                        # Réabonnement après résiliation : sans cette remise à
                        # zéro, l'ancienne date_fin (passée) bloquait l'accès
                        # malgré status='active'.
                        sub.date_fin = None
                        sub.auto_renew = True
                        activated.append(module_id)
                    db.session.commit()
                    logger.info(
                        "Modules IA activés avec succès : %s (artisan_id=%s)",
                        activated, artisan_id_int,
                    )
                except Exception as exc:
                    db.session.rollback()
                    logger.exception(
                        "Erreur enregistrement souscriptions IA artisan=%s: %s",
                        artisan_id, exc,
                    )
                    return jsonify({
                        "error": "Erreur lors de l'activation des modules IA."
                    }), 500

                return jsonify({"received": True})

            # ─── Cas B : Abonnement BâtiSwift Pro marketplace classique ─
            artisan_id = metadata.get("artisan_id") or session.get("client_reference_id")
            if artisan_id:
                artisan = db.session.get(Artisan, int(artisan_id))
                if artisan:
                    artisan.plan = "pro"
                    artisan.subscription_active = True
                    artisan.stripe_subscription_id = session.get("subscription")
                    artisan.stripe_customer_id = session.get("customer")
                    db.session.commit()

                    welcome_msg = "🎉 *Bienvenue chez BâtiSwift Pro !*\n\nVotre Agent IA est maintenant activé."
                    if getattr(artisan, "notif_whatsapp", True):
                        send_whatsapp(artisan.telephone, welcome_msg)
                    if getattr(artisan, "notif_sms", True):
                        send_sms(artisan.telephone, "🎉 BâtiSwift Pro activé ! Bienvenue parmi nous.")

        elif event_type in ("customer.subscription.deleted", "customer.subscription.paused"):
            subscription = obj
            sub_id = subscription.get("id")

            # 1. Vérification si abonnement de modules IA.
            #    Un abonnement multi-lignes Stripe partage le même
            #    stripe_subscription_id : on doit donc mettre à jour
            #    TOUTES les lignes correspondantes, pas seulement la
            #    première (bug latent corrigé ici).
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                for ai_sub in ai_subs:
                    ai_sub.status = "canceled"
                    if not ai_sub.date_fin:
                        ai_sub.date_fin = datetime.utcnow()
                db.session.commit()
                logger.info(
                    "Modules IA résiliés : %s (artisan_id=%s)",
                    [s.module_id for s in ai_subs],
                    ai_subs[0].artisan_id,
                )
                return jsonify({"received": True})

            # Abonnement IA introuvable en base : ne surtout pas rétrograder
            # le plan marketplace.
            if (subscription.get("metadata") or {}).get("type") == "ai_module":
                logger.warning(
                    "Abonnement IA %s supprimé côté Stripe mais absent de la base.",
                    sub_id,
                )
                return jsonify({"received": True})

            # 2. Sinon, abonnement marketplace legacy.
            customer_id = subscription.get("customer")
            artisan = Artisan.query.filter_by(stripe_customer_id=customer_id).first()
            if artisan:
                artisan.subscription_active = False
                artisan.plan = "free"
                db.session.commit()

        elif event_type == "customer.subscription.updated":
            sub_id = obj.get("id")
            # Un abonnement multi-lignes partage le même sub_id :
            # on synchronise toutes les lignes IA associées.
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                status_map = {
                    "active": "active", "trialing": "active",
                    "past_due": "past_due", "unpaid": "unpaid",
                    "canceled": "canceled", "incomplete_expired": "canceled",
                }
                new_status = status_map.get(obj.get("status"))
                if new_status:
                    for ai_sub in ai_subs:
                        ai_sub.status = new_status
                        if new_status == "active":
                            ai_sub.date_fin = None
                        elif new_status == "canceled" and not ai_sub.date_fin:
                            ai_sub.date_fin = datetime.utcnow()
                        ai_sub.auto_renew = not bool(obj.get("cancel_at_period_end"))
                    db.session.commit()
                    logger.info(
                        "Abonnement IA multi-modules synchronisé "
                        "(stripe=%s, artisan_id=%s, modules=%s)",
                        obj.get("status"),
                        ai_subs[0].artisan_id,
                        [s.module_id for s in ai_subs],
                    )

        elif event_type == "invoice.payment_failed":
            invoice = obj
            sub_id = invoice.get("subscription")

            # Multi-lignes IA : on passe toutes les lignes en past_due.
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                for ai_sub in ai_subs:
                    ai_sub.status = "past_due"
                db.session.commit()
                logger.warning(
                    "Paiement échoué sur %d module(s) IA (sub=%s)",
                    len(ai_subs), sub_id,
                )
                return jsonify({"received": True})

            customer_id = invoice.get("customer")
            artisan = Artisan.query.filter_by(stripe_customer_id=customer_id).first()
            if artisan:
                artisan.subscription_active = False
                db.session.commit()

        elif event_type == "invoice.payment_succeeded":
            invoice = obj
            sub_id = invoice.get("subscription")
            if sub_id:
                # Multi-lignes IA : on remet toutes les lignes en active.
                ai_subs = ArtisanAISubscription.query.filter_by(
                    stripe_subscription_id=sub_id
                ).all()
                for ai_sub in ai_subs:
                    ai_sub.status = "active"
                    ai_sub.date_fin = None
                if ai_subs:
                    db.session.commit()
                    logger.info(
                        "Renouvellement réussi sur %d module(s) IA "
                        "(sub=%s, artisan_id=%s)",
                        len(ai_subs), sub_id, ai_subs[0].artisan_id,
                    )

    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur traitement webhook Stripe %s: %s", event_type, exc)
        return jsonify({"error": "Erreur interne webhook."}), 500

    return jsonify({"received": True})

# ============================================================
# INFOBIP WEBHOOK
# ============================================================
@app.route("/api/webhook/infobip", methods=["POST"])
def infobip_webhook():
    data = request.get_json(silent=True) or {}
    results = data.get("results", [])

    try:
        for result in results:
            from_num = result.get("from", "")
            text = result.get("message", {}).get("text", "")
            if not from_num or not text:
                continue

            response_data, status_code = _process_client_request({
                "description": text,
                "telephone": from_num,
            })
            response_json = response_data.get_json() or {}
            ai_response = response_json.get("response", "Votre demande a été reçue.")
            send_whatsapp(from_num, ai_response)
    except Exception as exc:
        logger.exception("Infobip webhook error: %s", exc)

    return jsonify({"status": "ok"})

# ============================================================
# APPELS MANQUÉS — AGENT DE RÉPONSE AUTOMATIQUE (RÉSERVÉ PRO)
# ============================================================
MISSED_CALL_KEYWORDS = ("MISS", "NO_ANSWER", "NOANSWER", "UNANSWERED", "CANCEL")


@app.route("/api/webhook/infobip/missed-call", methods=["POST"])
def infobip_missed_call_webhook():
    data = request.get_json(silent=True) or {}
    events = data.get("results") or data.get("calls") or [data]

    for event in events:
        if not isinstance(event, dict):
            continue

        caller = event.get("from") or event.get("callerNumber") or event.get("caller")
        callee = event.get("to") or event.get("calledNumber") or event.get("callee")
        status = str(
            event.get("state") or event.get("status") or event.get("callStatus") or ""
        ).upper()

        if not caller or not callee:
            continue
        if status and not any(keyword in status for keyword in MISSED_CALL_KEYWORDS):
            continue

        callee_digits = "".join(ch for ch in str(callee) if ch.isdigit())
        artisan = Artisan.query.filter_by(telephone=callee).first()
        if not artisan and callee_digits:
            artisan = Artisan.query.filter(Artisan.telephone.like(f"%{callee_digits[-9:]}")).first()

        if not artisan:
            logger.info("Appel manqué reçu pour un numéro non reconnu: %s", callee)
            continue
        if getattr(artisan, "plan", "free") != "pro" or not getattr(artisan, "subscription_active", False):
            logger.info("Appel manqué pour %s ignoré (pas abonné Pro).", artisan.email)
            continue

        try:
            message = (
                f"Bonjour, vous avez essayé de joindre {artisan.nom_entreprise or artisan.nom} via BâtiSwift. "
                "Pouvez-vous nous décrire vos travaux et votre ville ? Nous revenons vers vous immédiatement."
            )
            if not send_whatsapp(caller, message):
                send_sms(caller, message)
            logger.info("Agent appel manqué déclenché pour artisan %s, appelant %s", artisan.id, caller)
        except Exception as exc:
            logger.exception("Erreur agent appel manqué (artisan %s): %s", artisan.id, exc)

    return jsonify({"status": "ok"})

# ============================================================
# DEEPL — PRO
# ============================================================
@app.route("/api/translate", methods=["POST"])
@require_pro
def translate():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    target_lang = str(data.get("target_lang", "FR")).upper()
    source_lang = data.get("source_lang")
    if not text:
        return jsonify({"error": "Texte requis"}), 400

    return jsonify({"translated_text": translate_text(text, target_lang, source_lang)})

# ============================================================
# ADMIN — PROTECTION PAR TOKEN SECRET
# ============================================================
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "")


def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not ADMIN_SECRET:
            logger.error("ADMIN_SECRET non configuré : route admin bloquée.")
            return jsonify({"error": "Administration non configurée."}), 503

        provided = request.headers.get("X-Admin-Secret", "")
        if not secrets.compare_digest(provided, ADMIN_SECRET):
            return jsonify({"error": "Accès administrateur refusé."}), 403
        return f(*args, **kwargs)
    return decorated


@app.route("/api/admin/leads", methods=["GET"])
@require_admin
def admin_leads():
    leads = Lead.query.order_by(Lead.date_creation.desc()).all()
    return jsonify([lead.to_dict(include_contact=True) for lead in leads])


@app.route("/api/admin/artisans", methods=["GET"])
@require_admin
def admin_artisans():
    return jsonify([artisan.to_dict(private=True) for artisan in Artisan.query.all()])


@app.route("/api/admin/stats", methods=["GET"])
@require_admin
def admin_stats():
    return jsonify({
        "total_artisans": Artisan.query.filter_by(role="artisan").count(),
        "total_leads": Lead.query.count(),
        "leads_disponibles": Lead.query.filter_by(statut="disponible").count(),
        "leads_vendus": Lead.query.filter_by(statut="acheté").count(),
    })


def _safe_int_env(key, default):
    val = os.environ.get(key, "").strip()
    return int(val) if val.isdigit() else default

ARTISAN_LIMIT = _safe_int_env("ARTISAN_LIMIT", 500)
DB_SIZE_LIMIT_MB = _safe_int_env("DB_SIZE_LIMIT_MB", 1024)
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")


def get_database_size_mb():
    """Taille réelle de la base PostgreSQL, indépendamment du plan Render."""
    try:
        result = db.session.execute(db.text("SELECT pg_database_size(current_database())")).scalar()
        return round(result / (1024 * 1024), 2) if result else None
    except Exception as exc:
        logger.info("Taille DB non disponible (probablement SQLite en local): %s", exc)
        return None


def get_render_service_info():
    """Best-effort : infos sur le service Render."""
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"configured": False}
    try:
        response = requests.get(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}",
            headers={"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"},
            timeout=8,
        )
        response.raise_for_status()
        data = response.json()
        return {
            "configured": True,
            "plan": data.get("serviceDetails", {}).get("plan") or data.get("plan"),
            "status": data.get("suspended") or data.get("status") or "unknown",
        }
    except Exception as exc:
        logger.warning("Impossible de récupérer les infos Render: %s", exc)
        return {"configured": True, "error": "Requête API Render échouée."}


# ============================================================
# ADMIN — STRIPE FINANCE (performances BâtiSwift)
# ============================================================

@app.route("/api/admin/stripe/overview", methods=["GET"])
@require_admin
def admin_stripe_overview():
    """KPI financiers du compte Stripe BâtiSwift."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        # Solde disponible
        balance = stripe.Balance.retrieve()
        available_cents = sum(
            b["amount"] for b in balance.get("available", []) if b["currency"] == "eur"
        )
        pending_cents = sum(
            b["amount"] for b in balance.get("pending", []) if b["currency"] == "eur"
        )

        # Paiements des 30 derniers jours
        now_ts = int(datetime.now(timezone.utc).timestamp())
        thirty_days_ago = now_ts - (30 * 86400)

        pi_30d = stripe.PaymentIntent.list(created={"gte": thirty_days_ago}, limit=100)
        ca_30d = 0
        daily = {}
        for pi in pi_30d.auto_paging_iter():
            if pi.status != "succeeded":
                continue
            ca_30d += pi.amount
            day = datetime.fromtimestamp(pi.created, tz=timezone.utc).strftime("%Y-%m-%d")
            daily[day] = daily.get(day, 0) + pi.amount

        # Paiements totaux (limité aux 500 plus récents pour perf)
        pi_all = stripe.PaymentIntent.list(limit=100)
        ca_total = 0
        nb_transactions = 0
        for pi in pi_all.auto_paging_iter():
            if pi.status != "succeeded":
                continue
            ca_total += pi.amount
            nb_transactions += 1
            if nb_transactions >= 500:
                break

        # Abonnements actifs → MRR
        subs = stripe.Subscription.list(status="active", limit=100)
        mrr_cents = 0
        nb_subs = 0
        for sub in subs.auto_paging_iter():
            nb_subs += 1
            for item in sub.get("items", {}).get("data", []):
                price = item.get("price", {})
                amount = price.get("unit_amount") or 0
                rec = price.get("recurring")
                if rec:
                    if rec.get("interval") == "month":
                        mrr_cents += amount
                    elif rec.get("interval") == "year":
                        mrr_cents += int(amount / 12)

        return jsonify({
            "success": True,
            "balance": {
                "available_eur": round(available_cents / 100, 2),
                "pending_eur": round(pending_cents / 100, 2),
            },
            "revenue": {
                "ca_total_eur": round(ca_total / 100, 2),
                "ca_30d_eur": round(ca_30d / 100, 2),
                "mrr_eur": round(mrr_cents / 100, 2),
                "nb_transactions": nb_transactions,
                "nb_subscriptions_actives": nb_subs,
            },
            "daily_30d": [
                {"date": d, "amount_eur": round(v / 100, 2)}
                for d, v in sorted(daily.items())
            ],
            "mode": "test" if stripe.api_key.startswith("sk_test_") else "live",
        })

    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe overview: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502


@app.route("/api/admin/stripe/payments", methods=["GET"])
@require_admin
def admin_stripe_payments():
    """Derniers paiements Stripe."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        limit = request.args.get("limit", type=int, default=20)
        limit = max(1, min(limit, 100))

        pis = stripe.PaymentIntent.list(limit=limit)
        items = []
        for pi in pis.auto_paging_iter():
            items.append({
                "id": pi.id,
                "amount_eur": round(pi.amount / 100, 2),
                "currency": pi.currency,
                "status": pi.status,
                "description": pi.description or "",
                "created": datetime.fromtimestamp(pi.created, tz=timezone.utc).isoformat(),
                "metadata": dict(pi.metadata) if pi.get("metadata") else {},
            })
            if len(items) >= limit:
                break

        return jsonify({"success": True, "payments": items})
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe payments: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502


@app.route("/api/admin/stripe/subscriptions", methods=["GET"])
@require_admin
def admin_stripe_subscriptions():
    """Abonnements Pro (actifs et récents)."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        subs = stripe.Subscription.list(status="all", limit=50)
        items = []
        for sub in subs.auto_paging_iter():
            try:
                amount_cents = sub["items"]["data"][0]["price"]["unit_amount"] or 0
            except (KeyError, IndexError, TypeError):
                amount_cents = 0

            items.append({
                "id": sub.id,
                "status": sub.status,
                "customer": sub.get("customer"),
                "amount_eur": round(amount_cents / 100, 2),
                "created": datetime.fromtimestamp(sub.created, tz=timezone.utc).isoformat(),
                "current_period_end": (
                    datetime.fromtimestamp(sub.current_period_end, tz=timezone.utc).isoformat()
                    if sub.get("current_period_end") else None
                ),
                "cancel_at_period_end": sub.get("cancel_at_period_end", False),
            })
            if len(items) >= 50:
                break

        return jsonify({"success": True, "subscriptions": items})
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe subscriptions: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502

# ============================================================
# MOT DE PASSE
# ============================================================

@app.route("/api/forgot-password", methods=["POST"])
def forgot_password():
    """Demande de réinitialisation du mot de passe."""
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()

    if not email:
        return jsonify({"error": "Email requis."}), 400

    generic_response = {
        "success": True,
        "message": "Si cet email existe, un lien de réinitialisation a été envoyé.",
    }

    try:
        artisan = Artisan.query.filter_by(email=email).first()
    except Exception:
        logger.exception("RESET PASSWORD — erreur recherche BDD")
        return jsonify(generic_response)

    if not artisan:
        logger.info(
            "RESET PASSWORD — aucun compte trouvé pour %s",
            email
        )
        return jsonify(generic_response)

    try:
        artisan.reset_token = generate_reset_token()
        artisan.reset_token_expiry = (
            datetime.utcnow() + timedelta(minutes=15)
        )
        db.session.commit()

        logger.info(
            "RESET PASSWORD — token enregistré pour %s",
            artisan.email
        )

    except Exception:
        db.session.rollback()
        logger.exception(
            "RESET PASSWORD — erreur sauvegarde token"
        )
        return jsonify(generic_response)

    reset_link = (
        f"{FRONTEND_URL}/reset-password.html"
        f"?token={artisan.reset_token}"
    )

    html_content = f"""
    <!DOCTYPE html>
    <html lang="fr">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1.0">
    </head>

    <body style="
        margin:0;
        padding:40px 20px;
        background:#F5F0EB;
        font-family:Arial,sans-serif;
        color:#2B2B2B;
    ">

        <div style="
            max-width:520px;
            margin:0 auto;
            background:#ffffff;
            border-radius:22px;
            padding:40px 30px;
        ">

            <h1 style="margin-top:0;">
                🔐 Réinitialisation de votre mot de passe
            </h1>

            <p>
                Vous avez demandé à réinitialiser votre mot de passe
                BâtiSwift.
            </p>

            <p>
                Cliquez sur le bouton ci-dessous pour choisir
                un nouveau mot de passe.
            </p>

            <p style="text-align:center;margin:32px 0;">
                <a href="{reset_link}"
                   style="
                       display:inline-block;
                       background:#2B2B2B;
                       color:#ffffff;
                       padding:14px 28px;
                       border-radius:50px;
                       text-decoration:none;
                       font-weight:bold;
                   ">
                    Réinitialiser mon mot de passe
                </a>
            </p>

            <p>
                ⏱️ Ce lien est valable pendant <strong>15 minutes</strong>.
            </p>

            <p style="
                font-size:13px;
                color:#8B8B8B;
            ">
                Si vous n'êtes pas à l'origine de cette demande,
                ignorez simplement cet email.
            </p>

        </div>

    </body>
    </html>
    """

    try:
        email_sent = send_brevo_email(
            artisan.email,
            "🔐 Réinitialisation de votre mot de passe – BâtiSwift",
            html_content,
        )

        logger.info(
            "RESET PASSWORD — Brevo email_sent=%s destinataire=%s",
            email_sent,
            artisan.email
        )

    except Exception:
        logger.exception(
            "RESET PASSWORD — exception pendant l'envoi Brevo"
        )
        email_sent = False

    return jsonify(generic_response)


@app.route("/api/reset-password", methods=["POST"])
def reset_password():
    """Réinitialise réellement le mot de passe à partir du token."""
    data = request.get_json(silent=True) or {}

    token = str(data.get("token", "")).strip()
    new_password = str(data.get("password", ""))

    if not token or not new_password:
        return jsonify({
            "error": "Token et mot de passe requis."
        }), 400

    if len(new_password) < 6:
        return jsonify({
            "error": "Le mot de passe doit contenir au moins 6 caractères."
        }), 400

    artisan = Artisan.query.filter_by(
        reset_token=token
    ).first()

    if not artisan:
        return jsonify({
            "error": "Token invalide ou expiré."
        }), 400

    expiry = artisan.reset_token_expiry

    if not expiry:
        return jsonify({
            "error": "Token invalide ou expiré."
        }), 400

    if expiry < datetime.utcnow():
        return jsonify({
            "error": "Le lien de réinitialisation a expiré (15 minutes)."
        }), 400

    try:
        artisan.set_password(new_password)
        artisan.reset_token = None
        artisan.reset_token_expiry = None
        db.session.commit()

    except Exception:
        db.session.rollback()
        logger.exception(
            "RESET PASSWORD — erreur modification mot de passe"
        )
        return jsonify({
            "error": "Impossible de réinitialiser le mot de passe."
        }), 500

    try:
        send_brevo_email(
            artisan.email,
            "✅ Mot de passe modifié – BâtiSwift",
            """
            <p>Votre mot de passe BâtiSwift a été modifié avec succès.</p>
            <p>
                Si vous n'êtes pas à l'origine de cette modification,
                contactez-nous immédiatement.
            </p>
            """,
        )
    except Exception:
        logger.exception(
            "RESET PASSWORD — erreur email confirmation"
        )

    return jsonify({
        "success": True,
        "message": "Votre mot de passe a été réinitialisé."
    })

# ============================================================
# RELANCES
# ============================================================
def check_relances():
    """Exécuté dans un contexte Flask pour que SQLAlchemy ait accès à l'application."""
    logger.info("Vérification des relances...")

    with app.app_context():
        leads = Lead.query.filter_by(statut="acheté").all()
        now = datetime.now(timezone.utc)

        for lead in leads:
            if not lead.devis_envoye_at or lead.relance_client_envoyee:
                continue
            if lead.statut_lead in ("signe", "perdu"):
                continue

            devis_date = lead.devis_envoye_at
            if devis_date.tzinfo is None:
                devis_date = devis_date.replace(tzinfo=timezone.utc)

            hours_since = (now - devis_date).total_seconds() / 3600
            if hours_since < 48:
                continue

            artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
            if not artisan or getattr(artisan, "plan", "free") != "pro" or not getattr(artisan, "subscription_active", False):
                continue
            if not lead.client_telephone:
                continue

            try:
                message = (
                    f"Bonjour, concernant le devis envoyé par {artisan.nom_entreprise or artisan.nom} pour vos travaux "
                    f"({lead.type_travaux}), avez-vous des questions ou souhaitez-vous valider ? "
                    "N'hésitez pas à nous répondre."
                )
                sent = send_whatsapp(lead.client_telephone, message) or send_sms(lead.client_telephone, message)
                if sent:
                    lead.relance_client_envoyee = True
                    db.session.commit()
                    logger.info("Relance client 48h envoyée pour lead %s", lead.id)
            except Exception as exc:
                db.session.rollback()
                logger.exception("Erreur relance client 48h pour lead %s: %s", lead.id, exc)

        for lead in leads:
            if not lead.date_creation:
                continue

            creation = lead.date_creation
            if creation.tzinfo is None:
                creation = creation.replace(tzinfo=timezone.utc)

            days_since = (now - creation).days
            tags = lead.get_tags() or []

            if days_since >= 4 and "relance_4j" not in tags:
                artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
                if artisan:
                    send_relance_email(artisan, lead, "devis envoyé", 4)
                    if getattr(artisan, "notif_sms", True):
                        send_sms(artisan.telephone, f"📧 BâtiSwift: Pensez à relancer votre client {lead.client_nom} pour le devis envoyé il y a 4 jours.")
                    tags.append("relance_4j")
                    lead.set_tags(tags)
                    db.session.commit()
                    logger.info("Relance J+4 envoyée pour lead %s", lead.id)

            elif days_since >= 7 and "relance_4j" in tags and "relance_7j" not in tags:
                artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
                if artisan:
                    send_relance_email(artisan, lead, "devis envoyé", 7)
                    if getattr(artisan, "notif_sms", True):
                        send_sms(artisan.telephone, f"📧 BâtiSwift: Dernière relance pour {lead.client_nom} - devis envoyé il y a 7 jours.")
                    tags.append("relance_7j")
                    lead.set_tags(tags)
                    db.session.commit()
                    logger.info("Relance J+7 envoyée pour lead %s", lead.id)

# ============================================================
# PLANIFICATEUR
# ============================================================
scheduler = BackgroundScheduler(timezone="UTC")


def start_scheduler():
    """Démarre le scheduler une seule fois dans le processus qui le demande."""
    if scheduler.running:
        return
    scheduler.add_job(
        func=check_relances,
        trigger=IntervalTrigger(hours=1),
        id="relance_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        func=check_monthly_roi_job,
        trigger=IntervalTrigger(hours=24),
        id="roi_monthly_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info("Planificateur de relances démarré (toutes les heures) + vérification ROI mensuel (quotidienne).")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)


RUN_SCHEDULER = os.environ.get("RUN_SCHEDULER", "false").lower() == "true"
if RUN_SCHEDULER and os.environ.get("WERKZEUG_RUN_MAIN", "true") == "true":
    start_scheduler()

# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    # En local, on attend que l'init DB soit finie avant d'accepter
    # des requêtes (plus propre pour le développement).
    _run_init_db()

    port = int(os.environ.get("PORT", "8000"))
    debug = os.environ.get("FLASK_ENV", "development") != "production"
    use_reloader = debug

    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_scheduler()

    logger.info("🚀 BâtiSwift API → http://localhost:%s", port)
    logger.info("📧 Brevo : %s", "activé" if BREVO_API_KEY else "non configuré")
    logger.info("📱 Infobip : %s", "activé" if INFOBIP_API_KEY else "non configuré")
    logger.info("🤖 Gemini : %s", "activé" if gemini_model else "non configuré")
    logger.info("💳 Stripe : %s", "activé" if stripe.api_key else "non configuré")
    logger.info("🌐 DeepL : %s", "activé" if DEEPL_API_KEY else "non configuré")

    try:
        app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=use_reloader)
    finally:
        stop_scheduler()
