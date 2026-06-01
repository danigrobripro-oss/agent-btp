#!/usr/bin/env python3
# agent.py – BatiSwift avec Infobip (SMS + WhatsApp)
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
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ConversationHandler, ContextTypes
)

from database import (
    init_db, create_lead, append_photos_to_latest_lead, list_available_leads,
    get_artisan_by_token, reserve_lead_for_checkout, fulfill_lead_purchase,
    get_lead, get_artisan_by_telegram, update_artisan_telegram, create_artisan,
    get_artisan_by_email, get_active_subscribers, update_subscription_status
)
from config import (
    TELEGRAM_BOT_TOKEN, PUBLIC_BASE_URL, STRIPE_SECRET_KEY,
    STRIPE_WEBHOOK_SECRET, FLASK_SECRET_KEY, STRIPE_SUBSCRIPTION_PRICE_ID
)

# ---------- Configuration Infobip ----------
INFOBIP_API_KEY = os.getenv("INFOBIP_API_KEY")
INFOBIP_BASE_URL = os.getenv("INFOBIP_BASE_URL")
INFOBIP_SENDER_SMS = os.getenv("INFOBIP_SENDER_SMS", "BatiSwift")
INFOBIP_SENDER_WHATSAPP = os.getenv("INFOBIP_SENDER_WHATSAPP")

def send_sms_client(to_number: str, message: str) -> dict:
    """
    Envoie un SMS via Infobip.
    to_number : numéro international (ex: +33612345678)
    message : texte du SMS
    """
    if not INFOBIP_API_KEY or not INFOBIP_BASE_URL:
        print("❌ Infobip non configuré (clés manquantes)")
        return {"error": "Infobip non configuré"}
    url = f"{INFOBIP_BASE_URL}/sms/2/text/advanced"
    payload = {
        "messages": [
            {
                "from": INFOBIP_SENDER_SMS,
                "destinations": [{"to": to_number}],
                "text": message
            }
        ]
    }
    headers = {
        "Authorization": f"App {INFOBIP_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=10)
        response.raise_for_status()
        print(f"✅ SMS envoyé à {to_number}")
        return response.json()
    except Exception as e:
        print(f"❌ Erreur envoi SMS : {e}")
        return {"error": str(e)}

def send_whatsapp_artisan(to_number: str, summary_text: str) -> dict:
    """
    Envoie un message WhatsApp via Infobip.
    to_number : numéro WhatsApp de l'artisan (au format international)
    summary_text : texte du résumé
    """
    if not INFOBIP_API_KEY or not INFOBIP_BASE_URL or not INFOBIP_SENDER_WHATSAPP:
        print("❌ Infobip WhatsApp non configuré")
        return {"error": "Infobip WhatsApp non configuré"}
    url = f"{INFOBIP_BASE_URL}/whatsapp/1/message/text"
    payload = {
        "from": INFOBIP_SENDER_WHATSAPP,
        "to": to_number,
        "text": summary_text
    }
    headers = {
        "Authorization": f"App {INFOBIP_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=10)
        response.raise_for_status()
        print(f"✅ WhatsApp envoyé à {to_number}")
        return response.json()
    except Exception as e:
        print(f"❌ Erreur envoi WhatsApp : {e}")
        return {"error": str(e)}

# ---------- Configuration Stripe & Flask ----------
stripe.api_key = STRIPE_SECRET_KEY
PORT = int(os.getenv("PORT", 8000))
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://batiflash.onrender.com")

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

SYSTEM_PROMPT = """Tu es Bati, l'assistant virtuel de BatiSwift (plateforme BTP).
Règles :
1. Sois poli et rassurant.
2. Demande systématiquement : localisation, type d'urgence, type de travaux.
3. Si urgence, dis que tu préviens l'artisan immédiatement.
4. Pour un devis, propose un créneau de rappel ou envoi de photos.
5. Réponds en français, concis, sans balises."""

# ---------- Flask ----------
flask_app = Flask(__name__)
CORS(flask_app, origins=["https://batiflash.onrender.com"])
flask_app.secret_key = FLASK_SECRET_KEY

def get_artisan_from_request():
    token = None
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        token = auth_header[7:]
    if not token:
        token = request.args.get('token')
    if not token:
        return None
    return get_artisan_by_token(token)

@flask_app.route('/')
def health():
    return "OK - BatiSwift API"

@flask_app.route('/api/leads/available')
def api_available_leads():
    leads = list_available_leads()
    return jsonify(leads)

@flask_app.route('/api/artisan/me')
def artisan_me():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'id': artisan['id'], 'name': artisan['name'], 'email': artisan['email']})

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
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'eur',
                    'unit_amount': lead['price_cents'],
                    'product_data': {'name': f"Lead BatiSwift - {lead['trade_type']}"},
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url=f"{FRONTEND_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/artisan-dashboard.html",
            metadata={'lead_id': lead_id, 'artisan_id': artisan['id']}
        )
        reserve_lead_for_checkout(lead_id, artisan['id'], checkout_session.id)
        return jsonify({'sessionId': checkout_session.id, 'url': checkout_session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscribe', methods=['POST'])
def subscribe():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    try:
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{'price': STRIPE_SUBSCRIPTION_PRICE_ID, 'quantity': 1}],
            mode='subscription',
            success_url=f"{FRONTEND_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/artisan-dashboard.html",
            metadata={'artisan_id': artisan['id']}
        )
        return jsonify({'sessionId': checkout_session.id, 'url': checkout_session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscription/status', methods=['GET'])
def subscription_status():
    artisan = get_artisan_from_request()
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'active': bool(artisan.get('subscription_active', 0))})

