#!/usr/bin/env python3
# relance.py – Script de relance automatique
import os
import sys
import sqlite3
import asyncio
from datetime import datetime, timedelta
from telegram import Bot
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_TOKEN:
    print("❌ TELEGRAM_BOT_TOKEN non défini")
    sys.exit(1)

DB_PATH = os.getenv("DATABASE_PATH", "data/batiflash.db")

MESSAGE_RELANCE = (
    "👋 Bonjour ! C'est Bati, votre assistant BatiSwift.\n\n"
    "Vous aviez demandé un devis il y a quelques jours. L'artisan est disponible et attend votre retour.\n\n"
    "➡️ Souhaitez-vous qu'il vous rappelle ?\n"
    "➡️ Ou avez-vous besoin de précisions ?\n\n"
    "Répondez simplement par message, je transmets."
)

def get_leads_to_relance(days=3, limit=50):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        cursor.execute(
            "SELECT id, client_telegram_id, description, client_name, created_at FROM leads "
            "WHERE status = 'available' AND (relance_envoyee IS NULL OR relance_envoyee = 0) AND created_at < ? "
            "ORDER BY created_at ASC LIMIT ?", (cutoff, limit)
        )
        rows = cursor.fetchall()
        conn.close()
        return [dict(row) for row in rows]
    except Exception as e:
        print(f"❌ Erreur lecture base : {e}")
        return []

def mark_relance_sent(lead_id, canal="telegram", status="sent", message=""):
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        now = datetime.now().isoformat()
        cursor.execute("UPDATE leads SET relance_envoyee = 1, relance_date = ? WHERE id = ?", (now, lead_id))
        cursor.execute("INSERT INTO relance_logs (lead_id, canal, status, message, created_at) VALUES (?,?,?,?,?)",
                       (lead_id, canal, status, message, now))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"❌ Erreur mise à jour lead {lead_id}: {e}")
        return False

async def send_relance(lead):
    chat_id = lead.get("client_telegram_id")
    if not chat_id:
        print(f"⚠️ Lead #{lead['id']} : pas de client_telegram_id")
        return False
    try:
        bot = Bot(token=TELEGRAM_TOKEN)
        await bot.send_message(chat_id=chat_id, text=MESSAGE_RELANCE)
        print(f"✅ Relance envoyée à {chat_id} pour lead #{lead['id']}")
        return True
    except Exception as e:
        print(f"❌ Erreur envoi relance lead #{lead['id']}: {e}")
        return False

async def run_relance(days=3, dry_run=False):
    leads = get_leads_to_relance(days=days)
    if not leads:
        print(f"ℹ️ Aucun lead à relancer (plus de {days} jours)")
        return
    print(f"📋 {len(leads)} lead(s) à relancer")
    for lead in leads:
        if dry_run:
            print(f"🔍 [DRY RUN] Lead #{lead['id']} - client: {lead.get('client_telegram_id')} - créé le {lead.get('created_at')}")
            continue
        success = await send_relance(lead)
        if success:
            mark_relance_sent(lead['id'], canal="telegram", status="sent", message=MESSAGE_RELANCE)

async def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=3)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.once:
        await run_relance(days=args.days, dry_run=args.dry_run)
    else:
        print("🔄 Système de relance démarré (vérification toutes les heures)...")
        while True:
            await run_relance(days=args.days, dry_run=args.dry_run)
            await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
