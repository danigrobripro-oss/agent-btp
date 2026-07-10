#!/usr/bin/env python3
# agent.py – BatiSwift : assistant technique universel (sans logique financière)
import os
import threading
import anthropic
import stripe
import requests
from dotenv import load_dotenv
load_dotenv()
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
from flask_cors import CORS
from telegram import Update, Bot
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ConversationHandler, ContextTypes
)

# Modules internes
from database import (
    init_db, create_lead, append_photos_to_latest_lead, list_available_leads,
    get_artisan_by_token, reserve_lead_for_checkout, fulfill_lead_purchase,
    get_lead, get_artisan_by_telegram, update_artisan_telegram, create_artisan,
    get_artisan_by_email, get_active_subscribers, update_subscription_status,
    get_db, get_artisan_zones, set_artisan_zones,
    update_lead_status, add_lead_note, update_lead_temps_reel
)
from config import (
    TELEGRAM_BOT_TOKEN, PUBLIC_BASE_URL, STRIPE_SECRET_KEY,
    STRIPE_WEBHOOK_SECRET, FLASK_SECRET_KEY, STRIPE_SUBSCRIPTION_PRICE_ID
)

# ---------- Infobip ----------
INFOBIP_API_KEY = os.getenv("INFOBIP_API_KEY")
INFOBIP_BASE_URL = os.getenv("INFOBIP_BASE_URL")
INFOBIP_SENDER_SMS = os.getenv("INFOBIP_SENDER_SMS", "BatiSwift")
INFOBIP_SENDER_WHATSAPP = os.getenv("INFOBIP_SENDER_WHATSAPP")

# ---------- Traduction ----------
TRANSLATION_API_KEY = os.getenv("TRANSLATION_API_KEY")  # DeepL ou Google Translate
DEFAULT_LANGUAGE = os.getenv("DEFAULT_LANGUAGE", "fr")

def translate_text(text, target_lang="fr"):
    """Traduit un texte vers la langue cible (placeholder)."""
    if not TRANSLATION_API_KEY:
        return text
    # Intégration avec DeepL ou Google Translate
    # Exemple avec DeepL (API payante) :
    # url = "https://api.deepl.com/v2/translate"
    # params = {"auth_key": TRANSLATION_API_KEY, "text": text, "target_lang": target_lang}
    # response = requests.post(url, data=params)
    # return response.json()["translations"][0]["text"]
    return text  # À remplacer par une vraie implémentation

# ---------- Prix fixe des leads ----------
LEAD_PRICE_CENTS = 1000  # 10 € universel

