import sqlite3
import json
from contextlib import contextmanager

DB_FILE = "batiswift.db"

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

def init_db():
    with get_db() as conn:
        # Table Artisans
        conn.execute("""
            CREATE TABLE IF NOT EXISTS artisans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
                auth_token TEXT UNIQUE NOT NULL,
                subscription_active INTEGER DEFAULT 0
            )
        """)
        # Table Leads
        conn.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT,
                status TEXT DEFAULT 'available',
                budget REAL,
                artisan_id INTEGER,
                FOREIGN KEY(artisan_id) REFERENCES artisans(id)
            )
        """)
    print("✅ Base de données initialisée.")
