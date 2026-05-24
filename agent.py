#!/usr/bin/env python3
# agent.py – Version optimisée (BatiFlash)
import os
import json
import threading
import anthropic
import stripe
from dotenv import load_dotenv
load_dotenv()
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ConversationHandler, ContextTypes
)

# ---------- Modules internes ----------
from database import (
    init_db, create_lead, append_photos_to_latest_lead, list_available_leads,
    get_artisan_by_token, reserve_lead_for_checkout, fulfill_lead_purchase,
    get_lead, get_artisan_by_telegram, update_artisan_telegram, create_artisan,
    get_artisan_by_email                          # ← import ajouté
)
from config import (
    TELEGRAM_BOT_TOKEN, PUBLIC_BASE_URL, STRIPE_SECRET_KEY,
    STRIPE_WEBHOOK_SECRET, FLASK_SECRET_KEY
)

# ---------- Configuration ----------
stripe.api_key = STRIPE_SECRET_KEY
PORT = int(os.getenv("PORT", 8000))
ARTISAN_CHAT_ID = int(os.getenv("7046098151", 0))

# ---------- Base de données ----------
init_db()

# ---------- Client Claude ----------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    raise RuntimeError("ANTHROPIC_API_KEY manquante")
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
MODEL_NAME = "claude-3-5-sonnet-20241022"  # ou claude-sonnet-4-20250514

# === TEST DE L'API CLAUDE AU DÉMARRAGE ===
try:
    test_response = client.messages.create(
        model=MODEL_NAME,
        max_tokens=5,
        messages=[{"role": "user", "content": "ping"}]
    )
    print("✅ Claude API OK (test réussi)")
except Exception as e:
    print(f"❌ Claude API erreur au démarrage : {e}")
    # Ne pas interrompre le bot, mais l'erreur sera loggée

# Prompt système – remplacement de Sarah par Bati
SYSTEM_PROMPT = """Tu es Bati, l'assistant virtuel de BatiFlash (plateforme BTP).
Règles :
1. Sois poli et rassurant.
2. Demande systématiquement : localisation, type d'urgence, type de travaux.
3. Si urgence, dis que tu préviens l'artisan immédiatement.
4. Pour un devis, propose un créneau de rappel ou envoi de photos.
5. Réponds en français, concis, sans balises."""

# ---------- Flask (API Stripe + dashboard) ----------
flask_app = Flask(__name__)
flask_app.secret_key = FLASK_SECRET_KEY

@flask_app.route('/')
def health():
    return "OK - BatiFlash API"

@flask_app.route('/api/leads/available')
def api_available_leads():
    leads = list_available_leads()
    return jsonify(leads)

