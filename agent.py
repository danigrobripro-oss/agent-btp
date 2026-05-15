# agent.py
import os
import json
import asyncio
import threading
import anthropic
from http.server import HTTPServer, BaseHTTPRequestHandler
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ---------- Mini-serveur HTTP pour empêcher la mise en veille Render ----------
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-type', 'text/plain')
        self.end_headers()
        self.wfile.write(b"OK - Bot is alive")
    
    def log_message(self, format, *args):
        pass  # Désactive les logs du serveur HTTP

def run_health_server():
    try:
        port = int(os.getenv("PORT", 8000))
        server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
        print(f"✅ Serveur HTTP démarré sur le port {port}")
        server.serve_forever()
    except Exception as e:
        print(f"⚠️ Erreur serveur HTTP : {e}")

threading.Thread(target=run_health_server, daemon=True).start()

# ---------- CONFIGURATION (via variables d'environnement) ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ARTISAN_CHAT_ID = int(os.getenv("ARTISAN_CHAT_ID", "0"))
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

if not TELEGRAM_TOKEN or not ANTHROPIC_API_KEY or ARTISAN_CHAT_ID == 0:
    print("❌ Variables d'environnement manquantes. Vérifie TELEGRAM_BOT_TOKEN, ARTISAN_CHAT_ID, ANTHROPIC_API_KEY.")
    exit(1)

# ---------- RECHERCHE DU MODÈLE CLAUDE ----------
model_used = None
client_temp = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
candidate_models = [
    "claude-sonnet-4-20250514",
    "claude-3-5-sonnet-20241022",
    "claude-3-5-sonnet-20240620",
    "claude-3-haiku-20240307",
    "claude-3-opus-20240229",
]

print("🔍 Recherche du modèle Claude...")
for model in candidate_models:
    try:
        client_temp.messages.create(model=model, max_tokens=10, messages=[{"role":"user","content":"test"}])
        model_used = model
        print(f"✅ Modèle trouvé : {model}")
        break
    except Exception as e:
        print(f"❌ {model} -> {e}")

if not model_used:
    print("❌ Aucun modèle disponible. Vérifie ta clé API Anthropic.")
    exit(1)

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# ---------- PROMPT SYSTÈME ----------
SYSTEM_PROMPT = """Tu es Sarah, l'assistante virtuelle d'un artisan du BTP (plombier, électricien, peintre).
Ton rôle est de répondre aux clients qui envoient des messages en l'absence de l'artisan.

Règles :
1. Sois polie, naturelle et rassurante.
2. Demande systématiquement 3 informations si non fournies : Localisation (Ville/Quartier), Type d'urgence (Fuite/Panne totale/Devis esthétique), Type de travaux.
3. Si c'est une urgence (eau, électricité coupée), indique que tu préviens l'artisan immédiatement.
4. Si c'est pour un devis, propose un créneau de rappel ou un envoi de photos.
5. Réponds de façon concise, en français, sans balises."""

# ---------- HANDLERS ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👷 Bonjour ! Je suis l'assistant virtuel de votre artisan. Décrivez votre demande (type de travaux, urgence, lieu).")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_message = update.message.text
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "Client"
    print(f"📨 Message de {user_name} (ID {user_id}) : {user_message}")

    # Réponse via Claude
    try:
        response = client.messages.create(
            model=model_used,
            max_tokens=300,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}]
        )
        ai_answer = response.content[0].text
        print(f"✅ Claude répond : {ai_answer}")
        await update.message.reply_text(ai_answer)
    except Exception as e:
        print(f"❌ Erreur Claude : {e}")
        ai_answer = "Désolé, un problème technique m'empêche de répondre."
        await update.message.reply_text(ai_answer)

    # Envoi du résumé à l'artisan
    resume = (
        f"📋 **Nouveau message client**\n"
        f"👤 Client : {user_name} (ID: {user_id})\n"
        f"💬 Message reçu : {user_message}\n"
        f"🤖 Réponse Sarah : {ai_answer}\n"
        f"🕒 Horodatage : {update.message.date.strftime('%d/%m/%Y %H:%M')}"
    )
    try:
        await context.bot.send_message(chat_id=ARTISAN_CHAT_ID, text=resume)
        print("📤 Résumé envoyé à l'artisan.")
    except Exception as e:
        print(f"❌ Erreur envoi résumé : {e}")

    # Enregistrement automatique si demande de devis
    mots_clefs = ["devis", "estimation", "prix", "tarif", "combien", "coût"]
    if any(mot in user_message.lower() for mot in mots_clefs):
        try:
            with open("devis.json", "r") as f:
                devis_list = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            devis_list = []

        devis_list.append({
            "client_id": user_id,
            "client_name": user_name,
            "date": update.message.date.isoformat(),
            "message": user_message,
            "relance": False
        })

        with open("devis.json", "w") as f:
            json.dump(devis_list, f, indent=2)
        print("📝 Demande de devis enregistrée.")

# ---------- LANCEMENT ----------
if __name__ == "__main__":
    print("🔍 Création de l'application Telegram...")
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    print("🚀 Bot BTP démarré (polling) avec envoi de résumés...")
    app.run_polling()