def send_sms(to_number: str, message: str) -> dict:
    if not INFOBIP_API_KEY or not INFOBIP_BASE_URL:
        return {"error": "Infobip non configuré"}
    url = f"{INFOBIP_BASE_URL}/sms/2/text/advanced"
    payload = {
        "messages": [{
            "from": INFOBIP_SENDER_SMS,
            "destinations": [{"to": to_number}],
            "text": message
        }]
    }
    headers = {"Authorization": f"App {INFOBIP_API_KEY}", "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        r.raise_for_status()
        print(f"✅ SMS envoyé à {to_number}")
        return r.json()
    except Exception as e:
        print(f"❌ Erreur SMS : {e}")
        return {"error": str(e)}

def send_whatsapp(to_number: str, text: str) -> dict:
    if not INFOBIP_API_KEY or not INFOBIP_BASE_URL or not INFOBIP_SENDER_WHATSAPP:
        return {"error": "WhatsApp non configuré"}
    url = f"{INFOBIP_BASE_URL}/whatsapp/1/message/text"
    payload = {"from": INFOBIP_SENDER_WHATSAPP, "to": to_number, "text": text}
    headers = {"Authorization": f"App {INFOBIP_API_KEY}", "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        r.raise_for_status()
        print(f"✅ WhatsApp envoyé à {to_number}")
        return r.json()
    except Exception as e:
        print(f"❌ Erreur WhatsApp : {e}")
        return {"error": str(e)}

# ---------- Stripe & Flask ----------
stripe.api_key = STRIPE_SECRET_KEY
PORT = int(os.getenv("PORT", 8000))
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://batiswift.onrender.com")

init_db()

# ---------- Claude ----------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    raise RuntimeError("ANTHROPIC_API_KEY manquante")
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
MODEL_NAME = "claude-sonnet-4-20250514"

try:
    client.messages.create(model=MODEL_NAME, max_tokens=5, messages=[{"role": "user", "content": "ping"}])
    print("✅ Claude API OK")
except Exception as e:
    print(f"❌ Claude API erreur au démarrage : {e}")

SYSTEM_PROMPT = """Tu es Bati, l'assistant virtuel de BatiSwift, une plateforme d’accompagnement technique pour artisans du BTP.

**Règles :**
1. Sois poli, rassurant, professionnel et technique.
2. Demande systématiquement :
   - Localisation (ville, pays)
   - Type de travaux
   - Urgence (urgent / normal / pas pressé)
   - Surface estimée (en m²)
   - Description technique du problème
3. Ne demande JAMAIS le budget ou le prix.
4. Si c’est une urgence, dis que tu préviens l’artisan immédiatement.
5. Pour un devis, propose un créneau de rappel et demande 1‑2 photos.
6. Réponds en français, concis, sans balises.
7. À la fin, ajoute une balise de priorité : [🚨 URGENCE] ou [📅 DEVIS].

**Génération du brief technique :**
À la fin de la conversation, génère un résumé structuré pour l’artisan :
- Nature du problème
- Tâches à accomplir
- Surface estimée
- Check-list quantitative (ex: "Prévoir environ 10L de peinture pour 30m²")
- Temps estimé (ex: 4h)

Ne mentionne jamais de prix ou de coût."""

# ---------- Flask ----------
flask_app = Flask(__name__)
CORS(flask_app, origins=["https://batiswift.onrender.com", "https://batiflash.onrender.com"])
flask_app.secret_key = FLASK_SECRET_KEY

def get_artisan_from_request():
    token = request.headers.get('Authorization', '').replace('Bearer ', '') or request.args.get('token')
    if not token:
        return None
    return get_artisan_by_token(token)

# ---------- Routes API ----------
@flask_app.route('/')
def health():
    return "OK - BatiSwift API"

@flask_app.route('/api/leads/available')
def api_available_leads():
    return jsonify(list_available_leads())

@flask_app.route('/api/artisan/me')
def artisan_me():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    zones = get_artisan_zones(artisan['id'])
    return jsonify({
        'id': artisan['id'],
        'name': artisan['name'],
        'email': artisan['email'],
        'phone': artisan.get('artisan_phone', ''),
        'whatsapp': artisan.get('artisan_whatsapp', ''),
        'zones': zones,
        'auto_relance': bool(artisan.get('auto_relance', 0)),
        'language': artisan.get('language', 'fr')
    })

@flask_app.route('/api/leads/purchase', methods=['POST'])
def purchase_lead():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    lead_id = data.get('lead_id')
    lead = get_lead(lead_id)
    if not lead or lead['status'] != 'available':
        return jsonify({'error': 'Lead non disponible'}), 400
    try:
        checkout = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'eur',
                    'unit_amount': LEAD_PRICE_CENTS,
                    'product_data': {'name': f"Lead BatiSwift - {lead['trade_type']}"}
                },
                'quantity': 1
            }],
            mode='payment',
            success_url=f"{FRONTEND_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/artisan-dashboard.html",
            metadata={'lead_id': lead_id, 'artisan_id': artisan['id']}
        )
        reserve_lead_for_checkout(lead_id, artisan['id'], checkout.id)
        return jsonify({'sessionId': checkout.id, 'url': checkout.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscribe', methods=['POST'])
def subscribe():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    try:
        checkout = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{'price': STRIPE_SUBSCRIPTION_PRICE_ID, 'quantity': 1}],
            mode='subscription',
            success_url=f"{FRONTEND_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/artisan-dashboard.html",
            metadata={'artisan_id': artisan['id']}
        )
        return jsonify({'sessionId': checkout.id, 'url': checkout.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscription/status', methods=['GET'])
def subscription_status():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'active': bool(artisan.get('subscription_active', 0))})

