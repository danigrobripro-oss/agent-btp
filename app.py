"""
BâtiSwift — app.py
Backend Flask avec JWT, port 8000.
Lancer : python app.py
"""
import os, json, requests
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv
import jwt as pyjwt
import anthropic, stripe
from database import db, Artisan, Lead, init_db

load_dotenv()

# ─── APP ────────────────────────────────────────────────────
app = app = Flask(__name__, static_folder='.', static_url_path='')
SECRET_KEY = os.environ.get('SECRET_KEY', 'batiswift-jwt-secret-changez-en-prod')
app.config.update(
    SECRET_KEY               = SECRET_KEY,
    SQLALCHEMY_DATABASE_URI  = os.environ.get('DATABASE_URL', 'sqlite:///batiswift.db'),
    SQLALCHEMY_TRACK_MODIFICATIONS = False,
)

# ─── CORS ───────────────────────────────────────────────────
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'http://localhost:5500')
CORS(app,
     origins=[FRONTEND_URL,'http://127.0.0.1:5500','http://localhost:5500',
              'http://localhost:3000','http://127.0.0.1:3000'],
     allow_headers=['Content-Type','Authorization','X-Requested-With'],
     methods=['GET','POST','PUT','DELETE','OPTIONS'])

init_db(app)

# ─── ROUTE POUR LA PAGE D'ACCUEIL (STATIC FILES) ──────────
@app.route('/')
def serve_index():
    from flask import send_file
    return send_file('index.html')

# ─── SERVICES EXTERNES ──────────────────────────────────────
claude  = anthropic.Anthropic(api_key=os.environ.get('CLAUDE_API_KEY',''))
stripe.api_key = os.environ.get('STRIPE_SECRET_KEY','')
INFOBIP_KEY    = os.environ.get('INFOBIP_API_KEY','')
INFOBIP_URL    = os.environ.get('INFOBIP_BASE_URL','https://api.infobip.com')
INFOBIP_FROM   = os.environ.get('INFOBIP_SENDER','447860099299')

# ─── PROMPT CLAUDE ──────────────────────────────────────────
SYSTEM_PROMPT = """Tu es l'assistant IA de BâtiSwift, plateforme de mise en relation entre clients et artisans BTP.
Qualifie les demandes de façon naturelle, chaleureuse, en français. 2-3 phrases max.
Si ville + problème clairs → qualification_complete:true, sinon pose UNE question.
Ne mentionne JAMAIS le JSON dans ta réponse.
TERMINE TOUJOURS par :
DATA:{"type_travaux":"plomberie|electricite|peinture|maconnerie|chauffage|serrurerie|autre","urgence":"immediate|normale|faible","localisation":"ville ou null","contact":"telephone ou null","description_qualifiee":"résumé","qualification_complete":true|false}"""

# ─── HELPERS ────────────────────────────────────────────────
def make_token(artisan: Artisan) -> str:
    payload = {'artisan_id': artisan.id, 'nom': artisan.nom, 'email': artisan.email,
               'exp': datetime.now(timezone.utc) + timedelta(days=30),
               'iat': datetime.now(timezone.utc)}
    return pyjwt.encode(payload, SECRET_KEY, algorithm='HS256')

def decode_token(token: str) -> dict:
    return pyjwt.decode(token, SECRET_KEY, algorithms=['HS256'])

def require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        auth = request.headers.get('Authorization','')
        if not auth.startswith('Bearer '):
            return jsonify({'error': 'Token manquant. Connectez-vous.'}), 401
        try:
            payload = decode_token(auth[7:])
            request.artisan_id  = payload['artisan_id']
            request.artisan_nom = payload['nom']
        except pyjwt.ExpiredSignatureError:
            return jsonify({'error': 'Session expirée. Reconnectez-vous.'}), 401
        except pyjwt.InvalidTokenError:
            return jsonify({'error': 'Token invalide.'}), 401
        return f(*args, **kwargs)
    return wrapper

