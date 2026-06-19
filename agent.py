#!/usr/bin/env python3
# agent.py – BatiSwift complet : appels, SMS, WhatsApp, Claude, Stripe, relance, zones, notifications
import os
import threading
import anthropic
import stripe
import requests
import json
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
    get_artisan_by_email, get_active_subscribers, update_subscription_status,
    get_db, get_artisan_by_id, get_artisan_zones, set_artisan_zones,
    create_notification, get_pending_notifications, mark_notification_viewed,
    get_public_stats, list_purchased_leads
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

def send_sms(to_number: str, message: str) -> dict:
    if not INFOBIP_API_KEY or not INFOBIP_BASE_URL:
        return {"error": "Infobip non configuré"}
    url = f"{INFOBIP_BASE_URL}/sms/2/text/advanced"
    payload = {"messages": [{"from": INFOBIP_SENDER_SMS, "destinations": [{"to": to_number}], "text": message}]}
    headers = {"Authorization": f"App {INFOBIP_API_KEY}", "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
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
        return r.json()
    except Exception as e:
        return {"error": str(e)}

# ---------- Stripe & Flask ----------
stripe.api_key = STRIPE_SECRET_KEY
PORT = int(os.getenv("PORT", 8000))
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://batiflash.onrender.com")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin_secret")

init_db()

# ---------- Claude ----------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    raise RuntimeError("ANTHROPIC_API_KEY manquante")
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
MODEL_NAME = "claude-sonnet-4-20250514"

# Prompt système avec classification et zone
SYSTEM_PROMPT = """Tu es Bati, l'assistant virtuel de BatiSwift (plateforme BTP).
Règles :
1. Sois poli, rassurant, et professionnel.
2. Demande systématiquement : localisation (ville), type d'urgence, type de travaux, budget estimé.
3. Si le client mentionne une ville ou code postal, vérifie si c'est dans la zone de chalandise de l'artisan (si fourni).
4. Classe la demande en [🚨 URGENCE ABSOLUE] (fuite, panne électrique) ou [📅 À TRAITER CE SOIR] (devis, peinture).
5. Pour une urgence, dis que tu préviens l'artisan immédiatement.
6. Pour un devis, propose un créneau de rappel et demande 1-2 photos.
7. Réponds en français, concis, avec les balises de classification en début de message.
Exemple : "[🚨 URGENCE ABSOLUE] Je préviens l'artisan immédiatement. Où se situe la fuite ?"
"""

# ---------- Flask ----------
flask_app = Flask(__name__)
CORS(flask_app, origins=["https://batiflash.onrender.com", "https://batiswift.onrender.com"])
flask_app.secret_key = FLASK_SECRET_KEY

def get_artisan_from_request():
    token = request.headers.get('Authorization', '').replace('Bearer ', '') or request.args.get('token')
    if not token: return None
    return get_artisan_by_token(token)

def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-Admin-Token')
        if token != ADMIN_TOKEN:
            return jsonify({'error': 'Non autorisé'}), 401
        return f(*args, **kwargs)
    return decorated

# ---------- ROUTES API ----------
@flask_app.route('/')
def health(): return "OK - BatiSwift API"

@flask_app.route('/api/stats/public')
def public_stats(): return jsonify(get_public_stats())

@flask_app.route('/api/leads/available')
def api_available_leads():
    return jsonify(list_available_leads())

@flask_app.route('/api/leads/purchased')
def api_purchased_leads():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify(list_purchased_leads(artisan['id']))

@flask_app.route('/api/artisan/me')
def artisan_me():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'id': artisan['id'], 'name': artisan['name'], 'email': artisan['email']})

@flask_app.route('/api/leads/purchase', methods=['POST'])
def purchase_lead():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    lead_id = data.get('lead_id')
    lead = get_lead(lead_id)
    if not lead or lead['status'] != 'available':
        return jsonify({'error': 'Lead non disponible'}), 400
    try:
        checkout = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{'price_data': {'currency': 'eur', 'unit_amount': lead['price_cents'], 'product_data': {'name': f"Lead BatiSwift - {lead['trade_type']}"}}, 'quantity': 1}],
            mode='payment',
            success_url=f"{FRONTEND_URL}/artisan-dashboard.html?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{FRONTEND_URL}/artisan-dashboard.html",
            metadata={'lead_id': lead_id, 'artisan_id': artisan['id']}
        )
        reserve_lead_for_checkout(lead_id, artisan['id'], checkout.id)
        return jsonify({'sessionId': checkout.id, 'url': checkout.url})
    except Exception as e: return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscribe', methods=['POST'])
