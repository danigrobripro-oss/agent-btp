"""Base SQLite BatiSwift — artisans, leads techniques, notifications, zones."""
from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Any

from config import DATABASE_PATH


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS artisans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT,
                email TEXT UNIQUE,
                telegram_user_id INTEGER UNIQUE,
                telegram_chat_id INTEGER,
                auth_token TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                subscription_active INTEGER DEFAULT 0,
                stripe_subscription_id TEXT,
                artisan_phone TEXT,
                artisan_whatsapp TEXT,
                auto_relance INTEGER DEFAULT 0,
                push_sms INTEGER DEFAULT 1,
                push_whatsapp INTEGER DEFAULT 1,
                zones TEXT DEFAULT '[]',
                language TEXT DEFAULT 'fr'
            );

            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_telegram_id INTEGER,
                client_phone TEXT,
                trade_type TEXT NOT NULL,
                location_city TEXT,
                location_postal TEXT,
                location_address TEXT,
                urgency TEXT DEFAULT 'normal',
                description TEXT,
                client_name TEXT,
                client_email TEXT,
                photo_urls TEXT DEFAULT '[]',
                price_cents INTEGER NOT NULL DEFAULT 1000,
                status TEXT NOT NULL DEFAULT 'available',
                buyer_artisan_id INTEGER,
                created_at TEXT NOT NULL,
                sold_at TEXT,
                relance_envoyee INTEGER DEFAULT 0,
                relance_date TEXT,
                notes TEXT,
                source TEXT DEFAULT 'telegram',
                urgency_tag TEXT DEFAULT 'normal',
                surface_estimee TEXT,
                materiau_checklist TEXT,
                temps_estime INTEGER,
                statut_lead TEXT DEFAULT 'nouveau',
                dernier_contact TEXT,
                temps_reel INTEGER,
                budget_estime INTEGER,
                FOREIGN KEY (buyer_artisan_id) REFERENCES artisans(id)
            );

            CREATE TABLE IF NOT EXISTS relance_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                canal TEXT,
                status TEXT,
                message TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id)
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                artisan_id INTEGER,
                sent_at TEXT NOT NULL,
                viewed_at TEXT,
                canal TEXT,
                status TEXT DEFAULT 'pending',
                FOREIGN KEY (lead_id) REFERENCES leads(id),
                FOREIGN KEY (artisan_id) REFERENCES artisans(id)
            );

            CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
            CREATE INDEX IF NOT EXISTS idx_leads_created ON leads(created_at);
            CREATE INDEX IF NOT EXISTS idx_artisans_token ON artisans(auth_token);
            CREATE INDEX IF NOT EXISTS idx_artisans_email ON artisans(email);
        """)
        # Ajout des colonnes pour les bases existantes (sécurité)
        for col in ['artisan_phone', 'artisan_whatsapp', 'auto_relance', 'push_sms', 'push_whatsapp', 'zones', 'language']:
            try:
                conn.execute(f"ALTER TABLE artisans ADD COLUMN {col} DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        for col in ['surface_estimee', 'materiau_checklist', 'statut_lead', 'dernier_contact', 'temps_reel', 'budget_estime']:
            try:
                conn.execute(f"ALTER TABLE leads ADD COLUMN {col} DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        try:
            conn.execute("ALTER TABLE leads ADD COLUMN temps_estime INTEGER")
        except sqlite3.OperationalError:
            pass


# ========== ARTISANS ==========
def create_artisan(name, phone=None, email=None, telegram_user_id=None, telegram_chat_id=None) -> dict:
    token = secrets.token_urlsafe(32)
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO artisans (name, phone, email, telegram_user_id, telegram_chat_id, auth_token, created_at) VALUES (?,?,?,?,?,?,?)",
            (name, phone, email, telegram_user_id, telegram_chat_id, token, _now())
        )
        artisan_id = cur.lastrowid
        row = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    return dict(row)


def get_artisan_by_token(token: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM artisans WHERE auth_token = ?", (token,)).fetchone()
    return dict(row) if row else None


def get_artisan_by_telegram(telegram_user_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM artisans WHERE telegram_user_id = ?", (telegram_user_id,)).fetchone()
    return dict(row) if row else None


def get_artisan_by_email(email: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM artisans WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()
    return dict(row) if row else None


def get_artisan_by_id(artisan_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    return dict(row) if row else None


def update_artisan_telegram(artisan_id: int, telegram_user_id: int, telegram_chat_id: int) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE artisans SET telegram_user_id = ?, telegram_chat_id = ? WHERE id = ?",
            (telegram_user_id, telegram_chat_id, artisan_id),
        )


def get_active_subscribers() -> list[int]:
    with get_db() as conn:
        rows = conn.execute("SELECT telegram_chat_id FROM artisans WHERE subscription_active = 1 AND telegram_chat_id IS NOT NULL").fetchall()
    return [row["telegram_chat_id"] for row in rows]


def update_subscription_status(artisan_id: int, active: bool, stripe_subscription_id: str = None) -> None:
    with get_db() as conn:
        if stripe_subscription_id:
            conn.execute(
                "UPDATE artisans SET subscription_active = ?, stripe_subscription_id = ? WHERE id = ?",
                (1 if active else 0, stripe_subscription_id, artisan_id)
            )
        else:
            conn.execute("UPDATE artisans SET subscription_active = ? WHERE id = ?", (1 if active else 0, artisan_id))


# ========== LEADS ==========
def create_lead(
    client_telegram_id=None, client_phone=None, trade_type="Autre",
    location_city=None, location_postal=None, location_address=None,
    urgency="normal", description=None,
    client_name=None, client_email=None, photo_urls=None, source="telegram",
    urgency_tag="normal", surface_estimee=None, materiau_checklist=None,
    temps_estime=None, budget_estime=None
) -> int:
    with get_db() as conn:
        cur = conn.execute("""
            INSERT INTO leads (
                client_telegram_id, client_phone, trade_type, location_city, location_postal, location_address,
                urgency, description, client_name, client_email, photo_urls,
                price_cents, status, created_at, source, urgency_tag,
                surface_estimee, materiau_checklist, temps_estime, budget_estime
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1000, 'available', ?, ?, ?, ?, ?, ?, ?)
        """, (
            client_telegram_id, client_phone, trade_type, location_city, location_postal, location_address,
            urgency, description, client_name, client_email, photo_urls,
            _now(), source, urgency_tag,
            surface_estimee, materiau_checklist, temps_estime, budget_estime
        ))
        return int(cur.lastrowid)


def get_lead(lead_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    return dict(row) if row else None


def list_available_leads() -> list[dict]:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT id, trade_type, location_city, urgency, description,
                   photo_urls, created_at, urgency_tag, surface_estimee,
                   materiau_checklist, temps_estime, statut_lead, budget_estime
            FROM leads WHERE status = 'available'
            ORDER BY CASE urgency WHEN 'urgent' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC
        """).fetchall()
    return [dict(row) for row in rows]


