"""
BâtiSwift — Backend API
Flask + SQLAlchemy + Gemini + Infobip + Stripe + JWT + Brevo (emails)
Version enrichie avec géolocalisation, FAQ, gestion BTP, emails automatiques
"""
import os
import json
import math
import secrets
import requests
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
import google.generativeai as genai
import stripe
import jwt

# Nouveau pour la planification
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from database import db, Artisan, Lead, Avis, init_db

load_dotenv()

# ============================================================
# APP CONFIG
# ============================================================
app = Flask(__name__)

app.config.update(
    SECRET_KEY                  = os.environ.get('SECRET_KEY', 'batiswift-dev-secret-change-in-prod'),
    SQLALCHEMY_DATABASE_URI     = os.environ.get('DATABASE_URL', 'sqlite:///batiswift.db'),
    SQLALCHEMY_TRACK_MODIFICATIONS = False,
)

# ─── CORS ───────────────────────────────────────────────────
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'https://batiswift.com')
BACKEND_URL  = os.environ.get('BACKEND_URL', 'https://agent-btp.onrender.com')

CORS(app,
     supports_credentials=True,
     origins=[
         FRONTEND_URL,
         'https://batiswift.com',
         'https://www.batiswift.com',
         'https://batiswift.onrender.com',
         'http://localhost:5500',
         'http://127.0.0.1:5500',
         'http://localhost:3000',
         'http://127.0.0.1:3000',
         r'https://.*\.onrender\.com',
     ],
     allow_headers=['Content-Type', 'Authorization', 'X-Requested-With', 'Accept'],
     expose_headers=['Content-Type', 'Authorization'],
     methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
     max_age=3600)

# ─── MODE TEST ─────────────────────────────────────────────
# Si IS_TEST_MODE=true (dans les variables d'environnement),
# l'immatriculation d'entreprise devient optionnelle à l'inscription.
IS_TEST_MODE = os.environ.get('IS_TEST_MODE', 'false').lower() == 'true'

init_db(app)

# ============================================================
# JWT CONFIGURATION
# ============================================================
JWT_SECRET = os.environ.get('JWT_SECRET', app.config['SECRET_KEY'])
JWT_EXPIRATION_HOURS = 720

def create_token(artisan_id):
    payload = {
        'sub': artisan_id,
        'iat': datetime.now(timezone.utc),
        'exp': datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRATION_HOURS)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm='HS256')

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return jsonify({'error': 'Token manquant.'}), 401
        token = auth_header.split(' ')[1]
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=['HS256'])
            request.artisan_id = payload['sub']
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token expiré.'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Token invalide.'}), 401
        return f(*args, **kwargs)
    return decorated

# ============================================================
# EXTERNAL SERVICES
# ============================================================
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    gemini_model = genai.GenerativeModel('gemini-2.5-flash')
else:
    gemini_model = None
    print("⚠️ GEMINI_API_KEY non définie. L'agent IA ne fonctionnera pas.")

stripe.api_key = os.environ.get('STRIPE_SECRET_KEY', '')

INFOBIP_API_KEY  = os.environ.get('INFOBIP_API_KEY', '')
INFOBIP_BASE_URL = os.environ.get('INFOBIP_BASE_URL', 'https://api.infobip.com')
INFOBIP_SENDER   = os.environ.get('INFOBIP_SENDER', '447860099299')

DEEPL_API_KEY = os.environ.get('DEEPL_API_KEY', '')

# --- Brevo (pour les emails) ---
BREVO_API_KEY   = os.environ.get('BREVO_API_KEY', '')
BREVO_SENDER_EMAIL = os.environ.get('BREVO_SENDER_EMAIL', 'contact@batiswift.com')
BREVO_SENDER_NAME  = os.environ.get('BREVO_SENDER_NAME', 'BâtiSwift')

# ============================================================
# GÉOCODAGE & DISTANCE
# ============================================================
def geocode_ville(ville):
    try:
        url = "https://nominatim.openstreetmap.org/search"
        resp = requests.get(url, params={"q": ville, "format": "json", "limit": 1},
                            headers={"User-Agent": "BatiSwift/1.0"}, timeout=5)
        data = resp.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except:
        pass
    return None, None

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

# ============================================================
# GEMINI SYSTEM PROMPT
# ============================================================
QUALIFICATION_PROMPT = """Tu es l'assistant IA de BâtiSwift, plateforme de mise en relation entre clients et artisans BTP qualifiés (plombiers, électriciens, peintres, maçons, chauffagistes, serruriers).

Ton rôle : qualifier la demande du client de façon naturelle, chaleureuse et professionnelle en français.

RÈGLES :
1. Réponds en 2-3 phrases maximum, ton professionnel et rassurant.
2. Si le problème et la ville sont clairs → qualification_complete: true
3. Sinon → pose UNE seule question précise et qualification_complete: false
4. Pour les urgences (fuite d'eau active, coupure électrique) → urgence: "immediate"
5. Ne mentionne JAMAIS le JSON dans ta réponse.

TERMINE TOUJOURS ta réponse par :
DATA:{"type_travaux":"plomberie|electricite|peinture|maconnerie|chauffage|serrurerie|autre","urgence":"immediate|normale|faible","localisation":"ville ou null","contact":"telephone ou null","description_qualifiee":"résumé en 1 phrase","qualification_complete":true ou false}

Le JSON doit être sur UNE SEULE LIGNE sans espace après DATA:"""

# ============================================================
# DEEPL TRANSLATION
# ============================================================
def translate_text(text, target_lang='FR', source_lang=None):
    if not DEEPL_API_KEY:
        return text
    url = 'https://api-free.deepl.com/v2/translate' if 'free' in DEEPL_API_KEY.lower() else 'https://api.deepl.com/v2/translate'
    params = {
        'auth_key': DEEPL_API_KEY,
        'text': text,
        'target_lang': target_lang,
    }
    if source_lang:
        params['source_lang'] = source_lang
    try:
        resp = requests.post(url, data=params, timeout=10)
        data = resp.json()
        return data.get('translations', [{}])[0].get('text', text)
    except Exception as e:
        print(f"❌ DeepL error: {e}")
        return text

# ============================================================
# HELPERS (WhatsApp + SMS + Gemini parse)
# ============================================================
def send_whatsapp(to: str, message: str) -> bool:
    if not INFOBIP_API_KEY or not to:
        return False
    url = f"{INFOBIP_BASE_URL}/whatsapp/1/message/text"
    headers = {'Authorization': f'App {INFOBIP_API_KEY}', 'Content-Type': 'application/json'}
    payload = {'from': INFOBIP_SENDER, 'to': to, 'content': {'text': message}}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f"❌ Infobip error: {e}")
        return False

def send_sms(to: str, message: str) -> bool:
    """Envoie un SMS via Infobip."""
    if not INFOBIP_API_KEY or not to:
        return False
    url = f"{INFOBIP_BASE_URL}/sms/2/text/advanced"
    headers = {'Authorization': f'App {INFOBIP_API_KEY}', 'Content-Type': 'application/json'}
    payload = {
        'messages': [{
            'from': INFOBIP_SENDER,
            'destinations': [{'to': to}],
            'text': message
        }]
    }
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f"❌ SMS error: {e}")
        return False