@flask_app.route('/api/artisan/settings', methods=['GET'])
def get_settings():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    zones = get_artisan_zones(artisan['id'])
    return jsonify({
        'phone': artisan.get('artisan_phone', ''),
        'whatsapp': artisan.get('artisan_whatsapp', ''),
        'auto_relance': bool(artisan.get('auto_relance', 0)),
        'zones': zones,
        'name': artisan['name'],
        'language': artisan.get('language', 'fr')
    })

@flask_app.route('/api/artisan/settings', methods=['POST'])
def update_settings():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    with get_db() as conn:
        conn.execute(
            "UPDATE artisans SET artisan_phone = ?, artisan_whatsapp = ?, auto_relance = ?, language = ? WHERE id = ?",
            (data.get('phone', ''), data.get('whatsapp', ''), 1 if data.get('auto_relance') else 0, data.get('language', 'fr'), artisan['id'])
        )
    set_artisan_zones(artisan['id'], data.get('zones', []))
    return jsonify({'success': True})

@flask_app.route('/api/artisan/login', methods=['POST'])
def artisan_login():
    data = request.get_json()
    email = data.get('email')
    if not email:
        return jsonify({'error': 'Email requis'}), 400
    artisan = get_artisan_by_email(email)
    if not artisan:
        return jsonify({'error': 'Email non trouvé'}), 404
    return jsonify({'token': artisan['auth_token'], 'success': True})

# ========== GESTION DES LEADS (STATUT, NOTES, TEMPS) ==========
@flask_app.route('/api/leads/<int:lead_id>/status', methods=['PUT'])
def update_lead_statut(lead_id):
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    statut = data.get('statut')
    if statut not in ['nouveau', 'contacté', 'devis_envoyé', 'signé', 'perdu']:
        return jsonify({'error': 'Statut invalide'}), 400
    update_lead_status(lead_id, statut)
    return jsonify({'success': True})

@flask_app.route('/api/leads/<int:lead_id>/note', methods=['POST'])
def add_lead_note_route(lead_id):
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    note = data.get('note')
    if not note:
        return jsonify({'error': 'Note vide'}), 400
    add_lead_note(lead_id, note)
    return jsonify({'success': True})

@flask_app.route('/api/leads/<int:lead_id>/temps', methods=['POST'])
def update_lead_temps(lead_id):
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    temps_reel = data.get('temps_reel')
    if temps_reel is None:
        return jsonify({'error': 'Temps requis'}), 400
    update_lead_temps_reel(lead_id, temps_reel)
    return jsonify({'success': True})

# ---------- INFOBIP WEBHOOKS ----------
@flask_app.route('/voice/missed', methods=['POST'])
def handle_missed_call():
    from_number = request.json.get('from') or request.form.get('From')
    print(f"📞 Appel manqué de {from_number}")
    if from_number:
        send_sms(from_number, "Bonjour, vous avez tenté de joindre un artisan. Décrivez votre besoin par SMS ou sur Telegram : https://t.me/my_artisan_bot")
    return jsonify({"status": "ok"}), 200