def parse_claude(full: str):
    if 'DATA:' in full:
        txt, raw = full.split('DATA:', 1)
        try:    q = json.loads(raw.strip().split('\n')[0])
        except: q = {}
        return txt.strip(), q
    return full.strip(), {}

def whatsapp(to: str, msg: str):
    if not INFOBIP_KEY:
        print(f'[WA simulé→{to}] {msg[:60]}'); return False
    try:
        r = requests.post(f'{INFOBIP_URL}/whatsapp/1/message/text',
            headers={'Authorization': f'App {INFOBIP_KEY}','Content-Type':'application/json'},
            json={'from': INFOBIP_FROM,'to': to,'content':{'text': msg}}, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f'WA error: {e}'); return False

def notify_artisans(lead: Lead):
    for a in Artisan.query.all():
        whatsapp(a.telephone,
            f"🔔 BâtiSwift — Nouveau lead !\n"
            f"📍 {lead.client_ville} | 🔧 {lead.type_travaux} | ⚡ {lead.urgence}\n"
            f"Achetez-le (10€) → {FRONTEND_URL}/dashboard.html")

# ─── SANTÉ ──────────────────────────────────────────────────
@app.route('/api/health')
def health():
    return jsonify({'status':'ok','service':'BâtiSwift','version':'2.0.0','port':8000})

# ─── AUTH ───────────────────────────────────────────────────
@app.route('/api/artisan/register', methods=['POST'])
def register():
    d = request.get_json(silent=True) or {}
    for f in ['nom','email','password','telephone','ville']:
        if not str(d.get(f,'')).strip():
            return jsonify({'error': f'Le champ « {f} » est obligatoire.'}), 400
    email = d['email'].lower().strip()
    if Artisan.query.filter_by(email=email).first():
        return jsonify({'error': 'Cet e-mail est déjà utilisé. Connectez-vous.'}), 409
    if len(d['password']) < 6:
        return jsonify({'error': 'Mot de passe trop court (6 caractères min).'}), 400
    a = Artisan(nom=d['nom'].strip(), email=email,
                telephone=d['telephone'].strip(), ville=d['ville'].strip(),
                rayon=int(d.get('rayon',30)), specialite=d.get('specialite','').strip())
    a.set_password(d['password'])
    db.session.add(a); db.session.commit()
    return jsonify({'success':True,'token': make_token(a),'artisan': a.to_dict(private=True),'message': f'Bienvenue, {a.nom} !'}), 201

@app.route('/api/artisan/login', methods=['POST'])
def login():
    d = request.get_json(silent=True) or {}
    if not d.get('email') or not d.get('password'):
        return jsonify({'error': 'E-mail et mot de passe requis.'}), 400
    a = Artisan.query.filter_by(email=d['email'].lower().strip()).first()
    if not a or not a.check_password(d['password']):
        return jsonify({'error': 'E-mail ou mot de passe incorrect.'}), 401
    return jsonify({'success':True,'token': make_token(a),'artisan': a.to_dict(private=True),'message': f'Bienvenue, {a.nom} !'})

@app.route('/api/me')
@require_auth
def me():
    a = Artisan.query.get(request.artisan_id)
    if not a: return jsonify({'error': 'Compte introuvable.'}), 404
    return jsonify({'authenticated':True,'artisan': a.to_dict(private=True)})

@app.route('/api/artisan/profile', methods=['PUT'])
@require_auth
def update_profile():
    a = Artisan.query.get(request.artisan_id)
    if not a: return jsonify({'error': 'Introuvable.'}), 404
    d = request.get_json(silent=True) or {}
    if d.get('nom'):        a.nom        = d['nom'].strip()
    if d.get('telephone'):  a.telephone  = d['telephone'].strip()
    if d.get('ville'):      a.ville      = d['ville'].strip()
    if d.get('rayon'):      a.rayon      = int(d['rayon'])
    if d.get('specialite'): a.specialite = d['specialite'].strip()
    if d.get('password') and len(d['password']) >= 6: a.set_password(d['password'])
    db.session.commit()
    new_token = make_token(a)
    return jsonify({'success':True,'token': new_token,'artisan': a.to_dict(private=True)})