def list_purchased_leads(artisan_id: int) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM leads WHERE buyer_artisan_id = ? AND status = 'sold' ORDER BY sold_at DESC",
            (artisan_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def reserve_lead_for_checkout(lead_id: int, artisan_id: int, stripe_session_id: str) -> bool:
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE leads SET status = 'reserved', buyer_artisan_id = ?, stripe_session_id = ? WHERE id = ? AND status = 'available'",
            (artisan_id, stripe_session_id, lead_id)
        )
        return cur.rowcount > 0


def fulfill_lead_purchase(lead_id: int, artisan_id: int, stripe_payment_intent: str = None) -> dict | None:
    with get_db() as conn:
        conn.execute(
            "UPDATE leads SET status = 'sold', sold_at = ?, stripe_payment_intent = ?, buyer_artisan_id = ? WHERE id = ?",
            (_now(), stripe_payment_intent, artisan_id, lead_id)
        )
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    return dict(row) if row else None


def append_photos_to_latest_lead(client_telegram_id: int, file_ids: list[str]) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, photo_urls FROM leads WHERE client_telegram_id = ? AND status = 'available' ORDER BY id DESC LIMIT 1",
            (client_telegram_id,)
        ).fetchone()
        if not row:
            return False
        photos = json.loads(row["photo_urls"] or "[]")
        for fid in file_ids:
            ref = f"telegram://{fid}"
            if ref not in photos:
                photos.append(ref)
        conn.execute("UPDATE leads SET photo_urls = ? WHERE id = ?", (json.dumps(photos), row["id"]))
    return True