@flask_app.route('/sms/inbound', methods=['POST'])
def handle_inbound_sms():
    data = request.json or {}
    from_number = data.get('from') or data.get('sender')
    text = data.get('text') or data.get('message')
    print(f"📨 SMS reçu de {from_number} : {text}")

    if not from_number or not text:
        return jsonify({"status": "error", "reason": "missing fields"}), 400

    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=500,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": text}]
        )
        ai_answer = response.content[0].text
        urgency_tag = "urgent" if "[🚨" in ai_answer else "normal"
    except Exception as e:
        print(f"❌ Erreur Claude SMS : {e}")
        ai_answer = "⚠️ Problème technique. L'artisan vous rappelle bientôt."
        urgency_tag = "normal"

    send_sms(from_number, ai_answer)

    # Extraction des infos techniques (à améliorer avec un parser)
    surface = "Non précisée"
    materiau = "Non précisé"
    temps = "Non estimé"

    lead_id = create_lead(
        client_phone=from_number,
        description=text,
        urgency=urgency_tag,
        trade_type="Non précisé",
        surface_estimee=surface,
        materiau_checklist=materiau,
        temps_estime=temps
    )
    print(f"📝 Lead SMS enregistré : #{lead_id}")

    # Notifier les artisans abonnés
    subscribers = get_active_subscribers()
    resume = (
        f"📋 **Nouveau client (SMS)**\n"
        f"📞 Tél : {from_number}\n"
        f"💬 Message : {text}\n"
        f"🤖 Réponse Bati : {ai_answer}\n"
        f"🕒 {datetime.now().strftime('%d/%m/%Y %H:%M')}"
    )
    for artisan_id in subscribers:
        artisan = get_artisan_by_id(artisan_id)
        if not artisan:
            continue
        if artisan.get('telegram_chat_id'):
            import asyncio
            asyncio.create_task(send_telegram_message(artisan['telegram_chat_id'], resume))
        if artisan.get('artisan_whatsapp'):
            send_whatsapp(artisan['artisan_whatsapp'], resume)

    return jsonify({"status": "ok"}), 200

async def send_telegram_message(chat_id: int, text: str):
    from telegram import Bot
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception as e:
        print(f"Erreur envoi Telegram à {chat_id} : {e}")

# ---------- RELANCE AUTOMATIQUE ----------
def run_relance():
    import asyncio
    from telegram import Bot as TGBot

    async def relancer():
        bot = TGBot(token=TELEGRAM_BOT_TOKEN)
        while True:
            try:
                with get_db() as conn:
                    trois_jours = datetime.now() - timedelta(days=3)
                    rows = conn.execute(
                        "SELECT id, client_telegram_id, client_phone, description FROM leads "
                        "WHERE status = 'available' AND created_at < ? AND (relance_envoyee IS NULL OR relance_envoyee = 0)",
                        (trois_jours.isoformat(),)
                    ).fetchall()
                    for row in rows:
                        lead = dict(row)
                        message = "👷 Bonjour ! Bati ici, de la part de l'artisan. Vous aviez demandé un devis il y a quelques jours. Souhaitez-vous qu'on le relance ou que l'on précise certains points ?"
                        if lead.get('client_telegram_id'):
                            try:
                                await bot.send_message(chat_id=lead['client_telegram_id'], text=message)
                                print(f"📨 Relance Telegram envoyée pour lead #{lead['id']}")
                            except Exception as e:
                                print(f"❌ Erreur envoi relance Telegram lead #{lead['id']}: {e}")
                        conn.execute("UPDATE leads SET relance_envoyee = 1 WHERE id = ?", (lead['id'],))
                    conn.commit()
            except Exception as e:
                print(f"❌ Erreur dans le thread de relance : {e}")
            await asyncio.sleep(3600)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(relancer())

relance_thread = threading.Thread(target=run_relance, daemon=True)
relance_thread.start()

# ---------- Lancement Flask ----------
def run_flask():
    flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

threading.Thread(target=run_flask, daemon=True).start()