def parse_claude_response(full_text: str):
    """Parse la réponse de Gemini (même format que Claude)."""
    if 'DATA:' in full_text:
        text_part, json_part = full_text.split('DATA:', 1)
        try:
            qualification = json.loads(json_part.strip().split('\n')[0])
        except Exception:
            qualification = {}
        return text_part.strip(), qualification
    return full_text.strip(), {}

# ─── GÉNÉRATION DE TOKEN DE CONFIRMATION ────────────────────
def generate_confirmation_token():
    return secrets.token_urlsafe(32)

# ─── GÉNÉRATION DE TOKEN DE RÉINITIALISATION ────────────────
def generate_reset_token():
    return secrets.token_urlsafe(32)

# ============================================================
# SERVICE EMAIL (BREVO)
# ============================================================
def send_brevo_email(to_email: str, subject: str, html_content: str) -> bool:
    if not BREVO_API_KEY:
        print("❌ BREVO_API_KEY manquant, email non envoyé.")
        return False
    url = "https://api.brevo.com/v3/smtp/email"
    headers = {
        "api-key": BREVO_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "sender": {"name": BREVO_SENDER_NAME, "email": BREVO_SENDER_EMAIL},
        "to": [{"email": to_email}],
        "subject": subject,
        "htmlContent": html_content,
    }
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=10)
        if resp.status_code in (200, 201):
            print(f"✅ Email envoyé à {to_email} - Sujet: {subject}")
            return True
        else:
            print(f"❌ Erreur Brevo: {resp.status_code} - {resp.text}")
            return False
    except Exception as e:
        print(f"❌ Exception Brevo: {e}")
        return False