@flask_app.route('/api/leads/purchase', methods=['POST'])
def purchase_lead():
    data = request.get_json()
    lead_id = data.get('lead_id')
    artisan_token = request.headers.get('Authorization', '').replace('Bearer ', '')
    artisan = get_artisan_by_token(artisan_token)
    if not artisan:
        return jsonify({'error': 'Non autorisé'}), 401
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
                    'product_data': {'name': f"Lead BatiFlash - {lead['trade_type']}"},
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url = f"{PUBLIC_BASE_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url = f"{PUBLIC_BASE_URL}/artisan-dashboard.html",
            metadata={'lead_id': lead_id, 'artisan_id': artisan['id']}
        )
        reserve_lead_for_checkout(lead_id, artisan['id'], checkout_session.id)
        return jsonify({'sessionId': checkout_session.id, 'url': checkout_session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/stripe-webhook', methods=['POST'])
def stripe_webhook():
    import logging
    logging.basicConfig(level=logging.INFO)
    logging.info("📡 Requête POST reçue sur /stripe-webhook")
    logging.info(f"Headers: {request.headers}")
    
    payload = request.get_data(as_text=True)
    logging.info(f"Payload brut (100 premiers caractères) : {payload[:100]}")
    sig_header = request.headers.get('Stripe-Signature')
    
    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, STRIPE_WEBHOOK_SECRET
        )
    except ValueError as e:
        logging.error(f"❌ Payload invalide : {e}")
        return "Invalid payload", 400
    except stripe.error.SignatureVerificationError as e:
        logging.error(f"❌ Signature invalide (vérifie STRIPE_WEBHOOK_SECRET) : {e}")
        return "Invalid signature", 400

    logging.info(f"✅ Événement reçu : {event['type']} - ID: {event['id']}")
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        lead_id = session['metadata'].get('lead_id')
        artisan_id = session['metadata'].get('artisan_id')
        if lead_id and artisan_id:
            fulfill_lead_purchase(int(lead_id), int(artisan_id), session.get('payment_intent'))
            logging.info(f"💰 Lead #{lead_id} marqué comme vendu pour artisan #{artisan_id}")
    return '', 200

# ========== ROUTE D'INSCRIPTION ARTISAN (depuis site web) ==========
@flask_app.route('/api/artisan/register', methods=['POST'])
def register_artisan():
    data = request.get_json()
    name = data.get('name')
    email = data.get('email')
    phone = data.get('phone')
    trade = data.get('trade')
    zone = data.get('zone')  # non utilisé directement

    if not name or not email:
        return jsonify({'error': 'Nom et email sont requis'}), 400

    existing = get_artisan_by_email(email)
    if existing:
        dashboard_url = f"{PUBLIC_BASE_URL}/artisan-dashboard.html?token={existing['auth_token']}"
        return jsonify({'error': 'Cet email est déjà inscrit', 'dashboard_url': dashboard_url}), 409

    artisan = create_artisan(
        name=name,
        phone=phone,
        email=email,
        telegram_user_id=None,
        telegram_chat_id=None
    )
    dashboard_url = f"{PUBLIC_BASE_URL}/artisan-dashboard.html?token={artisan['auth_token']}"
    return jsonify({
        'success': True,
        'dashboard_url': dashboard_url,
        'token': artisan['auth_token'],
        'message': 'Inscription réussie'
    })

# ---------- Lancement du serveur Flask dans un thread ----------
def run_flask():
    flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

threading.Thread(target=run_flask, daemon=True).start()

# ---------- Fonctions du bot Telegram ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if args and args[0] == "artisan":
        # Inscription artisan via Telegram (commande /start artisan)
        user = update.effective_user
        existing = get_artisan_by_telegram(user.id)
        if existing:
            update_artisan_telegram(existing["id"], user.id, update.effective_chat.id)
            await update.message.reply_text(
                f"Bienvenue {existing['name']} ! Votre espace pro : {PUBLIC_BASE_URL}/artisan-dashboard.html?token={existing['auth_token']}"
            )
            return ConversationHandler.END
        context.user_data['artisan_reg'] = True
        await update.message.reply_text("👷 Inscription artisan BatiFlash\nQuel est votre nom / raison sociale ?")
        return "ARTISAN_NAME"
    else:
        # Client normal
        await update.message.reply_text(
            "👋 Bonjour ! Je suis Bati, l'assistant BatiFlash.\nDécrivez votre besoin (type de travaux, localisation, urgence, budget)."
        )
        return

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    print(f"📨 Message de {user_name} (ID {user_id}) : {user_message}")

    # Afficher le début de la clé API pour vérifier qu'elle est chargée
    print(f"🔑 Clé API Anthropic utilisée : {ANTHROPIC_API_KEY[:20]}...")

    # Appel à Claude
    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=300,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}]
        )
        ai_answer = response.content[0].text
    except Exception as e:
        import traceback
        print(f"❌ Erreur Claude détaillée : {e}")
        traceback.print_exc()
        ai_answer = "⚠️ Problème technique. L'artisan vous rappelle bientôt."

    await update.message.reply_text(ai_answer)

    # Horodatage corrigé (Europe/Paris)
    try:
        from zoneinfo import ZoneInfo
        now_paris = update.message.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Paris"))
    except ImportError:
        # Fallback si zoneinfo absent (Python < 3.9)
        now_paris = update.message.date + timedelta(hours=2)
    horodatage = now_paris.strftime('%d/%m/%Y %H:%M')

    # Résumé pour l'artisan (si un ID est configuré)
    if ARTISAN_CHAT_ID:
        resume = (
            f"📋 **Nouveau message client**\n"
            f"👤 Client : {user_name} (ID: {user_id})\n"
            f"💬 Message : {user_message}\n"
            f"🤖 Réponse Bati : {ai_answer}\n"
            f"🕒 {horodatage}"
        )
        try:
            await context.bot.send_message(chat_id=ARTISAN_CHAT_ID, text=resume)
        except Exception as e:
            print(f"Erreur envoi résumé : {e}")

    # Enregistrement du lead dans SQLite (toujours)
    lead_id = create_lead(
        client_telegram_id=user_id,
        trade_type="Non précisé",   # pourrait être amélioré avec une reconnaissance plus fine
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

# ---------- Handlers pour l'inscription artisan via Telegram ----------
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
        f"✅ Inscription réussie !\nVotre espace pro : {PUBLIC_BASE_URL}/artisan-dashboard.html?token={artisan['auth_token']}"
    )
    context.user_data.clear()
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Annulé.")
    return ConversationHandler.END

async def pro_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Commande /pro → lance l'inscription artisan
    context.args = ["artisan"]
    return await start(update, context)

# ---------- ConversationHandler pour l'inscription artisan ----------
artisan_conv = ConversationHandler(
    entry_points=[CommandHandler("pro", pro_command)],
    states={
        "ARTISAN_NAME": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_name)],
        "ARTISAN_PHONE": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_phone)],
        "ARTISAN_EMAIL": [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_email)],
    },
    fallbacks=[CommandHandler("cancel", cancel)],
)

# ---------- Lancement du bot ----------
if __name__ == "__main__":
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(artisan_conv)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.PHOTO, collect_photo))
    print("🚀 Bot BatiFlash démarré (Claude + SQLite + Stripe)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
