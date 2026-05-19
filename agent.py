#!/usr/bin/env python3
# agent.py – BatiFlash : assistant IA (Claude) + place de marché (leads payants)

import os
import json
import asyncio
import threading
import anthropic
import stripe
import pytz
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ContextTypes, CallbackQueryHandler, ConversationHandler
)

# ========== IMPORTS LOCAUX ==========
from database import (
    init_db, create_lead, append_photos_to_latest_lead,
    get_artisan_by_token, get_artisan_by_telegram, create_artisan,
    update_artisan_telegram, list_available_leads, get_lead,
    reserve_lead_for_checkout, fulfill_lead_purchase,
    get_lead_by_stripe_session, release_reserved_lead
)
from config import (
    TELEGRAM_BOT_TOKEN, PUBLIC_BASE_URL,
    STRIPE_SECRET_KEY, STRIPE_PUBLISHABLE_KEY, STRIPE_WEBHOOK_SECRET
)

# ========== CONFIGURATION ==========
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN manquant")
stripe.api_key = STRIPE_SECRET_KEY

# Modèle Claude
client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
MODEL = "claude-sonnet-4-20250514"  # ou ton modèle fonctionnel

# Prompts
SYSTEM_PROMPT_CLIENT = """Tu es Sarah, l'assistante de BatiFlash (plateforme de mise en relation avec des artisans BTP).
Tu parles aux particuliers. Sois polie, efficace. Demande systématiquement : type de travaux, localisation, urgence, budget, nom, téléphone.
Si c'est une urgence, dis que tu préviens immédiatement un artisan.
Réponds en français, sans balises."""

SYSTEM_PROMPT_ARTISAN = None  # utilisé pour /pro

# États de conversation pour l'inscription artisan (simplifiée)
ARTISAN_NAME, ARTISAN_PHONE, ARTISAN_EMAIL = range(3)

