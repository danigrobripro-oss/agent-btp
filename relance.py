#!/usr/bin/env python3
# relance.py – Script autonome de relance des leads (à exécuter via cron ou manuellement)
import os
import sys
import json
import sqlite3
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

from telegram import Bot
from dotenv import load_dotenv

# Charger les variables d'environnement (pour Render, les variables sont déjà chargées)
load_dotenv()

# ---------- CONFIGURATION ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_TOKEN:
    print("❌ ERREUR: TELEGRAM_BOT_TOKEN non défini dans les variables d'environnement")
    sys.exit(1)

# Base de données – chemin relatif ou absolu
DB_PATH = os.getenv("DATABASE_PATH", "data/batiflash.db")

# Message de relance
MESSAGE_RELANCE = (
    "👋 Bonjour ! C'est Bati, votre assistant BatiSwift.\n\n"
    "Vous aviez demandé un devis il y a quelques jours. L'artisan est disponible et attend votre retour.\n\n"
    "➡️ Souhaitez-vous qu'il vous rappelle ?\n"
    "➡️ Ou avez-vous besoin de précisions sur le devis ?\n\n"
    "Répondez simplement par message, je transmets."
)

# ---------- FONCTIONS ----------
def get_leads_to_relance(days=3, limit=50):
    """Récupère les leads non relancés et non vendus depuis plus de 'days' jours."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        
        cursor.execute("""
            SELECT id, client_telegram_id, client_phone, description, client_name, created_at
            FROM leads
            WHERE status = 'available'
              AND (relance_envoyee IS NULL OR relance_envoyee = 0)
              AND created_at < ?
            ORDER BY created_at ASC
            LIMIT ?
        """, (cutoff, limit))
        
        rows = cursor.fetchall()
        conn.close()
        return [dict(row) for row in rows]
    except Exception as e:
        print(f"❌ Erreur lecture base : {e}")
        return []


def mark_relance_sent(lead_id, canal="telegram", status="sent", message=""):
    """Marque un lead comme relancé et enregistre dans les logs."""
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        
        now = datetime.now().isoformat()
        cursor.execute(
            "UPDATE leads SET relance_envoyee = 1, relance_date = ? WHERE id = ?",
            (now, lead_id)
        )
        
        # Optionnel : table de logs (si elle existe, sinon on ignore)
        try:
            cursor.execute(
                "INSERT INTO relance_logs (lead_id, canal, status, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (lead_id, canal, status, message, now)
            )
        except sqlite3.OperationalError:
            # Table relance_logs n'existe pas encore, on passe
            pass
        
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"❌ Erreur mise à jour lead {lead_id}: {e}")
        return False


async def send_relance(lead):
    """Envoie une relance à un lead via Telegram (si client_telegram_id existe)."""
    chat_id = lead.get("client_telegram_id")
    if not chat_id:
        print(f"⚠️ Lead #{lead['id']} : pas de client_telegram_id, ignoré")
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
    """
    Exécute la relance.
    dry_run=True : affiche les leads sans envoyer.
    """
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
        else:
            mark_relance_sent(lead['id'], canal="telegram", status="failed", message="Erreur envoi")


async def main():
    import argparse
    parser = argparse.ArgumentParser(description="Script de relance BatiSwift")
    parser.add_argument("--days", type=int, default=3, help="Nombre de jours d'ancienneté pour relancer")
    parser.add_argument("--dry-run", action="store_true", help="Simule l'envoi sans envoyer réellement")
    parser.add_argument("--once", action="store_true", help="Exécute une seule fois (sinon boucle toutes les heures)")
    args = parser.parse_args()
    
    if args.once:
        await run_relance(days=args.days, dry_run=args.dry_run)
    else:
        print("🔄 Système de relance démarré (vérification toutes les heures)...")
        while True:
            await run_relance(days=args.days, dry_run=args.dry_run)
            await asyncio.sleep(3600)  # 1 heure


if __name__ == "__main__":
    asyncio.run(main())