# ---------- Bot Telegram ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if args and args[0] == "artisan":
        user = update.effective_user
        existing = get_artisan_by_telegram(user.id)
        if existing:
            update_artisan_telegram(existing["id"], user.id, update.effective_chat.id)
            await update.message.reply_text(
                f"Bienvenue {existing['name']} ! Votre espace pro : {FRONTEND_URL}/artisan-dashboard.html?token={existing['auth_token']}"
            )
            return ConversationHandler.END
        context.user_data['artisan_reg'] = True
        await update.message.reply_text("👷 Inscription artisan BatiSwift\nQuel est votre nom / raison sociale ?")
        return "ARTISAN_NAME"
    else:
        await update.message.reply_text(
            "👋 Bonjour ! Je suis Bati, l'assistant BatiSwift.\nDécrivez votre besoin (type de travaux, localisation, urgence, surface estimée)."
        )
        return

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    print(f"📨 Message Telegram de {user_name} (ID {user_id}) : {user_message}")

    # Traduction automatique du message (si configuré)
    translated_message = translate_text(user_message, DEFAULT_LANGUAGE)
    if translated_message != user_message:
        print(f"🌍 Traduit en {DEFAULT_LANGUAGE} : {translated_message}")

    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=500,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": translated_message}]
        )
        ai_answer = response.content[0].text
        urgency_tag = "urgent" if "[🚨" in ai_answer else "normal"
    except Exception as e:
        print(f"❌ Erreur Claude : {e}")
        ai_answer = "⚠️ Problème technique. L'artisan vous rappelle bientôt."
        urgency_tag = "normal"

    await update.message.reply_text(ai_answer)

    # Horodatage
    try:
        from zoneinfo import ZoneInfo
        now_paris = update.message.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Paris"))
    except ImportError:
        now_paris = update.message.date + timedelta(hours=2)
    horodatage = now_paris.strftime('%d/%m/%Y %H:%M')

    # Génération du brief technique (extraction)
    surface = "Non précisée"
    materiau = "Non précisé"
    temps = "Non estimé"
    # À améliorer avec un parser plus robuste

    # Résumé pour les artisans abonnés
    resume = (
        f"📋 **Nouveau message client Telegram**\n"
        f"👤 Client : {user_name} (ID: {user_id})\n"
        f"💬 Message : {user_message}\n"
        f"🤖 Réponse Bati : {ai_answer}\n"
        f"🕒 {horodatage}\n"
        f"📐 Surface estimée : {surface}\n"
        f"🔧 Matériaux : {materiau}\n"
        f"⏱️ Temps estimé : {temps}"
    )
    for subscriber in get_active_subscribers():
        artisan = get_artisan_by_id(subscriber)
        if not artisan:
            continue
        if artisan.get('telegram_chat_id'):
            await context.bot.send_message(chat_id=artisan['telegram_chat_id'], text=resume)
        if artisan.get('artisan_whatsapp'):
            send_whatsapp(artisan['artisan_whatsapp'], resume)

    lead_id = create_lead(
        client_telegram_id=user_id,
        trade_type="Non précisé",
        description=user_message,
        client_name=user_name,
        urgency=urgency_tag,
        surface_estimee=surface,
        materiau_checklist=materiau,
        temps_estime=temps
    )
    print(f"📝 Lead enregistré : #{lead_id}")

async def collect_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
        user_id = update.effective_user.id
        append_photos_to_latest_lead(user_id, [file_id])
        await update.message.reply_text("📸 Photo reçue, merci !")

# ---------- Inscription artisan via Telegram ----------
async def artisan_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['artisan_name'] = update.message.text
    await update.message.reply_text("Votre numéro de téléphone professionnel ?")
    return "ARTISAN_PHONE"

async def artisan_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['artisan_phone'] = update.message.text
    await update.message.reply_text("Votre email professionnel ?")
    return "ARTISAN_EMAIL"

async def artisan_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = update.message.text
    user = update.effective_user
    chat = update.effective_chat
    artisan = create_artisan(
        name=context.user_data.get('artisan_name', user.first_name),
        phone=context.user_data.get('artisan_phone'),
        email=email,
        telegram_user_id=user.id,
        telegram_chat_id=chat.id
    )
    await update.message.reply_text(
        f"✅ Inscription réussie !\nVotre espace pro : {FRONTEND_URL}/artisan-dashboard.html?token={artisan['auth_token']}"
    )
    context.user_data.clear()
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Annulé.")
    return ConversationHandler.END

async def pro_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.args = ["artisan"]
    return await start(update, context)

artisan_conv = ConversationHandler(
    entry_points=[CommandHandler("pro", pro_command)],
    states={
        "ARTISAN_NAME": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_name)],
        "ARTISAN_PHONE": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_phone)],
        "ARTISAN_EMAIL": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_email)],
    },
    fallbacks=[CommandHandler("cancel", cancel)],
)

if __name__ == "__main__":
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(artisan_conv)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.PHOTO, collect_photo))
    print("🚀 Bot BatiSwift démarré (Claude + SQLite + Stripe + Infobip + WhatsApp + Relance + Traduction)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