# ========== FLASK APP (API pour le dashboard artisan & Stripe) ==========
flask_app = Flask(__name__)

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
            success_url=f"{PUBLIC_BASE_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{PUBLIC_BASE_URL}/artisan-dashboard.html",
            metadata={'lead_id': lead_id, 'artisan_id': artisan['id']}
        )
        reserve_lead_for_checkout(lead_id, artisan['id'], checkout_session.id)
        return jsonify({'sessionId': checkout_session.id, 'url': checkout_session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@flask_app.route('/stripe-webhook', methods=['POST'])
def stripe_webhook():
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return '', 400
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        lead_id = session['metadata'].get('lead_id')
        artisan_id = session['metadata'].get('artisan_id')
        if lead_id and artisan_id:
            fulfill_lead_purchase(int(lead_id), int(artisan_id), session.get('payment_intent'))
            # Envoyer les infos à l'artisan via Telegram (optionnel)
    return '', 200

def run_flask():
    flask_app.run(host='0.0.0.0', port=int(os.getenv('PORT', 8000)), debug=False, use_reloader=False)

threading.Thread(target=run_flask, daemon=True).start()

# ========== BOT TELEGRAM – COMMANDES ==========
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Démarrer la conversation client (Sarah)."""
    await update.message.reply_text(
        "👷 Bonjour ! Je suis Sarah, l'assistante BatiFlash.\n"
        "Décrivez votre besoin (type de travaux, localisation, urgence, budget, etc.)"
    )
    return

async def pro_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inscription artisan (commande /pro)."""
    user = update.effective_user
    existing = get_artisan_by_telegram(user.id)
    if existing:
        await update.message.reply_text(
            f"Bonjour {existing['name']}, vous êtes déjà inscrit.\n"
            f"Votre espace pro : {PUBLIC_BASE_URL}/artisan-dashboard.html?token={existing['auth_token']}"
        )
        return
    context.user_data['artisan_reg'] = {}
    await update.message.reply_text("👷 Inscription artisan BatiFlash\nQuel est votre nom / raison sociale ?")
    return ARTISAN_NAME

async def artisan_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['artisan_reg']['name'] = update.message.text.strip()
    await update.message.reply_text("Votre numéro de téléphone professionnel ?")
    return ARTISAN_PHONE

async def artisan_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['artisan_reg']['phone'] = update.message.text.strip()
    await update.message.reply_text("Votre email professionnel ?")
    return ARTISAN_EMAIL

async def artisan_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = update.message.text.strip()
    user = update.effective_user
    chat = update.effective_chat
    data = context.user_data['artisan_reg']
    artisan = create_artisan(
        name=data['name'],
        phone=data.get('phone'),
        email=email,
        telegram_user_id=user.id,
        telegram_chat_id=chat.id
    )
    dashboard_url = f"{PUBLIC_BASE_URL}/artisan-dashboard.html?token={artisan['auth_token']}"
    await update.message.reply_text(
        f"✅ Inscription réussie !\n"
        f"Votre espace pro : {dashboard_url}\n"
        f"Conservez ce lien (connexion sans mot de passe)."
    )
    context.user_data.clear()
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Annulé.")
    return ConversationHandler.END

# ========== GESTION DES MESSAGES CLIENTS (AVEC CLAUDE) ==========
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    
    # Réponse via Claude
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=300,
            system=SYSTEM_PROMPT_CLIENT,
            messages=[{"role": "user", "content": user_message}]
        )
        ai_answer = response.content[0].text
    except Exception as e:
        ai_answer = "Désolé, un problème technique m'empêche de répondre."
    
    await update.message.reply_text(ai_answer)
    
    # Enregistrement du lead dans SQLite (si demande de devis ou automatiquement)
    if any(mot in user_message.lower() for mot in ["devis", "estimation", "prix", "tarif"]):
        # Créer un lead avec les infos basiques (on complètera plus tard)
        lead_id = create_lead(
            client_telegram_id=user_id,
            trade_type="Autre",
            description=user_message,
            client_name=user_name,
            client_phone=None,
            urgency="normal"
        )
        await update.message.reply_text(f"✅ Votre demande a été enregistrée (réf. #{lead_id}). Un artisan vous contactera bientôt.")
    
    # Envoi du résumé à l'artisan (l'ID de l'artisan est stocké dans `config.ARTISAN_CHAT_ID` - à adapter)
    # Pour la version place de marché, on envoie à tous les artisans via le canal privé, mais on garde l'ancienne logique?
    # On conserve l'envoi à un seul artisan pour ne pas casser le fonctionnement actuel.
    artisan_chat_id = int(os.getenv("ARTISAN_CHAT_ID", "0"))
    if artisan_chat_id:
        paris_tz = pytz.timezone('Europe/Paris')
        now_paris = update.message.date.astimezone(paris_tz)
        horodatage = now_paris.strftime('%d/%m/%Y %H:%M')
        resume = (
            f"📋 **Nouveau message client**\n"
            f"👤 Client : {user_name} (ID: {user_id})\n"
            f"💬 Message reçu : {user_message}\n"
            f"🤖 Réponse Sarah : {ai_answer}\n"
            f"🕒 Horodatage : {horodatage}"
        )
        try:
            await context.bot.send_message(chat_id=artisan_chat_id, text=resume)
        except Exception as e:
            print(f"Erreur envoi résumé : {e}")

async def collect_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
        user_id = update.effective_user.id
        append_photos_to_latest_lead(user_id, [file_id])
        await update.message.reply_text("Photo reçue, merci !")

# ========== LANCEMENT ==========
def main():
    init_db()  # Crée les tables SQLite si absentes
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    
    # Commandes
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("pro", pro_command))
    
    # Conversation inscription artisan
    artisan_conv = ConversationHandler(
        entry_points=[CommandHandler("pro", pro_command)],
        states={
            ARTISAN_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_name)],
            ARTISAN_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_phone)],
            ARTISAN_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, artisan_email)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(artisan_conv)
    
    # Gestion des messages clients (avec Claude)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.PHOTO, collect_photo))
    
    print("✅ Bot BatiFlash démarré (mode fusion : Claude + SQLite + Stripe)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