def subscribe():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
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
    except Exception as e: return jsonify({'error': str(e)}), 500

@flask_app.route('/api/artisan/subscription/status', methods=['GET'])
def subscription_status():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'active': bool(artisan.get('subscription_active', 0))})

@flask_app.route('/api/artisan/settings', methods=['GET'])
def get_settings():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({
        'phone': artisan.get('artisan_phone', ''),
        'whatsapp': artisan.get('artisan_whatsapp', ''),
        'auto_relance': bool(artisan.get('auto_relance', 0)),
        'push_sms': bool(artisan.get('push_sms', 1)),
        'push_whatsapp': bool(artisan.get('push_whatsapp', 1))
    })

@flask_app.route('/api/artisan/settings', methods=['POST'])
def update_settings():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    with get_db() as conn:
        conn.execute(
            "UPDATE artisans SET artisan_phone = ?, artisan_whatsapp = ?, auto_relance = ?, push_sms = ?, push_whatsapp = ? WHERE id = ?",
            (data.get('phone', ''), data.get('whatsapp', ''), 1 if data.get('auto_relance') else 0,
             1 if data.get('push_sms', 1) else 0, 1 if data.get('push_whatsapp', 1) else 0, artisan['id'])
        )
    return jsonify({'success': True})

@flask_app.route('/api/artisan/zones', methods=['GET'])
def get_zones():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify(get_artisan_zones(artisan['id']))

@flask_app.route('/api/artisan/zones', methods=['POST'])
def set_zones():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    zones = data.get('zones', [])
    set_artisan_zones(artisan['id'], zones)
    return jsonify({'success': True})

@flask_app.route('/api/artisan/push-prefs', methods=['GET'])
def get_push_prefs():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    return jsonify({'sms': bool(artisan.get('push_sms', 1)), 'whatsapp': bool(artisan.get('push_whatsapp', 1))})

@flask_app.route('/api/artisan/push-prefs', methods=['POST'])
def set_push_prefs():
    artisan = get_artisan_from_request()
    if not artisan: return jsonify({'error': 'Non autorisé'}), 401
    data = request.get_json()
    with get_db() as conn:
        conn.execute("UPDATE artisans SET push_sms = ?, push_whatsapp = ? WHERE id = ?",
                     (1 if data.get('sms', 1) else 0, 1 if data.get('whatsapp', 1) else 0, artisan['id']))
    return jsonify({'success': True})

@flask_app.route('/api/artisan/register', methods=['POST'])
def register_artisan():
    data = request.get_json()
    name = data.get('name'); email = data.get('email'); phone = data.get('phone')
    if not name or not email: return jsonify({'error': 'Nom et email requis'}), 400
    existing = get_artisan_by_email(email)
    if existing: return jsonify({'error': 'Email déjà inscrit', 'dashboard_url': f"{FRONTEND_URL}/artisan-dashboard.html?token={existing['auth_token']}"}), 409
    artisan = create_artisan(name=name, phone=phone, email=email)
    return jsonify({'success': True, 'dashboard_url': f"{FRONTEND_URL}/artisan-dashboard.html?token={artisan['auth_token']}", 'token': artisan['auth_token']})