def get_leads_for_relance(days: int = 3, limit: int = 50) -> list[dict]:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    with get_db() as conn:
        rows = conn.execute("""
            SELECT id, client_telegram_id, client_phone, description, client_name, created_at
            FROM leads WHERE status = 'available' AND (relance_envoyee IS NULL OR relance_envoyee = 0) AND created_at < ?
            ORDER BY created_at ASC LIMIT ?
        """, (cutoff, limit)).fetchall()
    return [dict(row) for row in rows]


def mark_relance_sent(lead_id: int, canal: str = "telegram", status: str = "sent", message: str = "") -> None:
    with get_db() as conn:
        conn.execute("UPDATE leads SET relance_envoyee = 1, relance_date = ? WHERE id = ?", (_now(), lead_id))
        conn.execute("INSERT INTO relance_logs (lead_id, canal, status, message, created_at) VALUES (?,?,?,?,?)",
                     (lead_id, canal, status, message, _now()))


# ========== GESTION DES STATUTS, NOTES, TEMPS ==========
def update_lead_status(lead_id: int, statut: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE leads SET statut_lead = ?, dernier_contact = ? WHERE id = ?", (statut, _now(), lead_id))


def add_lead_note(lead_id: int, note: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE leads SET notes = ? WHERE id = ?", (note, lead_id))


def update_lead_temps_reel(lead_id: int, temps_reel: int) -> None:
    with get_db() as conn:
        conn.execute("UPDATE leads SET temps_reel = ? WHERE id = ?", (temps_reel, lead_id))


# ========== ZONES ==========
def get_artisan_zones(artisan_id: int) -> list[str]:
    with get_db() as conn:
        row = conn.execute("SELECT zones FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
        if row and row["zones"]:
            try:
                return json.loads(row["zones"])
            except:
                return []
        return []


def set_artisan_zones(artisan_id: int, zones: list[str]) -> None:
    with get_db() as conn:
        conn.execute("UPDATE artisans SET zones = ? WHERE id = ?", (json.dumps(zones), artisan_id))


# ========== NOTIFICATIONS ==========
def create_notification(lead_id: int, artisan_id: int, canal: str) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO notifications (lead_id, artisan_id, sent_at, canal, status) VALUES (?, ?, ?, ?, 'pending')",
            (lead_id, artisan_id, _now(), canal)
        )
        return int(cur.lastrowid)


def get_pending_notifications(artisan_id: int) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT n.*, l.trade_type, l.location_city, l.urgency_tag, l.surface_estimee
            FROM notifications n JOIN leads l ON n.lead_id = l.id
            WHERE n.artisan_id = ? AND n.status = 'pending'
            ORDER BY n.sent_at ASC
        """, (artisan_id,)).fetchall()
    return [dict(row) for row in rows]


def mark_notification_viewed(notification_id: int) -> None:
    with get_db() as conn:
        conn.execute("UPDATE notifications SET status = 'viewed', viewed_at = ? WHERE id = ?", (_now(), notification_id))


# ========== STATS PUBLIQUES ==========
def get_public_stats() -> dict:
    with get_db() as conn:
        artisans = conn.execute("SELECT COUNT(*) FROM artisans").fetchone()[0]
        leads_total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    return {"artisans": artisans, "leads_total": leads_total}
