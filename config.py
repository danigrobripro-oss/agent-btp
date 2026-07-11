import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    # Système
    PORT = int(os.environ.get("PORT", 10000))
    FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://batiswift.onrender.com")
    FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "une_cle_tres_secrete_123")

    # APIs tierces
    ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
    STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
    INFOBIP_API_KEY = os.environ.get("INFOBIP_API_KEY")
    INFOBIP_BASE_URL = os.environ.get("INFOBIP_BASE_URL")
    TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
    
    # Paramètres métiers
    LEAD_PRICE_CENTS = 1000  # 10.00 EUR