@flask_app.route('/stripe-webhook', methods=['POST'])
def stripe_webhook():
    import logging
    logging.basicConfig(level=logging.INFO)
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception: return '', 400
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        if session.get('mode') == 'subscription':
            artisan_id = session['metadata'].get('artisan_id')
            if artisan_id: update_subscription_status(int(artisan_id), True, session.get('subscription'))
        elif session.get('mode') == 'payment':
            lead_id = session['metadata'].get('lead_id')
            artisan_id = session['metadata'].get('artisan_id')
            if lead_id and artisan_id: fulfill_lead_purchase(int(lead_id), int(artisan_id), session.get('payment_intent'))
    elif event['type'] == 'customer.subscription.deleted':
        sub = event['data']['object']
        with get_db() as conn:
            row = conn.execute("SELECT id FROM artisans WHERE stripe_subscription_id = ?", (sub['id'],)).fetchone()
            if row: update_subscription_status(row['id'], False)
    return '', 200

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
    if not from_number or not text: return jsonify({"status": "error"}), 400

    # Appel Claude pour qualification
    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=300,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": text}]
        )
        ai_answer = response.content[0].text
        # Extraire le tag d'urgence
        urgency_tag = "normal"
        if "[🚨" in ai_answer: urgency_tag = "urgent"
        elif "[📅" in ai_answer: urgency_tag = "normal"
    except Exception as e:
        print(f"❌ Erreur Claude SMS : {e}")
        ai_answer = "⚠️ Problème technique. L'artisan vous rappelle bientôt."
        urgency_tag = "normal"

    send_sms(from_number, ai_answer)

    # Créer lead
    lead_id = create_lead(
        client_phone=from_number,
        description=text,
        urgency=urgency_tag,
        source="sms",
        urgency_tag=urgency_tag
    )
    print(f"📝 Lead SMS enregistré : #{lead_id}")

    # Notifier les artisans (course au lead)
    notify_artisans(lead_id, urgency_tag)

    return jsonify({"status": "ok"}), 200

def notify_artisans(lead_id: int, urgency_tag: str):
    """Envoie une notification push aux artisans (SMS/WhatsApp) pour le nouveau lead."""
    lead = get_lead(lead_id)
    if not lead: return
    with get_db() as conn:
        artisans = conn.execute(
            "SELECT id, artisan_phone, artisan_whatsapp, push_sms, push_whatsapp, subscription_active "
            "FROM artisans WHERE artisan_phone IS NOT NULL OR artisan_whatsapp IS NOT NULL"
        ).fetchall()
    message = f"🔥 Nouveau lead {urgency_tag}: {lead['trade_type']} à {lead.get('location_city', '?')} - {lead['price_cents']/100}€. Connectez-vous pour acheter."
    for row in artisans:
        art = dict(row)
        # Créer une notification
        notif_id = create_notification(lead_id, art['id'], 'sms' if art['push_sms'] else 'whatsapp')
        # Envoyer SMS
        if art['push_sms'] and art['artisan_phone']:
            send_sms(art['artisan_phone'], message)
        # Envoyer WhatsApp
        if art['push_whatsapp'] and art['artisan_whatsapp']:
            send_whatsapp(art['artisan_whatsapp'], message)

# ---------- ADMIN ROUTES ----------
@flask_app.route('/admin/stats', methods=['GET'])
@admin_required
def admin_stats():
    with get_db() as conn:
        artisans = conn.execute("SELECT COUNT(*) FROM artisans").fetchone()[0]
        leads_available = conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'available'").fetchone()[0]
        leads_sold = conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'sold'").fetchone()[0]
        active_subs = conn.execute("SELECT COUNT(*) FROM artisans WHERE subscription_active = 1").fetchone()[0]
    return jsonify({
        'artisans': artisans,
        'leads_available': leads_available,
        'leads_sold': leads_sold,
        'revenue': 0,
        'active_subscriptions': active_subs
    })

@flask_app.route('/admin/artisans', methods=['GET'])
@admin_required
def admin_artisans():
    with get_db() as conn:
        rows = conn.execute("SELECT id, name, email, subscription_active, created_at FROM artisans ORDER BY id DESC").fetchall()
    return jsonify([dict(row) for row in rows])

@flask_app.route('/admin/leads', methods=['GET'])
@admin_required
def admin_leads():
    with get_db() as conn:
        rows = conn.execute("SELECT id, trade_type, client_name, client_phone, status, created_at FROM leads ORDER BY id DESC LIMIT 100").fetchall()
    return jsonify([dict(row) for row in rows])

@flask_app.route('/admin/trigger_relance', methods=['POST'])
@admin_required
def admin_trigger_relance():
    import asyncio
    from relance import run_relance
    asyncio.run(run_relance(days=0, dry_run=False))
    return jsonify({'status': 'relance déclenchée'}), 200

