# relance.py
import json
import asyncio
from datetime import datetime, timedelta
from telegram import Bot
import nest_asyncio

nest_asyncio.apply()

# ---------- CONFIGURATION ----------
TELEGRAM_TOKEN = os.getenv("8535813108:AAFxnghiqH2UQtOJ4WXdWiil3WerF7OLbo0")   # ← ton token Telegram
DEVIS_FILE = "devis.json"

MESSAGE_RELANCE = (
    "👷 Bonjour ! Sarah ici, de la part de votre artisan. "
    "Vous avez demandé un devis il y a quelques jours. "
    "Souhaitez-vous qu'on relance l'artisan ou que l'on précise certains points ?"
)

async def relancer_devis():
    bot = Bot(token=TELEGRAM_TOKEN)
    try:
        with open(DEVIS_FILE, "r") as f:
            devis_list = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        print("ℹ️ Aucun devis enregistré pour l'instant.")
        return

    maintenant = datetime.now()
    for devis in devis_list:
        date_demande = datetime.fromisoformat(devis["date"]).replace(tzinfo=None)
        if maintenant - date_demande > timedelta(seconds=60) and not devis.get("relance", False):
            try:
                await bot.send_message(chat_id=devis["client_id"], text=MESSAGE_RELANCE)
                devis["relance"] = True
                print(f"📨 Relance envoyée à {devis['client_id']}")
            except Exception as e:
                print(f"❌ Erreur relance {devis['client_id']}: {e}")

    with open(DEVIS_FILE, "w") as f:
        json.dump(devis_list, f, indent=2)

async def main():
    print("🔄 Système de relance démarré (vérifie toutes les heures)...")
    while True:
        await relancer_devis()
        # Pour tester, tu peux mettre 60 secondes (60) au lieu de 3600 pour voir l'effet plus vite
        await asyncio.sleep(60)
if __name__ == "__main__":
    asyncio.run(main())