@flask_app.route('/stripe-webhook', methods=['POST'])
def stripe_webhook():
    import logging
    logging.basicConfig(level=logging.INFO)
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return '', 400
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        if session.get('mode') == 'subscription':
            artisan_id = session['metadata'].get('artisan_id')
            if artisan_id:
                update_subscription_status(int(artisan_id), True, session.get('subscription'))
        elif session.get('mode') == 'payment':
            lead_id = session['metadata'].get('lead_id')
            artisan_id = session['metadata'].get('artisan_id')
            if lead_id and artisan_id:
                fulfill_lead_purchase(int(lead_id), int(artisan_id), session.get('payment_intent'))
    elif event['type'] == 'customer.subscription.deleted':
        sub = event['data']['object']
        from database import get_db
        with get_db() as conn:
            row = conn.execute("SELECT id FROM artisans WHERE stripe_subscription_id = ?", (sub['id'],)).fetchone()
            if row:
                update_subscription_status(row['id'], False)
    return '', 200

@flask_app.route('/api/artisan/register', methods=['POST'])
def register_artisan():
    data = request.get_json()
    name = data.get('name')
    email = data.get('email')
    phone = data.get('phone')
    trade = data.get('trade')
    if not name or not email:
        return jsonify({'error': 'Nom et email sont requis'}), 400
    existing = get_artisan_by_email(email)
    if existing:
        dashboard_url = f"{FRONTEND_URL}/artisan-dashboard.html?token={existing['auth_token']}"
        return jsonify({'error': 'Email déjà inscrit', 'dashboard_url': dashboard_url}), 409
    artisan = create_artisan(
        name=name,
        phone=phone,
        email=email,
        telegram_user_id=None,
        telegram_chat_id=None
    )
    dashboard_url = f"{FRONTEND_URL}/artisan-dashboard.html?token={artisan['auth_token']}"
    return jsonify({'success': True, 'dashboard_url': dashboard_url, 'token': artisan['auth_token']})

# ---------- Détection d'appel manqué (webhook Infobip) ----------
@flask_app.route('/voice/missed', methods=['POST'])
def handle_missed_call():
    """
    Reçoit les webhooks d'appel manqué depuis Infobip (si vous utilisez leur service Voice).
    Structure du payload à adapter selon la doc Infobip.
    """
    data = request.json or {}
    from_number = data.get('from') or request.form.get('From')
    print(f"📞 Appel manqué de {from_number}")

    if from_number:
        message = "Bonjour, vous avez tenté de joindre un artisan. Décrivez votre besoin par SMS ou via Telegram : https://t.me/my_artisan_bot"
        send_sms_client(from_number, message)
    return jsonify({"status": "ok"}), 200

# ---------- Lancement du serveur Flask ----------
def run_flask():
    flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

threading.Thread(target=run_flask, daemon=True).start()

# ---------- Bot Telegram (partie conversationnelle) ----------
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
            "👋 Bonjour ! Je suis Bati, l'assistant BatiSwift.\nDécrivez votre besoin (type de travaux, localisation, urgence, budget)."
        )
        return

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    print(f"📨 Message de {user_name} (ID {user_id}) : {user_message}")

    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=300,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}]
        )
        ai_answer = response.content[0].text
    except Exception as e:
        print(f"❌ Erreur Claude : {e}")
        ai_answer = "⚠️ Problème technique. L'artisan vous rappelle bientôt."

    await update.message.reply_text(ai_answer)

    # Horodatage
    try:
        from zoneinfo import ZoneInfo
        now_paris = update.message.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Paris"))
    except ImportError:
        now_paris = update.message.date + timedelta(hours=2)
    horodatage = now_paris.strftime('%d/%m/%Y %H:%M')

    # Envoi du résumé aux artisans abonnés (Telegram)
    resume = (
        f"📋 **Nouveau message client**\n"
        f"👤 Client : {user_name} (ID: {user_id})\n"
        f"💬 Message : {user_message}\n"
        f"🤖 Réponse Bati : {ai_answer}\n"
        f"🕒 {horodatage}"
    )
    for chat_id in get_active_subscribers():
        try:
            await context.bot.send_message(chat_id=chat_id, text=resume)
        except Exception as e:
            print(f"Erreur envoi résumé Telegram à {chat_id} : {e}")

    # Optionnel : envoi WhatsApp aux artisans abonnés (si numéro WhatsApp renseigné)
    # Récupérer le numéro WhatsApp de l'artisan (à stocker dans la base)
    # Pour l'exemple, on suppose un champ whatsapp_number dans la table artisans.
    # Vous devrez étendre la base et la fonction get_active_subscribers_with_whatsapp()
    # Exemple :
    # for artisan in get_active_subscribers_with_whatsapp():
    #     send_whatsapp_artisan(artisan['whatsapp_number'], resume)

    # Enregistrement du lead
    lead_id = create_lead(
        client_telegram_id=user_id,
        trade_type="Non précisé",
        location_city=None,
        budget_min=None,
        budget_max=None,
        urgency="normal",
        description=user_message,
        client_name=user_name,
        client_phone=None,
        photo_urls=[]
    )
    print(f"📝 Lead enregistré : #{lead_id}")

async def collect_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
        user_id = update.effective_user.id
        append_photos_to_latest_lead(user_id, [file_id])
        await update.message.reply_text("📸 Photo reçue, merci !")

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
    print("🚀 Bot BatiSwift démarré (Claude + SQLite + Stripe + Infobip)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