# ─── IA / AGENT ─────────────────────────────────────────────
@app.route('/api/ask', methods=['POST'])
def ask():
    """Point d'entrée principal pour l'agent IA (clients ET artisans)."""
    d = request.get_json(silent=True) or {}
    message = str(d.get('message', d.get('description','')).strip())
    if not message:
        return jsonify({'error': 'Message vide.'}), 400
    historique = d.get('historique', [])
    messages   = historique + [{'role':'user','content': message}]
    try:
        resp = claude.messages.create(
            model='claude-sonnet-4-20250514', max_tokens=1024,
            system=SYSTEM_PROMPT, messages=messages)
        full = resp.content[0].text
    except Exception as e:
        print(f'Claude error: {e}')
        return jsonify({'response': 'Notre assistant est momentanément indisponible. Décrivez votre problème et nous vous rappelons.','qualification':{},'lead_created':False,'historique': historique})
    text, q = parse_claude(full)
    historique.append({'role':'user','content': message})
    historique.append({'role':'assistant','content': text})
    lead_id = None
    if q.get('qualification_complete') and q.get('localisation'):
        lead = Lead(client_nom=d.get('nom','Anonyme'), client_telephone=d.get('telephone',q.get('contact','')),
                    client_ville=q['localisation'], description=message,
                    type_travaux=q.get('type_travaux','autre'), urgence=q.get('urgence','normale'), statut='disponible')
        lead.set_historique(historique)
        db.session.add(lead); db.session.commit()
        lead_id = lead.id
        try: notify_artisans(lead)
        except: pass
    return jsonify({'response': text,'qualification': q,'historique': historique,'lead_created': lead_id is not None,'lead_id': lead_id})

# Alias pour compatibilité
@app.route('/api/client/request', methods=['POST'])
def client_request():
    # Remappe description → message
    d = request.get_json(silent=True) or {}
    if 'description' in d and 'message' not in d:
        d['message'] = d.pop('description')
    from flask import request as req
    req._cached_json = (d, d)
    return ask()

# ─── LEADS ──────────────────────────────────────────────────
@app.route('/api/leads/available')
def leads_available():
    leads = Lead.query.filter_by(statut='disponible').order_by(Lead.date_creation.desc()).all()
    return jsonify({'leads':[l.to_dict() for l in leads],'total':len(leads)})

@app.route('/api/artisan/leads')
@require_auth
def artisan_leads():
    available = Lead.query.filter_by(statut='disponible').order_by(Lead.date_creation.desc()).all()
    purchased = Lead.query.filter_by(artisan_id=request.artisan_id).order_by(Lead.date_creation.desc()).all()
    return jsonify({'available':[l.to_dict() for l in available],'purchased':[l.to_dict(include_contact=True) for l in purchased]})