# ─── EMAIL DE CONFIRMATION ──────────────────────────────────
def send_confirmation_email(artisan: Artisan):
    if not artisan.email or not artisan.confirmation_token:
        return

    confirmation_link = f"{BACKEND_URL}/api/confirm/{artisan.confirmation_token}"

    subject = "✅ Confirmez votre inscription – BâtiSwift"
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>Confirmation BâtiSwift</title>
      <style>
        body {{ font-family: 'DM Sans', sans-serif; background: #F5F0EB; padding: 40px 20px; }}
        .container {{ max-width: 520px; margin: 0 auto; background: #FFFFFF; border-radius: 22px; padding: 48px 36px; box-shadow: 0 8px 32px rgba(43,43,43,0.10); }}
        h1 {{ font-family: 'Cormorant Garamond', serif; font-size: 2rem; font-weight: 700; color: #2B2B2B; margin-bottom: 8px; }}
        p {{ font-size: 0.95rem; line-height: 1.7; color: #8B8B8B; }}
        .btn {{ display: inline-block; background: #2B2B2B; color: #FFFFFF; padding: 14px 32px; border-radius: 50px; text-decoration: none; font-weight: 500; margin-top: 16px; }}
        .btn:hover {{ background: #1A1A1A; }}
        .footer {{ font-size: 0.75rem; color: #8B8B8B; text-align: center; margin-top: 32px; }}
      </style>
    </head>
    <body>
      <div class="container">
        <h1>✅ Bienvenue, {artisan.nom} !</h1>
        <p>Merci de vous être inscrit sur <strong>BâtiSwift</strong>.</p>
        <p>Pour activer votre compte et recevoir des leads qualifiés, veuillez confirmer votre adresse email :</p>
        <div style="text-align:center;">
          <a href="{confirmation_link}" class="btn">Confirmer mon email</a>
        </div>
        <p style="margin-top:16px;font-size:0.85rem;">Si vous n'avez pas créé de compte, ignorez cet email.</p>
        <div class="footer">
          © 2026 BâtiSwift · Plateforme de mise en relation BTP
        </div>
      </div>
    </body>
    </html>
    """

    send_brevo_email(artisan.email, subject, html_content)

# ─── EMAIL DE BIENVENUE ─────────────────────────────────────
def generate_welcome_content(artisan: Artisan) -> dict:
    """Génère le contenu de l'email de bienvenue via Gemini."""
    prompt = f"""Rédige un email de bienvenue pour un artisan qui vient de confirmer son compte sur BâtiSwift.
Artisan: {artisan.nom} - {artisan.email} - spécialité: {artisan.specialite}
L'email doit être chaleureux, le féliciter pour la confirmation, présenter brièvement les avantages (leads géolocalisés, agent IA 24h/24, alertes WhatsApp, dashboard simple) et l'encourager à se connecter.
Réponds avec un JSON: {{"subject": "...", "html": "..."}}"""

    try:
        if not gemini_model:
            raise Exception("Gemini non configuré")
        resp = gemini_model.generate_content(prompt)
        content = resp.text
        if "{" in content and "}" in content:
            start = content.index("{")
            end = content.rindex("}") + 1
            json_str = content[start:end]
            return json.loads(json_str)
        else:
            return {"subject": "🎉 Bienvenue sur BâtiSwift !", "html": content}
    except Exception as e:
        print(f"❌ Erreur génération email bienvenue: {e}")
        return {
            "subject": "🎉 Bienvenue sur BâtiSwift !",
            "html": f"""
            <p>Bonjour {artisan.nom},</p>
            <p>Votre compte BâtiSwift est désormais actif.</p>
            <p>Connectez-vous dès maintenant pour recevoir vos premiers leads qualifiés.</p>
            <p><a href="{FRONTEND_URL}/dashboard.html" style="background:#2B2B2B;color:#fff;padding:12px 28px;border-radius:50px;text-decoration:none;">Accéder au dashboard</a></p>
            <p>À bientôt sur BâtiSwift !</p>
            """
        }

def send_welcome_email(artisan: Artisan):
    if not artisan.email:
        return
    content = generate_welcome_content(artisan)
    send_brevo_email(artisan.email, content['subject'], content['html'])

# ─── AUTRES EMAILS (générés par Gemini) ─────────────────────
def generate_email_content(type_email: str, artisan: Artisan, lead: Lead = None, extra: dict = None) -> dict:
    """Utilise Gemini pour générer le contenu d'un email (sujet + corps HTML)."""
    prompt = ""
    if type_email == "new_lead":
        prompt = f"""Rédige un email de notification pour l'artisan {artisan.nom} concernant un nouveau lead disponible.
Lead: {lead.client_ville} - {lead.type_travaux} - urgence: {lead.urgence} - description: {lead.description[:100]}...
L'email doit être court, inciter à consulter le dashboard pour acheter le lead, et donner un lien.
Réponds avec JSON: {{"subject": "...", "html": "..."}}"""
    elif type_email == "lead_purchased":
        prompt = f"""Rédige un email de confirmation pour l'artisan {artisan.nom} qui vient d'acheter un lead.
Lead: {lead.client_nom} - {lead.client_telephone} - {lead.client_ville} - travaux: {lead.type_travaux} - description: {lead.description}
L'email doit contenir toutes les coordonnées du client, un rappel des prochaines étapes (prise de contact), et un lien vers le dashboard.
Réponds avec JSON: {{"subject": "...", "html": "..."}}"""
    elif type_email == "relance_devis":
        client_nom = extra.get('client_nom', 'le client') if extra else 'le client'
        days = extra.get('days', 4) if extra else 4
        prompt = f"""Rédige un email de relance pour l'artisan {artisan.nom} concernant un devis envoyé à {client_nom}.
Le lead a été acheté il y a {days} jours et le devis a été envoyé.
L'email doit encourager à relancer le client, proposer un modèle de message de relance, et rappeler l'importance de la réactivité.
Réponds avec JSON: {{"subject": "...", "html": "..."}}"""
    elif type_email == "demande_avis":
        prompt = f"""Rédige un email de demande d'avis pour l'artisan {artisan.nom} après la fin d'un chantier.
Client: {lead.client_nom} - travaux: {lead.type_travaux}
L'email doit remercier l'artisan, l'encourager à demander un avis à son client, et fournir un lien direct pour laisser un avis sur la plateforme.
Réponds avec JSON: {{"subject": "...", "html": "..."}}"""
    else:
        return {"subject": "Message de BâtiSwift", "html": "<p>Bonjour, voici un message de BâtiSwift.</p>"}

    try:
        if not gemini_model:
            raise Exception("Gemini non configuré")
        resp = gemini_model.generate_content(prompt)
        content = resp.text
        if "{" in content and "}" in content:
            start = content.index("{")
            end = content.rindex("}") + 1
            json_str = content[start:end]
            return json.loads(json_str)
        else:
            return {"subject": "Message de BâtiSwift", "html": content}
    except Exception as e:
        print(f"❌ Erreur génération email Gemini: {e}")
        return {"subject": "Message de BâtiSwift", "html": "<p>Bonjour, voici un message automatique de BâtiSwift.</p>"}

# ============================================================
# FONCTIONS D'ENVOI SPÉCIFIQUES
# ============================================================
def send_new_lead_email(artisan: Artisan, lead: Lead):
    if not artisan.email:
        return
    content = generate_email_content("new_lead", artisan, lead)
    send_brevo_email(artisan.email, content['subject'], content['html'])

def send_lead_purchased_email(artisan: Artisan, lead: Lead):
    if not artisan.email:
        return
    content = generate_email_content("lead_purchased", artisan, lead)
    send_brevo_email(artisan.email, content['subject'], content['html'])

def send_relance_email(artisan: Artisan, lead: Lead, statut_lead: str, days: int):
    if not artisan.email:
        return
    content = generate_email_content("relance_devis", artisan, lead, {"client_nom": lead.client_nom, "days": days, "statut_lead": statut_lead})
    send_brevo_email(artisan.email, content['subject'], content['html'])

def send_avis_email(artisan: Artisan, lead: Lead):
    if not artisan.email:
        return
    content = generate_email_content("demande_avis", artisan, lead)
    send_brevo_email(artisan.email, content['subject'], content['html'])

# ============================================================
# NOTIFICATION ARTISANS (WhatsApp + Email + SMS)
# ============================================================
def notify_artisans(lead: Lead):
    artisans = Artisan.query.all()
    for a in artisans:
        if a.ville and lead.client_ville and a.ville.lower() == lead.client_ville.lower():
            # WhatsApp
            msg_wa = (
                f"🔔 *BâtiSwift* — Nouveau lead !\n\n"
                f"📍 Ville : {lead.client_ville}\n"
                f"🔧 Travaux : {lead.type_travaux}\n"
                f"⚡ Urgence : {lead.urgence}\n"
                f"📝 {(lead.description or '')[:120]}...\n\n"
                f"💶 Achetez ce lead (10€) → {FRONTEND_URL}/dashboard.html"
            )
            send_whatsapp(a.telephone, msg_wa)
            # Email
            send_new_lead_email(a, lead)
            # SMS
            send_sms(a.telephone, f"🔔 BâtiSwift: Nouveau lead {lead.client_ville} - {lead.type_travaux}. Connectez-vous sur {FRONTEND_URL}/dashboard.html")

# ============================================================
# ROUTES — SANTÉ
# ============================================================
@app.route('/api/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok', 'service': 'BâtiSwift API', 'version': '2.2.0'})

# ============================================================
# ROUTES — AUTHENTIFICATION (avec confirmation email)
# ============================================================
@app.route('/api/artisan/register', methods=['POST'])
def artisan_register():
    data = request.get_json(silent=True) or {}
    required = ['nom', 'email', 'password', 'telephone', 'ville', 'role']
    for field in required:
        if not str(data.get(field, '')).strip():
            return jsonify({'error': f'Le champ « {field} » est obligatoire.'}), 400

    # Valider le rôle
    role = data['role'].strip().lower()
    if role not in ['artisan', 'client']:
        return jsonify({'error': 'Le rôle doit être "artisan" ou "client".'}), 400

    email = data['email'].lower().strip()
    if Artisan.query.filter_by(email=email).first():
        return jsonify({'error': 'Un compte existe déjà avec cet e-mail. Connectez-vous.'}), 409

    if len(data['password']) < 6:
        return jsonify({'error': 'Le mot de passe doit contenir au moins 6 caractères.'}), 400

    country = data.get('country', '').strip()
    registration_type = data.get('registration_type', '').strip()
    registration_number = data.get('registration_number', '').strip()

    # ─── GESTION DU MODE TEST ───────────────────────────────
    if role == 'artisan':
        if IS_TEST_MODE:
            # Mode test : les champs sont optionnels, on enregistre des valeurs vides si absents
            country = country or None
            registration_type = registration_type or None
            registration_number = registration_number or None
        else:
            # Production : les trois champs sont obligatoires
            if not country:
                return jsonify({'error': 'Le pays est obligatoire pour un artisan.'}), 400
            if not registration_type:
                return jsonify({'error': 'Le type d\'immatriculation est obligatoire pour un artisan.'}), 400
            if not registration_number:
                return jsonify({'error': 'Le numéro d\'immatriculation est obligatoire pour un artisan.'}), 400

    artisan = Artisan(
        nom       = data['nom'].strip(),
        email     = email,
        telephone = data['telephone'].strip(),
        ville     = data['ville'].strip(),
        rayon     = int(data.get('rayon', 30)) if role == 'artisan' else None,
        specialite= data.get('specialite', '').strip() if role == 'artisan' else '',
        role      = role,
        country   = country,
        registration_type = registration_type,
        registration_number = registration_number,
        confirmed = False,
        confirmation_token = generate_confirmation_token()
    )
    artisan.set_password(data['password'])
    lat, lon = geocode_ville(artisan.ville)
    artisan.latitude = lat
    artisan.longitude = lon

    db.session.add(artisan)
    db.session.commit()

    send_confirmation_email(artisan)

    token = create_token(artisan.id)
    return jsonify({
        'success': True,
        'message': f'Bienvenue, {artisan.nom} ! Un email de confirmation vous a été envoyé.',
        'token': token,
        'artisan': artisan.to_dict(private=True)
    }), 201

# ─── CONFIRMATION DE COMPTE ──────────────────────────────────
@app.route('/api/confirm/<token>', methods=['GET'])
def confirm_account(token):
    artisan = Artisan.query.filter_by(confirmation_token=token).first()
    if not artisan:
        return jsonify({'error': 'Lien de confirmation invalide ou expiré.'}), 404

    if artisan.confirmed:
        return jsonify({'message': 'Votre compte est déjà confirmé.'}), 200

    artisan.confirmed = True
    artisan.confirmation_token = None
    db.session.commit()

    send_welcome_email(artisan)
    send_sms(artisan.telephone, f"🎉 Bienvenue {artisan.nom} sur BâtiSwift ! Votre compte est activé. Connectez-vous sur {FRONTEND_URL}/dashboard.html")

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="UTF-8">
      <meta http-equiv="refresh" content="3;url={FRONTEND_URL}/dashboard.html">
      <title>Confirmation réussie</title>
      <style>
        body {{ font-family: 'DM Sans', sans-serif; background: #F5F0EB; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; }}
        .box {{ max-width: 480px; background: #FFFFFF; border-radius: 22px; padding: 48px 36px; text-align: center; box-shadow: 0 8px 32px rgba(43,43,43,0.10); }}
        h1 {{ font-family: 'Cormorant Garamond', serif; font-size: 2rem; color: #2B2B2B; }}
        p {{ color: #8B8B8B; font-size: 0.95rem; }}
        .spinner {{ display: inline-block; width: 18px; height: 18px; border: 2.5px solid rgba(43,43,43,0.15); border-top-color: #2B2B2B; border-radius: 50%; animation: spin 0.7s linear infinite; margin-top: 16px; }}
        @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
      </style>
    </head>
    <body>
      <div class="box">
        <h1>✅ Compte confirmé !</h1>
        <p>Votre adresse email a bien été vérifiée.<br>Vous allez être redirigé vers votre tableau de bord.</p>
        <div class="spinner"></div>
        <p style="font-size:0.75rem;color:#D4D0CB;margin-top:16px;">Redirection dans 3 secondes…</p>
      </div>
    </body>
    </html>
    """

# ─── ROUTE POUR RENVOYER LE LIEN DE CONFIRMATION ────────────
@app.route('/api/resend-confirmation', methods=['POST'])
def resend_confirmation():
    data = request.get_json(silent=True) or {}
    email = data.get('email', '').strip().lower()
    if not email:
        return jsonify({'error': 'Email requis.'}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan:
        return jsonify({'error': 'Aucun compte trouvé avec cet email.'}), 404

    if artisan.confirmed:
        return jsonify({'message': 'Ce compte est déjà confirmé. Connectez-vous.'}), 200

    if not artisan.confirmation_token:
        artisan.confirmation_token = generate_confirmation_token()
        db.session.commit()

    send_confirmation_email(artisan)
    return jsonify({'success': True, 'message': 'Un nouveau lien de confirmation vous a été envoyé.'})

# ─── ROUTE POUR RENVOYER L'EMAIL DE BIENVENUE ──────────────
@app.route('/api/resend-welcome', methods=['POST'])
@require_auth
def resend_welcome():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable.'}), 404

    if not artisan.confirmed:
        return jsonify({'error': 'Veuillez d\'abord confirmer votre compte.'}), 403

    send_welcome_email(artisan)
    return jsonify({'success': True, 'message': 'Email de bienvenue renvoyé.'})

# ============================================================
# ROUTES — LOGIN (avec vérification de confirmation)
# ============================================================
@app.route('/api/artisan/login', methods=['POST'])
def artisan_login():
    data = request.get_json(silent=True) or {}
    if not data.get('email') or not data.get('password'):
        return jsonify({'error': 'E-mail et mot de passe requis.'}), 400

    artisan = Artisan.query.filter_by(email=data['email'].lower().strip()).first()
    if not artisan or not artisan.check_password(data['password']):
        return jsonify({'error': 'E-mail ou mot de passe incorrect.'}), 401

    if not artisan.confirmed:
        return jsonify({
            'error': 'Veuillez confirmer votre email avant de vous connecter.',
            'need_confirmation': True,
            'email': artisan.email
        }), 403

    token = create_token(artisan.id)
    return jsonify({
        'success': True,
        'message': f'Bienvenue, {artisan.nom} !',
        'token': token,
        'artisan': artisan.to_dict(private=True)
    })

# ============================================================
# ROUTES — AUTH (me, logout, profile)
# ============================================================
@app.route('/api/artisan/logout', methods=['POST'])
def artisan_logout():
    return jsonify({'success': True, 'message': 'Déconnexion réussie.'})

@app.route('/api/me', methods=['GET'])
@require_auth
def get_me():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable.', 'authenticated': False}), 404
    return jsonify({'authenticated': True, 'artisan': artisan.to_dict(private=True)})

@app.route('/api/artisan/profile', methods=['PUT'])
@require_auth
def update_profile():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    data = request.get_json(silent=True) or {}
    if data.get('nom'):        artisan.nom        = data['nom'].strip()
    if data.get('telephone'):  artisan.telephone  = data['telephone'].strip()
    if data.get('ville'):
        artisan.ville = data['ville'].strip()
        lat, lon = geocode_ville(artisan.ville)
        artisan.latitude = lat
        artisan.longitude = lon
    if data.get('rayon'):      artisan.rayon      = int(data['rayon'])
    if data.get('specialite'): artisan.specialite = data['specialite'].strip()
    if data.get('password') and len(data['password']) >= 6:
        artisan.set_password(data['password'])

    if data.get('nom_entreprise'): artisan.nom_entreprise = data['nom_entreprise'].strip()
    if data.get('adresse'):        artisan.adresse        = data['adresse'].strip()
    if data.get('siret'):          artisan.siret          = data['siret'].strip()
    if data.get('tva_number'):     artisan.tva_number     = data['tva_number'].strip()
    if data.get('budget_minimum'): artisan.budget_minimum = int(data['budget_minimum'])
    if data.get('departements'):   artisan.departements   = json.dumps(data['departements'])
    if data.get('agent_tone'):     artisan.agent_tone     = data['agent_tone']
    if data.get('deepl_enabled'):  artisan.deepl_enabled  = bool(data['deepl_enabled'])
    if data.get('langues'):        artisan.langues        = json.dumps(data['langues'])

    # Nouveaux champs pour l'immatriculation et le rôle
    if data.get('country'):          artisan.country = data['country'].strip()
    if data.get('registration_type'): artisan.registration_type = data['registration_type'].strip()
    if data.get('registration_number'): artisan.registration_number = data['registration_number'].strip()
    if data.get('role'):             artisan.role = data['role'].strip()

    db.session.commit()
    return jsonify({'success': True, 'artisan': artisan.to_dict(private=True)})

# ============================================================
# ROUTES — NOTIFICATIONS
# ============================================================
@app.route('/api/artisan/notifications', methods=['PUT'])
@require_auth
def update_notifications():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    data = request.get_json(silent=True) or {}
    if 'notif_sms' in data:       artisan.notif_sms = bool(data['notif_sms'])
    if 'notif_whatsapp' in data:  artisan.notif_whatsapp = bool(data['notif_whatsapp'])
    if 'notif_email' in data:     artisan.notif_email = bool(data['notif_email'])
    if 'deepl_enabled' in data:   artisan.deepl_enabled = bool(data['deepl_enabled'])
    if 'horaires_debut' in data:  artisan.horaires_debut = data['horaires_debut']
    if 'horaires_fin' in data:    artisan.horaires_fin = data['horaires_fin']
    if 'langues' in data:         artisan.langues = json.dumps(data['langues'])

    db.session.commit()
    return jsonify({'success': True, 'artisan': artisan.to_dict(private=True)})

# ============================================================
# ROUTES — CLIENT
# ============================================================
@app.route('/api/client/request', methods=['POST'])
def client_request():
    data = request.get_json(silent=True) or {}
    description = str(data.get('description', '')).strip()
    if not description:
        return jsonify({'error': 'Veuillez décrire votre problème.'}), 400

    historique = data.get('historique', [])
    messages = historique + [{'role': 'user', 'content': description}]

    try:
        if not gemini_model:
            raise Exception("Gemini non configuré")

        full_prompt = f"{QUALIFICATION_PROMPT}\n\nDemande client : {description}"
        resp = gemini_model.generate_content(full_prompt)
        full_text = resp.text
        print(f"🔍 Gemini réponse brute : {full_text}")
    except Exception as e:
        print(f"❌ Gemini erreur détaillée : {e}")
        return jsonify({
            'response': 'Bonjour ! Je suis l\'assistant BâtiSwift. Décrivez-moi votre problème et j\'organise la mise en relation avec un artisan.',
            'qualification': {},
            'lead_created': False,
        })

    response_text, qualification = parse_claude_response(full_text)
    historique.append({'role': 'user',      'content': description})
    historique.append({'role': 'assistant', 'content': response_text})

    lead_id = None
    if qualification.get('qualification_complete') and qualification.get('localisation'):
        ville = qualification['localisation']
        lat, lon = geocode_ville(ville)
        lead = Lead(
            client_nom       = data.get('nom', 'Anonyme'),
            client_telephone = data.get('telephone', qualification.get('contact', '')),
            client_ville     = ville,
            description      = description,
            type_travaux     = qualification.get('type_travaux', 'autre'),
            urgence          = qualification.get('urgence', 'normale'),
            statut           = 'disponible',
            latitude         = lat,
            longitude        = lon,
            surface_estimee  = data.get('surface_estimee'),
            materiau_checklist = json.dumps(data.get('materiaux', [])) if data.get('materiaux') else None,
            budget_estime    = data.get('budget_estime')
        )
        lead.set_historique(historique)
        db.session.add(lead)
        db.session.commit()
        lead_id = lead.id
        try:
            notify_artisans(lead)
        except Exception as e:
            print(f"⚠️  Notify error: {e}")

    return jsonify({
        'response':      response_text,
        'qualification': qualification,
        'historique':    historique,
        'lead_created':  lead_id is not None,
        'lead_id':       lead_id,
    })

# ============================================================
# ROUTES — LEADS
# ============================================================
@app.route('/api/leads/available', methods=['GET'])
def leads_available():
    leads = (Lead.query
             .filter_by(statut='disponible')
             .order_by(Lead.date_creation.desc())
             .all())
    return jsonify({'leads': [l.to_dict() for l in leads], 'total': len(leads)})

@app.route('/api/artisan/leads', methods=['GET'])
@require_auth
def artisan_leads():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    available_raw = (Lead.query
                     .filter_by(statut='disponible')
                     .order_by(Lead.date_creation.desc())
                     .all())

    available = []
    for lead in available_raw:
        dist = None
        if artisan.latitude and artisan.longitude and lead.latitude and lead.longitude:
            dist = haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude)
            if dist > artisan.rayon:
                continue
        lead_dict = lead.to_dict()
        lead_dict['distance_km'] = round(dist, 1) if dist else None
        available.append(lead_dict)

    purchased = (Lead.query
                 .filter_by(artisan_id=artisan.id)
                 .order_by(Lead.date_creation.desc())
                 .all())

    return jsonify({
        'available':  available,
        'purchased':  [l.to_dict(include_contact=True) for l in purchased],
    })

# ─── ROUTES POUR LA CARTE ──────────────────────────────────
@app.route('/api/leads/map', methods=['GET'])
def leads_map():
    rayon = request.args.get('rayon', type=int)
    lat = request.args.get('lat', type=float)
    lon = request.args.get('lon', type=float)

    leads = Lead.query.filter_by(statut='disponible').all()

    if rayon and lat is not None and lon is not None:
        filtered = []
        for lead in leads:
            if lead.latitude is not None and lead.longitude is not None:
                dist = haversine(lat, lon, lead.latitude, lead.longitude)
                if dist <= rayon:
                    filtered.append(lead)
        leads = filtered

    zones = {}
    for lead in leads:
        ville = lead.client_ville or 'Inconnu'
        if ville not in zones:
            lat_ville = lead.latitude
            lon_ville = lead.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                'count': 0,
                'lat': lat_ville or 46.6,
                'lon': lon_ville or 2.5,
                'type_travaux': []
            }
        zones[ville]['count'] += 1
        if lead.type_travaux not in zones[ville]['type_travaux']:
            zones[ville]['type_travaux'].append(lead.type_travaux)

    return jsonify({
        'zones': zones,
        'total': sum(z['count'] for z in zones.values())
    })

@app.route('/api/artisans/map', methods=['GET'])
def artisans_map():
    artisans = Artisan.query.all()

    zones = {}
    for a in artisans:
        ville = a.ville or 'Inconnu'
        if ville not in zones:
            lat_ville = a.latitude
            lon_ville = a.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                'count': 0,
                'lat': lat_ville or 46.6,
                'lon': lon_ville or 2.5,
                'specialites': []
            }
        zones[ville]['count'] += 1
        if a.specialite and a.specialite not in zones[ville]['specialites']:
            zones[ville]['specialites'].append(a.specialite)

    return jsonify({
        'zones': zones,
        'total': sum(z['count'] for z in zones.values())
    })

@app.route('/api/map/stats', methods=['GET'])
def map_stats():
    total_artisans = Artisan.query.count()
    total_leads = Lead.query.filter_by(statut='disponible').count()

    return jsonify({
        'total_artisans': total_artisans,
        'total_leads': total_leads,
    })

# ============================================================
# ROUTES — AVIS (NOUVEAU)
# ============================================================

@app.route('/api/avis', methods=['POST'])
@require_auth
def deposer_avis():
    """Déposer un avis sur un artisan (client connecté)."""
    data = request.get_json(silent=True) or {}
    artisan_id = data.get('artisan_id')
    lead_id = data.get('lead_id')
    note = data.get('note')
    commentaire = data.get('commentaire', '').strip()
    client_nom = data.get('client_nom', 'Anonyme')

    if not artisan_id or not note:
        return jsonify({'error': 'artisan_id et note sont requis.'}), 400

    if note < 1 or note > 5:
        return jsonify({'error': 'La note doit être comprise entre 1 et 5.'}), 400

    artisan = Artisan.query.get(artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable.'}), 404

    avis = Avis(
        artisan_id=artisan_id,
        lead_id=lead_id,
        client_nom=client_nom,
        note=note,
        commentaire=commentaire,
    )
    db.session.add(avis)
    db.session.commit()

    return jsonify({'success': True, 'message': 'Avis déposé avec succès.', 'avis': avis.to_dict()}), 201


@app.route('/api/artisan/avis', methods=['GET'])
@require_auth
def get_avis():
    """Récupérer les avis de l'artisan connecté."""
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable.'}), 404

    avis_list = Avis.query.filter_by(artisan_id=artisan.id).order_by(Avis.date_creation.desc()).all()
    avis_data = [a.to_dict() for a in avis_list]
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None

    return jsonify({
        'avis': avis_data,
        'moyenne': moyenne,
        'total': len(avis_list),
    })


@app.route('/api/artisan/note/<int:artisan_id>', methods=['GET'])
def get_note_artisan(artisan_id):
    """Récupérer la note moyenne d'un artisan (public)."""
    artisan = Artisan.query.get(artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable.'}), 404

    avis_list = Avis.query.filter_by(artisan_id=artisan_id).all()
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None
    return jsonify({
        'moyenne': moyenne,
        'total': len(avis_list),
    })

# ============================================================
# ROUTES — TAGS, STATUT, NOTES, TEMPS
# ============================================================
@app.route('/api/leads/<int:lead_id>/tag', methods=['POST'])
@require_auth
def add_tag(lead_id):
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    lead = Lead.query.filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404

    data = request.get_json(silent=True) or {}
    tag  = data.get('tag', '').strip()
    if tag:
        tags = lead.get_tags()
        if tag not in tags:
            tags.append(tag)
        lead.set_tags(tags)
        db.session.commit()

    return jsonify({'success': True, 'tags': lead.get_tags()})

@app.route('/api/leads/<int:lead_id>/statut', methods=['PUT'])
@require_auth
def update_lead_statut(lead_id):
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401
    lead = Lead.query.filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404
    data = request.get_json(silent=True) or {}
    new_statut = data.get('statut_lead')
    if new_statut:
        lead.statut_lead = new_statut
        db.session.commit()
        if new_statut == 'terminé':
            artisan = Artisan.query.get(lead.artisan_id)
            if artisan:
                send_avis_email(artisan, lead)
                send_sms(artisan.telephone, f"📝 BâtiSwift: Pensez à demander un avis à {lead.client_nom} pour le chantier terminé.")
    return jsonify({'success': True, 'statut_lead': lead.statut_lead})

@app.route('/api/leads/<int:lead_id>/note', methods=['POST'])
@require_auth
def add_lead_note(lead_id):
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401
    lead = Lead.query.filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404
    data = request.get_json(silent=True) or {}
    note = data.get('note', '').strip()
    if note:
        historique = lead.get_historique()
        historique.append({'role': 'artisan', 'content': note})
        lead.set_historique(historique)
        db.session.commit()
    return jsonify({'success': True})

@app.route('/api/leads/<int:lead_id>/temps', methods=['PUT'])
@require_auth
def update_lead_temps(lead_id):
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401
    lead = Lead.query.filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404
    data = request.get_json(silent=True) or {}
    temps = data.get('temps_reel')
    if temps is not None:
        lead.temps_reel = int(temps)
        db.session.commit()
    return jsonify({'success': True, 'temps_reel': lead.temps_reel})

# ============================================================
# ROUTE : DEMANDE D'AVIS MANUELLE
# ============================================================
@app.route('/api/leads/<int:lead_id>/avis', methods=['POST'])
@require_auth
def request_avis(lead_id):
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401
    lead = Lead.query.filter_by(id=lead_id, artisan_id=artisan.id).first()
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404

    send_avis_email(artisan, lead)
    send_sms(artisan.telephone, f"📝 BâtiSwift: Demande d'avis envoyée pour {lead.client_nom}.")
    return jsonify({'success': True, 'message': 'Demande d\'avis envoyée.'})

# ============================================================
# FAQ DYNAMIQUE
# ============================================================
FAQ_KNOWLEDGE = """
BâtiSwift est une plateforme qui met en relation des clients ayant des travaux et des artisans qualifiés.
Les artisans paient 10€ par lead (client intéressé). Les clients déposent leur demande gratuitement.
Les délais de réponse varient selon les artisans, mais en moyenne quelques heures.
Pour tout problème technique, contactez support@batiswift.fr.
"""

@app.route('/api/faq', methods=['POST'])
def faq():
    data = request.get_json(silent=True) or {}
    question = data.get('question', '').strip()
    if not question:
        return jsonify({'error': 'Question requise'}), 400

    prompt = f"""Tu es l'assistant de BâtiSwift. Base-toi UNIQUEMENT sur la documentation suivante pour répondre :
{FAQ_KNOWLEDGE}
Question : {question}
Réponse (courte et utile) :"""
    try:
        if not gemini_model:
            raise Exception("Gemini non configuré")
        resp = gemini_model.generate_content(prompt)
        return jsonify({'reponse': resp.text.strip()})
    except Exception as e:
        print(f"❌ FAQ Gemini error: {e}")
        return jsonify({'error': 'Service FAQ indisponible'}), 500

# ============================================================
# STATS
# ============================================================
@app.route('/api/stats', methods=['GET'])
def stats():
    return jsonify({
        'leads_disponibles': Lead.query.filter_by(statut='disponible').count(),
        'artisans_inscrits':  Artisan.query.count(),
        'leads_total':        Lead.query.count(),
        'leads_vendus':       Lead.query.filter_by(statut='acheté').count(),
    })

# ============================================================
# STRIPE (ACHAT DE LEAD + ABONNEMENT)
# ============================================================
@app.route('/api/create-payment-intent', methods=['POST'])
@require_auth
def create_payment_intent():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    data    = request.get_json(silent=True) or {}
    lead_id = data.get('lead_id')
    if not lead_id:
        return jsonify({'error': 'lead_id manquant.'}), 400

    lead = Lead.query.get(lead_id)
    if not lead:
        return jsonify({'error': 'Lead introuvable.'}), 404
    if lead.statut != 'disponible':
        return jsonify({'error': 'Ce lead n\'est plus disponible.'}), 400

    try:
        intent = stripe.PaymentIntent.create(
            amount   = 1000, 
            currency = 'eur',
            metadata = {'lead_id': str(lead_id), 'artisan_id': str(artisan.id)},
        )
        return jsonify({
            'client_secret':    intent.client_secret,
            'publishable_key':  os.environ.get('STRIPE_PUBLISHABLE_KEY', ''),
        })
    except Exception as e:
        return jsonify({'error': f'Erreur Stripe : {e}'}), 500

@app.route('/api/create-subscription', methods=['POST'])
@require_auth
def create_subscription():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    frontend_url = FRONTEND_URL.rstrip('/')

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'eur',
                    'product_data': {
                        'name': 'BâtiSwift Pro - Agent IA 24h/24',
                        'description': 'Abonnement mensuel sans engagement.',
                    },
                    'recurring': {
                        'interval': 'month',
                        'interval_count': 1,
                    },
                    'unit_amount': 1900,
                },
                'quantity': 1,
            }],
            mode='subscription',
            success_url=f'{frontend_url}/dashboard.html?session_id={{CHECKOUT_SESSION_ID}}',
            cancel_url=f'{frontend_url}/tarifs.html',
            client_reference_id=str(artisan.id),
            metadata={
                'artisan_id': str(artisan.id),
            },
        )
        return jsonify({'checkout_url': session.url, 'session_id': session.id})
    except Exception as e:
        return jsonify({'error': f'Erreur création session abonnement : {e}'}), 500

# ============================================================
# ROUTE : INFOS DE FACTURATION
# ============================================================
@app.route('/api/artisan/billing', methods=['GET'])
@require_auth
def get_billing_info():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable'}), 404

    customer_id = artisan.stripe_customer_id
    if not customer_id:
        return jsonify({'card': None, 'invoices': []})

    try:
        payment_methods = stripe.PaymentMethod.list(
            customer=customer_id,
            type='card',
            limit=1
        )
        card = None
        if payment_methods.data:
            pm = payment_methods.data[0]
            card = {
                'brand': pm.card.brand,
                'last4': pm.card.last4,
                'exp_month': pm.card.exp_month,
                'exp_year': pm.card.exp_year
            }

        invoices = stripe.Invoice.list(
            customer=customer_id,
            limit=12,
            status='paid'
        )
        invoice_list = []
        for inv in invoices.auto_paging_iter():
            invoice_list.append({
                'id': inv.id,
                'date': datetime.fromtimestamp(inv.created).strftime('%d/%m/%Y'),
                'description': inv.lines.data[0].description if inv.lines.data else 'Facture BatiSwift',
                'amount_paid': inv.amount_paid / 100,
                'currency': inv.currency,
                'invoice_pdf': inv.invoice_pdf
            })
        return jsonify({'card': card, 'invoices': invoice_list})

    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ============================================================
# ROUTE : PORTAIL CLIENT STRIPE
# ============================================================
@app.route('/api/artisan/portal', methods=['POST'])
@require_auth
def stripe_portal():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Artisan introuvable'}), 404

    customer_id = artisan.stripe_customer_id
    if not customer_id:
        return jsonify({'error': 'Aucun abonnement Stripe associé à ce compte.'}), 400

    try:
        return_url = FRONTEND_URL.rstrip('/') + '/parametres.html'

        session = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=return_url,
        )
        return jsonify({'portal_url': session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ============================================================
# WEBHOOK STRIPE
# ============================================================
@app.route('/api/webhook/stripe', methods=['POST'])
def stripe_webhook():
    payload    = request.data
    sig_header = request.headers.get('Stripe-Signature', '')
    secret     = os.environ.get('STRIPE_WEBHOOK_SECRET', '')

    try:
        event = (stripe.Webhook.construct_event(payload, sig_header, secret)
                 if secret
                 else stripe.Event.construct_from(json.loads(payload), stripe.api_key))
    except Exception as e:
        return jsonify({'error': str(e)}), 400

    if event['type'] == 'payment_intent.succeeded':
        intent    = event['data']['object']
        lead_id   = intent['metadata'].get('lead_id')
        artisan_id = intent['metadata'].get('artisan_id')

        if lead_id and artisan_id:
            lead = Lead.query.get(int(lead_id))
            if lead and lead.statut == 'disponible':
                lead.statut           = 'acheté'
                lead.artisan_id       = int(artisan_id)
                lead.stripe_payment_id = intent['id']
                db.session.commit()

                artisan = Artisan.query.get(int(artisan_id))
                if artisan:
                    msg_wa = (
                        f"✅ *BâtiSwift* — Lead acheté !\n\n"
                        f"👤 Client : {lead.client_nom}\n"
                        f"📞 Tél : {lead.client_telephone}\n"
                        f"📍 Ville : {lead.client_ville}\n"
                        f"🔧 Travaux : {lead.type_travaux}\n"
                        f"📝 {(lead.description or '')[:200]}"
                    )
                    send_whatsapp(artisan.telephone, msg_wa)
                    send_lead_purchased_email(artisan, lead)
                    send_sms(artisan.telephone, f"✅ BâtiSwift: Lead acheté ! Client: {lead.client_nom} - {lead.client_telephone}")

    elif event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        artisan_id = session.get('metadata', {}).get('artisan_id') or session.get('client_reference_id')
        customer_id = session.get('customer')
        subscription_id = session.get('subscription')
        if artisan_id:
            artisan = Artisan.query.get(int(artisan_id))
            if artisan:
                artisan.plan = 'pro'
                artisan.subscription_active = True
                artisan.stripe_subscription_id = subscription_id
                artisan.stripe_customer_id = customer_id
                db.session.commit()

                welcome_msg = (
                    f"🎉 *Bienvenue chez BâtiSwift Pro !*\n\n"
                    f"Votre Agent IA est maintenant activé.\n"
                    f"✅ Réactivité 24h/24, alertes WhatsApp, traduction DeepL, filtres avancés.\n\n"
                    f"Bonne chance pour vos nouveaux chantiers !"
                )
                send_whatsapp(artisan.telephone, welcome_msg)
                send_sms(artisan.telephone, f"🎉 BâtiSwift Pro activé ! Bienvenue parmi nous.")

    return jsonify({'received': True})

# ============================================================
# INFOBIP WEBHOOK
# ============================================================
@app.route('/api/webhook/infobip', methods=['POST'])
def infobip_webhook():
    data = request.get_json(silent=True) or {}
    try:
        results = data.get('results', [])
        for r in results:
            from_num = r.get('from', '')
            text     = r.get('message', {}).get('text', '')
            if from_num and text:
                with app.test_request_context(
                    '/api/client/request',
                    method='POST',
                    json={'description': text, 'telephone': from_num}
                ):
                    result = client_request()
                    resp_data = result.get_json()
                    ai_response = resp_data.get('response', 'Votre demande a été reçue.')
                    send_whatsapp(from_num, ai_response)
    except Exception as e:
        print(f"❌ Infobip webhook error: {e}")
    return jsonify({'status': 'ok'})

# ============================================================
# DEEPL TRANSLATION (PROTÉGÉE pour les abonnés Pro)
# ============================================================
@app.route('/api/translate', methods=['POST'])
@require_auth
def translate():
    artisan = Artisan.query.get(request.artisan_id)
    if not artisan:
        return jsonify({'error': 'Non authentifié.'}), 401

    if artisan.plan != 'pro':
        return jsonify({'error': 'Cette fonctionnalité est réservée aux abonnés Pro.'}), 403

    data = request.get_json(silent=True) or {}
    text = data.get('text', '').strip()
    target_lang = data.get('target_lang', 'FR').upper()
    source_lang = data.get('source_lang', None)
    if not text:
        return jsonify({'error': 'Texte requis'}), 400
    translated = translate_text(text, target_lang, source_lang)
    return jsonify({'translated_text': translated})

# ============================================================
# ADMIN
# ============================================================
@app.route('/api/admin/leads', methods=['GET'])
def admin_leads():
    leads = Lead.query.order_by(Lead.date_creation.desc()).all()
    return jsonify([l.to_dict(include_contact=True) for l in leads])

@app.route('/api/admin/artisans', methods=['GET'])
def admin_artisans():
    return jsonify([a.to_dict(private=True) for a in Artisan.query.all()])

@app.route('/api/admin/stats', methods=['GET'])
def admin_stats():
    return jsonify({
        'total_artisans': Artisan.query.count(),
        'total_leads': Lead.query.count(),
        'leads_disponibles': Lead.query.filter_by(statut='disponible').count(),
        'leads_vendus': Lead.query.filter_by(statut='acheté').count(),
    })

# ============================================================
# ROUTES — RÉINITIALISATION DU MOT DE PASSE
# ============================================================
@app.route('/api/forgot-password', methods=['POST'])
def forgot_password():
    data = request.get_json(silent=True) or {}
    email = data.get('email', '').strip().lower()
    if not email:
        return jsonify({'error': 'Email requis.'}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan:
        return jsonify({'success': True, 'message': 'Si cet email existe, un lien de réinitialisation a été envoyé.'})

    artisan.reset_token = generate_reset_token()
    artisan.reset_token_expiry = datetime.utcnow() + timedelta(minutes=15)
    db.session.commit()

    reset_link = f"{FRONTEND_URL}/reset-password.html?token={artisan.reset_token}"
    subject = "🔐 Réinitialisation de votre mot de passe – BâtiSwift"
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="UTF-8">
      <title>Réinitialisation BâtiSwift</title>
      <style>
        body {{ font-family: 'DM Sans', sans-serif; background: #F5F0EB; padding: 40px 20px; }}
        .container {{ max-width: 520px; margin: 0 auto; background: #FFFFFF; border-radius: 22px; padding: 48px 36px; box-shadow: 0 8px 32px rgba(43,43,43,0.10); }}
        h1 {{ font-family: 'Cormorant Garamond', serif; font-size: 2rem; color: #2B2B2B; }}
        p {{ color: #8B8B8B; line-height: 1.7; }}
        .btn {{ display: inline-block; background: #2B2B2B; color: #FFFFFF; padding: 14px 32px; border-radius: 50px; text-decoration: none; font-weight: 500; margin-top: 16px; }}
        .footer {{ font-size: 0.75rem; color: #8B8B8B; text-align: center; margin-top: 32px; }}
      </style>
    </head>
    <body>
      <div class="container">
        <h1>🔐 Réinitialisation</h1>
        <p>Vous avez demandé à réinitialiser votre mot de passe BâtiSwift.</p>
        <p>Cliquez sur le bouton ci-dessous pour définir un nouveau mot de passe (ce lien expire dans 15 minutes) :</p>
        <div style="text-align:center;">
          <a href="{reset_link}" class="btn">Réinitialiser mon mot de passe</a>
        </div>
        <p style="font-size:0.85rem;">Si vous n'êtes pas à l'origine de cette demande, ignorez cet email.</p>
        <div class="footer">© 2026 BâtiSwift</div>
      </div>
    </body>
    </html>
    """
    email_sent = send_brevo_email(artisan.email, subject, html_content)
print(f"🔎 DEBUG RESET PASSWORD — email_sent={email_sent}, destinataire={artisan.email}")

    return jsonify({'success': True, 'message': 'Un lien de réinitialisation vous a été envoyé.'})

@app.route('/api/reset-password', methods=['POST'])
def reset_password():
    data = request.get_json(silent=True) or {}
    token = data.get('token', '').strip()
    new_password = data.get('password', '').strip()

    if not token or not new_password:
        return jsonify({'error': 'Token et mot de passe requis.'}), 400

    if len(new_password) < 6:
        return jsonify({'error': 'Le mot de passe doit contenir au moins 6 caractères.'}), 400

    artisan = Artisan.query.filter_by(reset_token=token).first()
    if not artisan:
        return jsonify({'error': 'Token invalide.'}), 400

    if artisan.reset_token_expiry < datetime.utcnow():
        return jsonify({'error': 'Le lien de réinitialisation a expiré (15 minutes).'}), 400

    artisan.set_password(new_password)
    artisan.reset_token = None
    artisan.reset_token_expiry = None
    db.session.commit()

    subject = "✅ Mot de passe modifié – BâtiSwift"
    html_content = """
    <p>Votre mot de passe BâtiSwift a été modifié avec succès.</p>
    <p>Si vous n'êtes pas à l'origine de cette modification, contactez-nous immédiatement.</p>
    """
    send_brevo_email(artisan.email, subject, html_content)

    return jsonify({'success': True, 'message': 'Votre mot de passe a été réinitialisé.'})

# ============================================================
# PLANIFICATEUR DES RELANCES
# ============================================================
def check_relances():
    print("🔍 Vérification des relances...")
    leads = Lead.query.filter_by(statut='acheté').all()
    now = datetime.utcnow()
    for lead in leads:
        if lead.date_creation:
            days_since = (now - lead.date_creation).days
            tags = lead.get_tags()
            relance_count = 0
            if "relance_4j" in tags:
                relance_count += 1
            if "relance_7j" in tags:
                relance_count += 1

            if days_since >= 4 and "relance_4j" not in tags and relance_count == 0:
                artisan = Artisan.query.get(lead.artisan_id)
                if artisan:
                    send_relance_email(artisan, lead, "devis envoyé", 4)
                    send_sms(artisan.telephone, f"📧 BâtiSwift: Pensez à relancer votre client {lead.client_nom} pour le devis envoyé il y a 4 jours.")
                    tags.append("relance_4j")
                    lead.set_tags(tags)
                    db.session.commit()
                    print(f"📧 Relance J+4 envoyée pour lead {lead.id}")
            elif days_since >= 7 and "relance_7j" not in tags and "relance_4j" in tags:
                artisan = Artisan.query.get(lead.artisan_id)
                if artisan:
                    send_relance_email(artisan, lead, "devis envoyé", 7)
                    send_sms(artisan.telephone, f"📧 BâtiSwift: Dernière relance pour {lead.client_nom} - devis envoyé il y a 7 jours. Ne perdez pas ce client !")
                    tags.append("relance_7j")
                    lead.set_tags(tags)
                    db.session.commit()
                    print(f"📧 Relance J+7 envoyée pour lead {lead.id}")

scheduler = BackgroundScheduler()
scheduler.add_job(
    func=check_relances,
    trigger=IntervalTrigger(hours=1),
    id='relance_job',
    replace_existing=True
)
scheduler.start()

# ============================================================
# MAIN
# ============================================================
if __name__ == '__main__':
    port  = int(os.environ.get('PORT', 8000))
    debug = os.environ.get('FLASK_ENV', 'development') != 'production'
    print(f"🚀 BâtiSwift API → http://localhost:{port}")
    print(f"📧 Emails activés via Brevo (confirmation + bienvenue + réinitialisation)")
    print(f"📱 WhatsApp & SMS activés via Infobip")
    print(f"🔄 Planificateur de relances démarré (toutes les heures)")
    print(f"🌐 DeepL réservé aux abonnés Pro")
    print(f"🤖 Gemini Flash actif (remplacement de Claude pour les tests)")
    print(f"🗺️ Routes Carte disponibles : /api/leads/map, /api/artisans/map, /api/map/stats")
    print(f"📊 Admin routes : /api/admin/stats, /api/admin/leads, /api/admin/artisans")
    print(f"⭐ Routes Avis : /api/avis, /api/artisan/avis, /api/artisan/note/<id>")
    try:
        app.run(host='0.0.0.0', port=port, debug=debug)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()