# ---------- RELANCE THREAD ----------
def run_relance_thread():
    import asyncio
    from telegram import Bot
    
    async def relancer():
        bot = Bot(token=TELEGRAM_BOT_TOKEN)
        while True:
            try:
                from database import get_leads_for_relance, mark_relance_sent
                leads = get_leads_for_relance(days=3)
                for lead in leads:
                    if lead.get('client_telegram_id'):
                        try:
                            await bot.send_message(
                                chat_id=lead['client_telegram_id'],
                                text="👋 Bonjour ! C'est Bati, votre assistant BatiSwift.\n\nVous aviez demandé un devis il y a quelques jours. L'artisan est disponible et attend votre retour.\n\n➡️ Souhaitez-vous qu'il vous rappelle ?\n➡️ Ou avez-vous besoin de précisions ?\n\nRépondez simplement par message, je transmets."
                            )
                            mark_relance_sent(lead['id'], canal="telegram", status="sent")
                        except Exception as e:
                            print(f"Erreur relance lead {lead['id']}: {e}")
            except Exception as e:
                print(f"Erreur thread relance: {e}")
            await asyncio.sleep(3600)
    
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(relancer())

# Démarrer le thread de relance
relance_thread = threading.Thread(target=run_relance_thread, daemon=True)
relance_thread.start()

# ---------- LANCEMENT FLASK ----------
def run_flask():
    flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

threading.Thread(target=run_flask, daemon=True).start()

# ---------- BOT TELEGRAM ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if args and args[0] == "artisan":
        user = update.effective_user
        existing = get_artisan_by_telegram(user.id)
        if existing:
            update_artisan_telegram(existing["id"], user.id, update.effective_chat.id)
            await update.message.reply_text(f"Bienvenue {existing['name']} ! Votre espace pro : {FRONTEND_URL}/artisan-dashboard.html?token={existing['auth_token']}")
            return ConversationHandler.END
        context.user_data['artisan_reg'] = True
        await update.message.reply_text("👷 Inscription artisan BatiSwift\nQuel est votre nom / raison sociale ?")
        return "ARTISAN_NAME"
    else:
        await update.message.reply_text("👋 Bonjour ! Je suis Bati, l'assistant BatiSwift.\nDécrivez votre besoin (type de travaux, localisation, urgence, budget).")
        return

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    print(f"📨 Message Telegram de {user_name} (ID {user_id}) : {user_message}")

    try:
        response = client.messages.create(
            model=MODEL_NAME,
            max_tokens=300,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}]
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
    except:
        now_paris = update.message.date + timedelta(hours=2)
    horodatage = now_paris.strftime('%d/%m/%Y %H:%M')

    # Résumé pour les artisans
    resume = (
        f"{'🚨 URGENCE' if urgency_tag == 'urgent' else '📅 Devis'}\n"
        f"Client : {user_name} (ID: {user_id})\n"
        f"Message : {user_message}\n"
        f"Réponse Bati : {ai_answer}\n"
        f"🕒 {horodatage}"
    )
    for subscriber in get_active_subscribers():
        artisan = get_artisan_by_id(subscriber)
        if not artisan: continue
        if artisan.get('telegram_chat_id'):
            await context.bot.send_message(chat_id=artisan['telegram_chat_id'], text=resume)
        if artisan.get('artisan_whatsapp') and artisan.get('push_whatsapp', 1):
            send_whatsapp(artisan['artisan_whatsapp'], resume)

    # Créer lead
    lead_id = create_lead(
        client_telegram_id=user_id,
        trade_type="Non précisé",
        description=user_message,
        client_name=user_name,
        urgency=urgency_tag,
        urgency_tag=urgency_tag
    )
    print(f"📝 Lead enregistré : #{lead_id}")

    # Notifier les artisans (course au lead)
    notify_artisans(lead_id, urgency_tag)

async def collect_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
        user_id = update.effective_user.id
        append_photos_to_latest_lead(user_id, [file_id])
        await update.message.reply_text("📸 Photo reçue, merci !")

# Inscription artisan via Telegram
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
    await update.message.reply_text(f"✅ Inscription réussie !\nVotre espace pro : {FRONTEND_URL}/artisan-dashboard.html?token={artisan['auth_token']}")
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
    print("🚀 Bot BatiSwift démarré (Claude + SQLite + Stripe + Infobip + WhatsApp + Relance + Zones + Notifications)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