@app.route('/api/leads/<int:lead_id>/tag', methods=['POST'])
@require_auth
def add_tag(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead: return jsonify({'error': 'Lead introuvable.'}), 404
    d = request.get_json(silent=True) or {}
    tag = d.get('tag','').strip()
    if tag:
        tags = lead.get_tags()
        if tag not in tags: tags.append(tag)
        lead.set_tags(tags); db.session.commit()
    return jsonify({'success':True,'tags': lead.get_tags()})

# ─── STATS ──────────────────────────────────────────────────
@app.route('/api/stats')
def stats():
    return jsonify({'leads_disponibles': Lead.query.filter_by(statut='disponible').count(),
                    'artisans_inscrits':  Artisan.query.count(),
                    'leads_total':        Lead.query.count(),
                    'leads_vendus':       Lead.query.filter_by(statut='acheté').count()})

# ─── STRIPE ─────────────────────────────────────────────────
@app.route('/api/create-payment-intent', methods=['POST'])
@require_auth
def payment_intent():
    d = request.get_json(silent=True) or {}
    lead_id = d.get('lead_id')
    if not lead_id: return jsonify({'error': 'lead_id manquant.'}), 400
    lead = Lead.query.get(lead_id)
    if not lead: return jsonify({'error': 'Lead introuvable.'}), 404
    if lead.statut != 'disponible': return jsonify({'error': 'Ce lead n\'est plus disponible.'}), 400
    try:
        intent = stripe.PaymentIntent.create(amount=1000, currency='eur',
            metadata={'lead_id': str(lead_id),'artisan_id': str(request.artisan_id)})
        return jsonify({'client_secret': intent.client_secret,
                        'publishable_key': os.environ.get('STRIPE_PUBLISHABLE_KEY','')})
    except Exception as e:
        return jsonify({'error': f'Erreur Stripe : {e}'}), 500

@app.route('/api/webhook/stripe', methods=['POST'])
def stripe_webhook():
    payload = request.data; sig = request.headers.get('Stripe-Signature','')
    secret  = os.environ.get('STRIPE_WEBHOOK_SECRET','')
    try:
        event = (stripe.Webhook.construct_event(payload, sig, secret) if secret
                 else stripe.Event.construct_from(json.loads(payload), stripe.api_key))
    except Exception as e:
        return jsonify({'error': str(e)}), 400
    if event['type'] == 'payment_intent.succeeded':
        intent = event['data']['object']
        lid = intent['metadata'].get('lead_id'); aid = intent['metadata'].get('artisan_id')
        if lid and aid:
            lead = Lead.query.get(int(lid))
            if lead and lead.statut == 'disponible':
                lead.statut = 'acheté'; lead.artisan_id = int(aid)
                lead.stripe_payment_id = intent['id']; db.session.commit()
                a = Artisan.query.get(int(aid))
                if a: whatsapp(a.telephone,
                    f"✅ BâtiSwift — Lead acheté !\n👤 {lead.client_nom}\n📞 {lead.client_telephone}\n📍 {lead.client_ville}\n🔧 {lead.type_travaux}")
    return jsonify({'received': True})

# ─── ADMIN ──────────────────────────────────────────────────
@app.route('/api/admin/leads')
def admin_leads():
    return jsonify([l.to_dict(include_contact=True) for l in Lead.query.order_by(Lead.date_creation.desc()).all()])

@app.route('/api/admin/artisans')
def admin_artisans():
    return jsonify([a.to_dict(private=True) for a in Artisan.query.all()])

# ─── INFOBIP ────────────────────────────────────────────────
@app.route('/api/webhook/infobip', methods=['POST'])
def infobip_webhook():
    try:
        for r in (request.get_json(silent=True) or {}).get('results',[]):
            frm = r.get('from',''); txt = r.get('message',{}).get('text','')
            if frm and txt:
                with app.test_request_context('/api/ask', method='POST', json={'message':txt,'telephone':frm}):
                    res = ask(); data = res.get_json(); whatsapp(frm, data.get('response',''))
    except Exception as e:
        print(f'Infobip webhook: {e}')
    return jsonify({'status':'ok'})

# ─── MAIN ───────────────────────────────────────────────────
if __name__ == '__main__':
    port  = int(os.environ.get('PORT', 8000))
    debug = os.environ.get('FLASK_ENV','development') != 'production'
    print(f'\n🚀 BâtiSwift API → http://localhost:{port}')
    print(f'   Environnement : {"développement" if debug else "production"}')
    print(f'   Base de données : {app.config["SQLALCHEMY_DATABASE_URI"]}\n')
    app.run(host='0.0.0.0', port=port, debug=debug)
