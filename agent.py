"""
BâtiSwift — Backend API
Flask + SQLAlchemy + Gemini + Infobip + Stripe + JWT + Brevo
Version corrigée et durcie.

Important : ce fichier suppose que database.py expose :
    db, Artisan, Lead, Avis, init_db
avec les champs utilisés ci-dessous.
"""
import os
import json
import math
import secrets
import logging
import hmac
import hashlib
import ipaddress
import re
import time
import threading
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps, lru_cache
from urllib.parse import urlsplit

import requests
from sqlalchemy import and_, case, func, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from flask import Flask, g, request, jsonify, redirect, current_app
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
import google.generativeai as genai
import stripe
import jwt

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from database import (
    db,
    Artisan,
    Lead,
    LeadPaymentAttempt,
    Avis,
    LeadAccessLog,
    StripeProcessedEvent,
    ArtisanAISubscription,
    Notification,
    init_db,
)
from ai_routes import init_ai_blueprint, ai_bp
from ai_models import AIUsageEvent
from ai_services import AIUnavailable, run_json, run_text, set_usage_sink
from ai_providers import provider_configurations, selected_provider_names
from pro_routes import register_pro_routes
from pro_models import ProSubscription, LazConnection, MarketplaceSyncJob
from laz_connector import (
    LazConnectorError,
    LazDelegatedToken,
    decrypt_delegated_token,
    laz_create_contact,
)
from entitlements import (
    Entitlement,
    catalogue_by_code,
    get_effective_rights,
    plan_code_for_price_id,
    register_entitlement_routes,
    upsert_ai_module_entitlement,
    upsert_laz_entitlement,
    upsert_pro_entitlement,
)
from lead_pricing import classify_and_price_lead, evaluate_lead_quality
from auth0_security import (
    Auth0Error,
    Auth0NotConfiguredError,
    Auth0TokenError,
    Auth0UserinfoError,
    Auth0TokenValidator,
)

load_dotenv()

# ============================================================
# LOGGING
# ============================================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("batiswift")

# ============================================================
# APP CONFIG
# ============================================================
def _build_engine_options(database_url: str) -> dict:
    """Return SQLAlchemy engine options appropriate for the target database."""
    normalized = (database_url or "").strip().lower()
    if normalized.startswith(("postgres://", "postgresql://", "postgresql+")):
        return {
            "pool_pre_ping": True,
            "pool_recycle": 300,
        }
    return {}


app = Flask(__name__)

_configured_database_url = os.environ.get("DATABASE_URL", "sqlite:///batiswift.db")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "batiswift-dev-secret-change-in-prod"),
    SQLALCHEMY_DATABASE_URI=_configured_database_url,
    SQLALCHEMY_ENGINE_OPTIONS=_build_engine_options(_configured_database_url),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    DIRECT_REQUESTS_ENABLED=(
        os.environ.get("DIRECT_REQUESTS_ENABLED", "false").strip().lower()
        in {"1", "true", "yes", "on"}
    ),
    LEAD_PAYMENTS_ENABLED=(
        os.environ.get("LEAD_PAYMENTS_ENABLED", "false").strip().lower()
        in {"1", "true", "yes", "on"}
    ),
)

# ============================================================
# DIAGNOSTIC DATABASE_URL (non sensible)
# ============================================================
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
logger.info("🔎 DATABASE_URL présente : %s", "OUI" if DATABASE_URL else "NON")
if DATABASE_URL:
    # On log seulement le schéma (postgresql://, postgres://, sqlite:///, etc.)
    # sans jamais exposer le mot de passe ou l'hôte complet
    scheme = DATABASE_URL.split("://", 1)[0]
    logger.info("🔎 Schéma DATABASE_URL : %s", scheme)

# ============================================================
# RATE LIMITING (protection des routes publiques)
# ============================================================
RATE_LIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
def validate_rate_limit_storage_uri(storage_uri, production=False):
    """Allow process-local storage only in development; production must use Redis."""
    normalized_uri = storage_uri.strip() if isinstance(storage_uri, str) else ""
    if not production:
        return normalized_uri

    try:
        parsed_uri = urlsplit(normalized_uri)
        scheme = parsed_uri.scheme.lower()
        hostname = parsed_uri.hostname
        port = parsed_uri.port
    except ValueError:
        parsed_uri = None
        scheme = hostname = None
        port = None

    hostname = hostname or ""
    normalized_hostname = hostname.rstrip(".").lower()
    host_is_loopback = False
    if normalized_hostname:
        try:
            address = ipaddress.ip_address(normalized_hostname)
        except ValueError:
            # Avoid accepting legacy abbreviated numeric IPv4 forms such as 127.1.
            if re.fullmatch(r"[0-9.]+", normalized_hostname):
                normalized_hostname = ""
            else:
                labels = normalized_hostname.split(".")
                valid_dns_name = len(normalized_hostname) <= 253 and all(
                    1 <= len(label) <= 63
                    and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                    for label in labels
                )
                if not valid_dns_name:
                    normalized_hostname = ""
        else:
            host_is_loopback = address.is_loopback or (
                isinstance(address, ipaddress.IPv6Address)
                and address.ipv4_mapped is not None
                and address.ipv4_mapped.is_loopback
            )

    local_hostname = (
        normalized_hostname in {
            "localhost",
            "localhost.localdomain",
            "localhost6",
            "localhost6.localdomain6",
        }
        or normalized_hostname.endswith(".localhost")
    )

    if (
        not normalized_uri
        or any(character.isspace() for character in normalized_uri)
        or parsed_uri is None
        or scheme not in {"redis", "rediss"}
        or not normalized_hostname
        or host_is_loopback
        or local_hostname
        or (port is not None and not 1 <= port <= 65535)
        or "#" in normalized_uri
        or (
            parsed_uri.path not in {"", "/"}
            and not re.fullmatch(r"/[0-9]+", parsed_uri.path)
        )
    ):
        raise RuntimeError(
            "Production RATELIMIT_STORAGE_URI must be a well-formed Redis URL (redis:// or rediss://)."
        )
    return normalized_uri


RATE_LIMIT_STORAGE_URI = validate_rate_limit_storage_uri(
    RATE_LIMIT_STORAGE_URI,
    production=os.environ.get("FLASK_ENV", "").strip().lower() == "production",
)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri=RATE_LIMIT_STORAGE_URI,
    strategy="fixed-window",
    in_memory_fallback_enabled=False,
    swallow_errors=False,
)
if RATE_LIMIT_STORAGE_URI.startswith("memory://"):
    logger.warning(
        "Rate-limit counters are process-local; they are not shared across workers or instances."
    )

@app.errorhandler(429)
def rate_limit_exceeded(e):
    """Réponse JSON propre en cas de dépassement du rate limit."""
    return jsonify({
        "error": "Trop de requêtes. Veuillez réessayer dans quelques minutes.",
        "retry_after": getattr(e, "description", None),
    }), 429

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://batiswift.com").rstrip("/")
BACKEND_URL = os.environ.get("BACKEND_URL", "https://agent-btp.onrender.com").rstrip("/")
DIRECT_REQUEST_CONSENT_VERSION = "direct-request-v1"
# Version du texte de consentement présenté dans le flux de demande
# « générale » (/api/client/request) pour autoriser la TRANSMISSION des
# coordonnées (nom + téléphone) à des artisans partenaires payants.
# Ne couvre PAS la prospection téléphonique ni électronique (finalités
# distinctes nécessitant leurs propres autorisations — voir
# docs/rgpd-consentement.md).
GENERAL_REQUEST_CONSENT_VERSION = "general-request-v1"
GENERAL_REQUEST_CONSENT_TEXT = (
    "J'autorise BâtiSwift à transmettre mon nom et mon numéro de téléphone "
    "aux artisans inscrits sur la marketplace qui achèteront ma demande de "
    "devis, afin qu'ils puissent me recontacter. Cette autorisation ne vaut "
    "pas autorisation de prospection commerciale téléphonique ou électronique."
)

CORS_ORIGINS = [
    FRONTEND_URL,
    "https://batiswift.com",
    "https://www.batiswift.com",
    "https://batiswift.onrender.com",
    "https://batiswift-admin.onrender.com",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

CORS(
    app,
    supports_credentials=True,
    origins=list(dict.fromkeys(CORS_ORIGINS)),
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-Requested-With",
        "Accept",
        "X-Admin-Secret",
    ],
    expose_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    max_age=3600,
)
# ============================================================
# MIDDLEWARE CORS EXPLICITE (complément à Flask-CORS)
# ============================================================
@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin", "")
    if origin and origin in CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, Authorization, X-Requested-With, Accept, X-Admin-Secret"
    )
    return response


def _persist_ai_usage_events(events):
    if not events:
        return
    try:
        with db.engine.begin() as connection:
            connection.execute(AIUsageEvent.__table__.insert(), events)
    except SQLAlchemyError:
        logger.exception("AI usage metrics could not be persisted.")


@app.after_request
def persist_ai_usage_events(response):
    _persist_ai_usage_events(getattr(g, "ai_usage_events", None))
    return response


def _persist_background_ai_usage_event(event):
    with app.app_context():
        _persist_ai_usage_events([event])


set_usage_sink(_persist_background_ai_usage_event)


@app.route("/api/admin/stats", methods=["OPTIONS"])
@app.route("/api/admin/leads", methods=["OPTIONS"])
@app.route("/api/admin/artisans", methods=["OPTIONS"])
@app.route("/api/admin/capacity", methods=["OPTIONS"])
@app.route("/api/admin/stripe/overview", methods=["OPTIONS"])
@app.route("/api/admin/stripe/payments", methods=["OPTIONS"])
@app.route("/api/admin/stripe/subscriptions", methods=["OPTIONS"])
@app.route("/api/admin/ai/usage", methods=["OPTIONS"])
@app.route("/api/admin/marketplace/metrics", methods=["OPTIONS"])
def admin_preflight():
    """Réponse explicite aux requêtes préflight OPTIONS pour les routes admin."""
    return ("", 204)


@app.route("/api/artisan/stripe/connect", methods=["OPTIONS"])
@app.route("/api/artisan/stripe/connect/refresh", methods=["OPTIONS"])
@app.route("/api/artisan/stripe/status", methods=["OPTIONS"])
@app.route("/api/artisan/dashboard-stats", methods=["OPTIONS"])
def stripe_preflight():
    """Réponse explicite aux requêtes préflight OPTIONS pour les routes Stripe."""
    return ("", 204)
IS_TEST_MODE = os.environ.get("IS_TEST_MODE", "false").lower() == "true"


def _production_environment(env=None):
    """Détecte un environnement de production (APP_ENV/FLASK_ENV/ENVIRONMENT/RENDER)."""
    env = os.environ if env is None else env
    production_markers = (
        env.get("APP_ENV", ""),
        env.get("FLASK_ENV", ""),
        env.get("ENVIRONMENT", ""),
    )
    return any(
        marker.strip().lower() in {"production", "prod"}
        for marker in production_markers
    ) or env.get("RENDER", "").strip().lower() in {"1", "true", "yes", "on"}


def validate_production_config(environ=None):
    """Reject known/default signing keys before serving a production app."""
    env = os.environ if environ is None else environ
    if not _production_environment(env):
        return True

    secret_key = env.get("SECRET_KEY", "")
    jwt_secret = env.get("JWT_SECRET", "")
    known_weak_values = {
        "batiswift-dev-secret-change-in-prod",
        "batiswift-jwt-secret-changez-en-prod",
        "change-me-in-production",
        "dev-secret-key-change-in-prod",
        "dev-jwt-secret-change-in-prod",
        "secret",
        "changeme",
    }

    for name, value in (("SECRET_KEY", secret_key), ("JWT_SECRET", jwt_secret)):
        if not value or len(value.encode("utf-8")) < 32:
            raise RuntimeError(
                f"{name} must be explicitly configured with at least 32 bytes in production."
            )
        if value.strip().lower() in known_weak_values:
            raise RuntimeError(f"{name} uses a known development placeholder in production.")

    admin_secret = env.get("ADMIN_SECRET", "")
    if len(admin_secret.encode("utf-8")) < 32 or admin_secret.strip().lower() in known_weak_values:
        raise RuntimeError("ADMIN_SECRET must be explicitly configured with at least 32 non-placeholder bytes in production.")
    if any(hmac.compare_digest(admin_secret, value) for value in (secret_key, jwt_secret)):
        raise RuntimeError("ADMIN_SECRET, SECRET_KEY and JWT_SECRET must be distinct in production.")

    if hmac.compare_digest(secret_key, jwt_secret):
        raise RuntimeError("SECRET_KEY and JWT_SECRET must be different in production.")

    try:
        expiration_hours = int(env.get("JWT_EXPIRATION_HOURS", "720"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("JWT_EXPIRATION_HOURS must be an integer.") from exc
    if not 1 <= expiration_hours <= 720:
        raise RuntimeError("JWT_EXPIRATION_HOURS must be between 1 and 720.")
    database_url = env.get("DATABASE_URL", "").strip().lower()
    if not database_url.startswith(("postgres://", "postgresql://", "postgresql+")):
        raise RuntimeError("DATABASE_URL must reference PostgreSQL in production.")
    payments_enabled = env.get("LEAD_PAYMENTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    paid_prices = any(env.get(name, "").strip() for name in (
        "STRIPE_PRICE_BATISWIFT_PRO",
        "STRIPE_SUBSCRIPTION_PRICE_ID",
        "STRIPE_PRICE_PRO_INDEPENDANT",
        "STRIPE_PRICE_PRO_EQUIPE",
    ))
    if payments_enabled or paid_prices:
        for name in ("STRIPE_SECRET_KEY", "STRIPE_PUBLISHABLE_KEY", "STRIPE_WEBHOOK_SECRET"):
            if not env.get(name, "").strip():
                raise RuntimeError(f"{name} is required when Stripe payments are enabled.")
    return True


PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 256


def is_valid_password(password):
    return (
        isinstance(password, str)
        and PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH
        and bool(password.strip())
    )


validate_production_config()


def _user_rate_limit_key():
    """Stable user bucket for authenticated APIs; default limits still cover IPs."""
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        try:
            payload = decode_agent_token(authorization[7:].strip())
            subject = str(payload.get("sub", "")).strip()
            if subject:
                return f"user:{subject}"
        except (jwt.InvalidTokenError, TypeError, ValueError):
            pass
    return f"anonymous:{get_remote_address()}"


def _account_rate_limit_key():
    """Use a normalized account identifier for unauthenticated auth endpoints."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return f"anonymous:{get_remote_address()}"
    email = data.get("email", "")
    if isinstance(email, str) and email.strip():
        return f"account:{email.strip().lower()}"
    token = data.get("token", "")
    if isinstance(token, str) and token:
        return "reset:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"anonymous:{get_remote_address()}"


# ============================================================
# INITIALISATION DE LA BASE — EN ARRIÈRE-PLAN
# ============================================================
# Sur Render (Gunicorn), le chargement du module DOIT être rapide :
# sinon le port-scan timeout et le déploiement échoue.
# On lance donc `init_db` dans un thread daemon qui ne bloque PAS
# l'ouverture du port. Un Event sert de filet de sécurité pour
# les toutes premières requêtes si l'init n'est pas encore finie.

import threading

_db_init_done = False
_db_init_lock = threading.Lock()


def _run_init_db():
    """Initialise la base + log le moteur utilisé. Idempotent."""
    global _db_init_done
    if _db_init_done:
        return
    with _db_init_lock:
        if _db_init_done:
            return
        try:
            with app.app_context():
                logger.info("🔄 Initialisation de la base en arrière-plan…")
                init_db(app)
                try:
                    logger.info(
                        "🔎 Moteur SQLAlchemy utilisé : %s",
                        db.engine.dialect.name,
                    )
                except Exception as exc:
                    logger.warning("Diagnostic moteur indisponible : %s", exc)
            _db_init_done = True
            logger.info("✅ Base de données initialisée et schéma vérifié.")
        except Exception:
            logger.exception("❌ Erreur d'initialisation de la base.")


# Lancement en arrière-plan : Gunicorn peut ouvrir le port immédiatement.
threading.Thread(
    target=_run_init_db,
    daemon=True,
    name="batiswift-db-init",
).start()


@app.before_request
def _ensure_db_ready():
    """Filet de sécurité : si le thread d'init a été perdu (fork Gunicorn)
    ou n'a pas encore fini, on init de manière synchrone ici.
    Au pire, la première requête est un peu plus lente.
    """
    if request.path in ("/api/health", "/api/ready"):
        return
    if not _db_init_done:
        _run_init_db()


# ============================================================
# JWT
# ============================================================
# Jeton agent-btp : HS256 avec SON PROPRE secret (jamais partagé avec Laz).
# Les nouveaux jetons portent iss/aud ; les anciens jetons sans ces claims
# restent acceptés après validation de la signature et de l'expiration.
JWT_ISSUER = os.environ.get("JWT_ISSUER", "agent-btp")
JWT_AUDIENCE = os.environ.get("JWT_AUDIENCE", "batiswift-ecosystem")
JWT_EXPIRATION_HOURS = int(os.environ.get("JWT_EXPIRATION_HOURS", "168"))

_jwt_secret_env = os.environ.get("JWT_SECRET", "").strip()
if _jwt_secret_env:
    JWT_SECRET = _jwt_secret_env
elif _production_environment():
    # En production, AUCUN repli sur la SECRET_KEY Flask : refus de démarrage.
    raise RuntimeError(
        "JWT_SECRET must be explicitly configured in production "
        "(no fallback on Flask SECRET_KEY)."
    )
else:
    # Développement uniquement : repli toléré sur la SECRET_KEY Flask.
    JWT_SECRET = app.config["SECRET_KEY"]


def create_token(artisan_id):
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(artisan_id),
        "iat": now,
        "exp": now + timedelta(hours=JWT_EXPIRATION_HOURS),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_agent_token(token):
    """Valide un jeton interne HS256, avec compatibilite des anciens jetons.

    Les nouveaux jetons doivent porter les claims ``iss`` et ``aud`` attendus.
    Les jetons historiques sans ces claims mais avec une expiration valide
    restent acceptes. Un claim present mais incorrect, ou une expiration
    absente, est toujours refuse.
    """
    try:
        return jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            issuer=JWT_ISSUER,
            audience=JWT_AUDIENCE,
        )
    except (
        jwt.MissingRequiredClaimError,
        jwt.InvalidIssuerError,
        jwt.InvalidAudienceError,
    ) as strict_error:
        payload = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            options={"verify_iss": False, "verify_aud": False},
        )
        if (
            payload.get("iss") is not None
            or payload.get("aud") is not None
            or payload.get("exp") is None
        ):
            raise strict_error
        return payload


def get_auth0_validator() -> Auth0TokenValidator:
    """Validateur Auth0 paresseux, partagé via ``current_app.extensions``.

    Les tests peuvent injecter un validateur factice dans
    ``current_app.extensions["auth0_token_validator"]``.
    """
    validator = current_app.extensions.get("auth0_token_validator")
    if validator is None:
        validator = Auth0TokenValidator.from_env()
        current_app.extensions["auth0_token_validator"] = validator
    return validator


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Token manquant."}), 401

        token = auth_header[7:].strip()
        if not token:
            return jsonify({"error": "Token manquant."}), 401

        # 1. JWT interne Agent BTP (HS256), nouveaux et anciens jetons.
        #    Les messages d'erreur historiques sont conserves.
        payload = None
        internal_error = ("Token invalide.", 401)
        try:
            payload = decode_agent_token(token)
        except jwt.ExpiredSignatureError:
            internal_error = ("Token expiré.", 401)
        except jwt.InvalidTokenError:
            internal_error = ("Token invalide.", 401)

        if payload is not None:
            artisan_id = payload.get("sub")
            if not artisan_id:
                return jsonify({"error": "Token invalide."}), 401
            try:
                request.artisan_id = int(artisan_id)
            except (ValueError, TypeError):
                return jsonify({"error": "Token invalide."}), 401
            request.auth_method = "internal"
            return f(*args, **kwargs)

        # 2. Repli : Access Token Auth0 valide (RS256/JWKS, iss + aud Auth0).
        #    Le compte est résolu par (iss, sub) déjà associé ; AUCUNE
        #    création ou association automatique n'a lieu ici.
        try:
            claims = get_auth0_validator().decode_access_token(token)
        except Auth0Error:
            claims = None
        if claims is not None:
            artisan = Artisan.query.filter_by(
                auth0_issuer=claims["iss"], auth0_sub=claims["sub"]
            ).first()
            if artisan is not None:
                request.artisan_id = artisan.id
                request.auth_method = "auth0"
                request.auth0_claims = claims
                return f(*args, **kwargs)

        message, status = internal_error
        return jsonify({"error": message}), status

    return decorated


def require_auth0_permission(permission):
    """Exige un Access Token Auth0 portant la permission ``permission``.

    À appliquer aux routes protégées qui doivent exiger un jeton Auth0
    (les routes historiques restent compatibles avec le JWT interne via
    ``require_auth`` / ``require_artisan``).
    """
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return jsonify({"error": "Token manquant."}), 401
            token = auth_header[7:].strip()
            try:
                claims = get_auth0_validator().decode_access_token(token)
            except Auth0NotConfiguredError:
                return jsonify({"error": "Authentification Auth0 non configurée."}), 503
            except Auth0TokenError:
                return jsonify({"error": "Token invalide."}), 401
            if permission not in get_auth0_validator().permissions_of(claims):
                return jsonify({"error": "Permission insuffisante."}), 403
            artisan = Artisan.query.filter_by(
                auth0_issuer=claims["iss"], auth0_sub=claims["sub"]
            ).first()
            if artisan is None:
                return jsonify({"error": "Compte introuvable."}), 404
            request.artisan_id = artisan.id
            request.auth_method = "auth0"
            request.auth0_claims = claims
            return f(*args, **kwargs)

        return decorated

    return decorator


def require_artisan(f):
    """Auth + vérification du rôle artisan pour les routes réservées aux artisans."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        artisan = db.session.get(Artisan, request.artisan_id)
        if not artisan:
            return jsonify({"error": "Compte introuvable."}), 404
        if getattr(artisan, "role", "artisan") != "artisan":
            return jsonify({"error": "Cette fonctionnalité est réservée aux artisans."}), 403
        if not getattr(artisan, "confirmed", True):
            return jsonify({"error": "Veuillez confirmer votre adresse email."}), 403
        return f(*args, **kwargs)

    return decorated

# ============================================================
# BLUEPRINT BÂTISWIFT AI
# ============================================================
# Les fonctions d'envoi sont résolues au moment de l'appel (elles sont définies plus bas dans ce fichier).
ai_blueprint = init_ai_blueprint(require_artisan, services={
    "send_sms": lambda to, msg: send_sms(to, msg),
    "send_whatsapp": lambda to, msg: send_whatsapp(to, msg),
    "send_email": lambda to, subject, html_content: send_brevo_email(to, subject, html_content),
    "user_rate_limit": lambda limit: limiter.limit(
        limit, key_func=_user_rate_limit_key
    ),
})
app.register_blueprint(ai_blueprint, url_prefix="/api/ai")


def require_pro(f):
    """Auth + rôle artisan + droit Pro actif dans le registre central.

    Le registre (Entitlement) est l'unique reference des decisions de droits.
    Les champs legacy Artisan.plan/subscription_active ne donnent aucun droit.
    """
    @wraps(f)
    @require_artisan
    def decorated(*args, **kwargs):
        artisan = db.session.get(Artisan, request.artisan_id)
        if not artisan:
            return jsonify({"error": "Compte introuvable."}), 404
        rights = get_effective_rights(artisan.id)
        if not rights.get("pro_active"):
            return jsonify({"error": "Cette fonctionnalité est réservée aux abonnés BâtiSwift Pro."}), 403
        return f(*args, **kwargs)

    return decorated

# ============================================================
# SERVICES EXTERNES
# ============================================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    gemini_model = genai.GenerativeModel(os.environ.get("GEMINI_MODEL", "gemini-3.6-flash"))
else:
    gemini_model = None
    logger.warning("GEMINI_API_KEY non définie. L'agent IA ne fonctionnera pas.")

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")
# Prix par défaut (niveau « intermediaire ») pour les leads sans tarif
# calculé ; le prix réel de chaque lead est stocké en base (Lead.price_cents)
# et déterminé côté serveur par lead_pricing.py (grille 5/10/30/50 €).
LEAD_PRICE_CENTS = 1000
LEAD_CURRENCY = "eur"
LEAD_PAYMENT_RESERVATION_MINUTES = 15

INFOBIP_API_KEY = os.environ.get("INFOBIP_API_KEY", "")
INFOBIP_BASE_URL = os.environ.get("INFOBIP_BASE_URL", "https://api.infobip.com").rstrip("/")
INFOBIP_SENDER = os.environ.get("INFOBIP_SENDER", "447860099299")

DEEPL_API_KEY = os.environ.get("DEEPL_API_KEY", "")
DEEPL_BASE_URL = os.environ.get("DEEPL_BASE_URL", "https://api-free.deepl.com").rstrip("/")

BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "contact@batiswift.com")
BREVO_SENDER_NAME = os.environ.get("BREVO_SENDER_NAME", "BâtiSwift")

# ============================================================
# GÉOCODAGE & DISTANCE
# ============================================================
@lru_cache(maxsize=512)
def geocode_ville(ville):
    """Géocode une ville avec un petit cache mémoire pour éviter les appels répétitifs."""
    ville = (ville or "").strip()
    if not ville:
        return None, None

    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": ville, "format": "json", "limit": 1, "countrycodes": "fr"},
            headers={"User-Agent": "BatiSwift/2.3 contact@batiswift.com"},
            timeout=5,
        )
        response.raise_for_status()
        data = response.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as exc:
        logger.warning("Erreur géocodage %s: %s", ville, exc)

    return None, None


def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


register_pro_routes(
    app,
    require_artisan,
    geocode_ville,
    haversine,
    stripe,
    FRONTEND_URL,
    user_rate_limit=lambda limit: limiter.limit(
        limit, key_func=_user_rate_limit_key
    ),
    lead_price_cents=LEAD_PRICE_CENTS,
)

register_entitlement_routes(
    app,
    user_rate_limit=lambda limit: limiter.limit(
        limit, key_func=_user_rate_limit_key
    ),
)


from company_ecosystem_routes import register_company_ecosystem_routes

register_company_ecosystem_routes(
    app,
    require_artisan,
    user_rate_limit=lambda limit: limiter.limit(
        limit, key_func=_user_rate_limit_key
    ),
    invitation_email_sender=lambda to, subject, html: send_brevo_email(
        to, subject, html
    ),
    frontend_url=FRONTEND_URL,
)


def lead_contact_access_refusal_reason(artisan, lead):
    """Retourne le motif de refus d'accès aux coordonnées, ou None si autorisé.

    RGPD : l'accès aux coordonnées d'un lead suppose que l'artisan en est
    l'acheteur exclusif (statut « acheté ») ET que la personne a autorisé
    la transmission de ses coordonnées (consentement_coordonnees).
    Les leads historiques sans consentement démontré restent bloqués :
    aucun faux consentement n'est créé pour les rendre commercialisables.
    """
    if not artisan or not lead:
        return "artisan_ou_lead_invalide"
    if lead.artisan_id is None:
        return "lead_non_attribue"
    if lead.artisan_id != artisan.id:
        return "lead_appartient_a_un_autre_artisan"
    if lead.statut != "acheté":
        return "lead_non_achete"
    if not getattr(lead, "consentement_coordonnees", False):
        return "consentement_transmission_absent"
    return None


def artisan_can_access_lead_contact(artisan, lead):
    """Contrôle d'accès centralisé aux coordonnées privées d'un lead."""
    return lead_contact_access_refusal_reason(artisan, lead) is None


def log_lead_access(artisan_id, lead_id):
    """Ajoute une ligne dans lead_access_logs.

    On ne commit PAS ici : c'est à l'appelant de décider quand
    valider la transaction, pour regrouper plusieurs logs en un
    seul commit si nécessaire.

    La fonction est silencieuse en cas d'erreur : un échec de log
    ne doit JAMAIS bloquer la consultation ou l'achat du lead.
    """
    try:
        entry = LeadAccessLog(
            artisan_id=artisan_id,
            lead_id=lead_id,
        )
        db.session.add(entry)
    except Exception as exc:
        logger.warning(
            "Impossible de tracer l'accès artisan=%s lead=%s : %s",
            artisan_id, lead_id, exc,
        )


def log_lead_access_refusal(artisan_id, lead_id, motif):
    """Journalise un REFUS d'accès aux coordonnées (RGPD / sécurité).

    Trace en base (lead_access_logs.refuse=True, motif) et dans les logs
    applicatifs tout accès refusé, notamment lorsque l'autorisation de
    transmission des coordonnées est absente. Silencieuse en cas d'erreur.
    """
    logger.warning(
        "Accès coordonnées REFUSÉ artisan=%s lead=%s motif=%s",
        artisan_id, lead_id, motif,
    )
    try:
        entry = LeadAccessLog(
            artisan_id=artisan_id,
            lead_id=lead_id,
            refuse=True,
            motif=str(motif)[:120],
        )
        db.session.add(entry)
    except Exception as exc:
        logger.warning(
            "Impossible de tracer le refus artisan=%s lead=%s : %s",
            artisan_id, lead_id, exc,
        )
# ============================================================
# GEMINI — QUALIFICATION
# ============================================================
QUALIFICATION_PROMPT = """Tu es l'assistant IA de BâtiSwift, plateforme de mise en relation entre clients et artisans BTP qualifiés (plombiers, électriciens, peintres, maçons, chauffagistes, serruriers).

Ton rôle : qualifier la demande du client de façon naturelle, chaleureuse et professionnelle en français.

RÈGLES :
1. Réponds en 2-3 phrases maximum, ton professionnel et rassurant.
2. Si le problème et la ville sont clairs → qualification_complete: true
3. Sinon → pose UNE seule question précise et qualification_complete: false
4. Pour les urgences (fuite d'eau active, coupure électrique dangereuse) → urgence: "immediate"
5. Ne mentionne JAMAIS le JSON dans ta réponse.

TERMINE TOUJOURS ta réponse par :
DATA:{"type_travaux":"plomberie|electricite|peinture|maconnerie|chauffage|serrurerie|autre","urgence":"immediate|normale|faible","localisation":"ville ou null","contact":"telephone ou null","description_qualifiee":"résumé en 1 phrase","qualification_complete":true ou false}

Le JSON doit être sur UNE SEULE LIGNE sans espace après DATA:"""


def parse_ai_response(full_text):
    """Sépare le texte utilisateur du bloc DATA JSON généré par Gemini."""
    if "DATA:" not in full_text:
        return full_text.strip(), {}

    text_part, json_part = full_text.split("DATA:", 1)
    json_line = json_part.strip().splitlines()[0].strip()
    try:
        qualification = json.loads(json_line)
    except (json.JSONDecodeError, TypeError):
        logger.warning("JSON de qualification Gemini invalide: %s", json_line)
        qualification = {}
    return text_part.strip(), qualification


parse_claude_response = parse_ai_response

# ============================================================
# DEEPL
# ============================================================
def translate_text(text, target_lang="FR", source_lang=None):
    if not DEEPL_API_KEY:
        return text

    params = {
        "auth_key": DEEPL_API_KEY,
        "text": text,
        "target_lang": target_lang,
    }
    if source_lang:
        params["source_lang"] = source_lang

    try:
        response = requests.post(
            f"{DEEPL_BASE_URL}/v2/translate",
            data=params,
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("translations", [{}])[0].get("text", text)
    except Exception as exc:
        logger.error("DeepL error: %s", exc)
        return text

# ============================================================
# NOTIFICATIONS
# ============================================================
def send_whatsapp(to: str, message: str) -> bool:
    if not INFOBIP_API_KEY or not to:
        return False

    try:
        response = requests.post(
            f"{INFOBIP_BASE_URL}/whatsapp/1/message/text",
            headers={
                "Authorization": f"App {INFOBIP_API_KEY}",
                "Content-Type": "application/json",
            },
            json={"from": INFOBIP_SENDER, "to": to, "content": {"text": message}},
            timeout=10,
        )
        if response.status_code not in (200, 201, 202):
            logger.error("Infobip WhatsApp %s: %s", response.status_code, response.text)
            return False
        return True
    except requests.RequestException as exc:
        logger.error("Infobip WhatsApp error: %s", exc)
        return False


def send_sms(to: str, message: str) -> bool:
    if not INFOBIP_API_KEY or not to:
        return False

    try:
        response = requests.post(
            f"{INFOBIP_BASE_URL}/sms/2/text/advanced",
            headers={
                "Authorization": f"App {INFOBIP_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "messages": [{
                    "from": INFOBIP_SENDER,
                    "destinations": [{"to": to}],
                    "text": message,
                }]
            },
            timeout=10,
        )
        if response.status_code not in (200, 201, 202):
            logger.error("Infobip SMS %s: %s", response.status_code, response.text)
            return False
        return True
    except requests.RequestException as exc:
        logger.error("Infobip SMS error: %s", exc)
        return False

# ============================================================
# TOKENS
# ============================================================
def generate_confirmation_token():
    return secrets.token_urlsafe(32)


def generate_reset_token():
    return secrets.token_urlsafe(32)

# ============================================================
# BREVO
# ============================================================
def send_brevo_email(to_email: str, subject: str, html_content: str) -> bool:
    if not BREVO_API_KEY or not to_email:
        logger.warning("BREVO_API_KEY manquant ou email absent, email non envoyé.")
        return False

    try:
        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": BREVO_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "sender": {"name": BREVO_SENDER_NAME, "email": BREVO_SENDER_EMAIL},
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": html_content,
            },
            timeout=10,
        )
        if response.status_code in (200, 201, 202):
            logger.info("Email envoyé à %s — %s", to_email, subject)
            return True
        logger.error("Brevo %s: %s", response.status_code, response.text)
        return False
    except requests.RequestException as exc:
        logger.error("Exception Brevo: %s", exc)
        return False


def send_confirmation_email(artisan):
    if not getattr(artisan, "email", None) or not getattr(artisan, "confirmation_token", None):
        return False

    confirmation_link = f"{BACKEND_URL}/api/confirm/{artisan.confirmation_token}"
    subject = "✅ Confirmez votre inscription – BâtiSwift"
    html_content = f"""
    <!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
    <body style="font-family:Arial,sans-serif;background:#F5F0EB;padding:40px 20px;">
      <div style="max-width:520px;margin:0 auto;background:#fff;border-radius:22px;padding:48px 36px;">
        <h1 style="color:#2B2B2B;">✅ Bienvenue, {artisan.nom} !</h1>
        <p>Merci de vous être inscrit sur <strong>BâtiSwift</strong>.</p>
        <p>Pour activer votre compte et recevoir des leads qualifiés, confirmez votre adresse email :</p>
        <p style="text-align:center;margin:32px 0;"><a href="{confirmation_link}" style="background:#2B2B2B;color:#fff;padding:14px 32px;border-radius:50px;text-decoration:none;">Confirmer mon email</a></p>
        <p style="font-size:13px;color:#8B8B8B;">Si vous n'avez pas créé de compte, ignorez cet email.</p>
        <p style="font-size:12px;color:#8B8B8B;text-align:center;margin-top:32px;">© 2026 BâtiSwift</p>
      </div>
    </body></html>
    """
    return send_brevo_email(artisan.email, subject, html_content)


def generate_json_email(prompt, fallback_subject, fallback_html):
    try:
        content = run_text(prompt)
        start = content.find("{")
        end = content.rfind("}")
        if start >= 0 and end > start:
            return json.loads(content[start:end + 1])
        return {"subject": fallback_subject, "html": content}
    except Exception as exc:
        logger.error("Erreur génération email Gemini: %s", exc)
        return {"subject": fallback_subject, "html": fallback_html}


def generate_welcome_content(artisan):
    prompt = f"""Rédige un email HTML de bienvenue pour un artisan qui vient de confirmer son compte BâtiSwift.
Artisan : {artisan.nom}
Spécialité : {getattr(artisan, 'specialite', '')}
Présente brièvement : leads géolocalisés, agent IA 24h/24, alertes WhatsApp et dashboard simple.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
    return generate_json_email(
        prompt,
        "🎉 Bienvenue sur BâtiSwift !",
        f"<p>Bonjour {artisan.nom},</p><p>Votre compte BâtiSwift est désormais actif.</p><p><a href=\"{FRONTEND_URL}/dashboard.html\">Accéder au dashboard</a></p>",
    )


def send_welcome_email(artisan):
    if not getattr(artisan, "email", None):
        return False
    content = generate_welcome_content(artisan)
    return send_brevo_email(artisan.email, content.get("subject", "Bienvenue sur BâtiSwift"), content.get("html", "<p>Bienvenue sur BâtiSwift.</p>"))


def generate_email_content(type_email, artisan, lead=None, extra=None):
    # RGPD : les coordonnées du client ne sont jamais transmises par email
    # à un artisan sans autorisation de transmission.
    contact_autorise = bool(
        lead is not None and getattr(lead, "consentement_coordonnees", False)
    )
    if type_email == "new_lead":
        prompt = f"""Rédige un email HTML court pour l'artisan {artisan.nom} concernant un nouveau lead disponible.
Lead : {lead.client_ville} — {lead.type_travaux} — urgence {lead.urgence} — {(lead.description or '')[:160]}.
Invite à consulter le dashboard pour acheter le lead (10€).
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = ("🔔 Nouveau lead BâtiSwift", f"<p>Nouveau lead à {lead.client_ville} pour {lead.type_travaux}.</p><p><a href=\"{FRONTEND_URL}/dashboard.html\">Voir le lead</a></p>")
    elif type_email == "lead_purchased":
        if contact_autorise:
            prompt = f"""Rédige un email HTML de confirmation pour {artisan.nom} qui vient d'acheter un lead.
Client : {lead.client_nom} — téléphone : {lead.client_telephone} — ville : {lead.client_ville} — travaux : {lead.type_travaux} — description : {lead.description}.
Inclure toutes les coordonnées et les prochaines étapes.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
            fallback = ("✅ Lead acheté – BâtiSwift", f"<p>Client : {lead.client_nom}</p><p>Téléphone : {lead.client_telephone}</p><p>Ville : {lead.client_ville}</p><p>Travaux : {lead.type_travaux}</p>")
        else:
            prompt = f"""Rédige un email HTML de confirmation pour {artisan.nom} qui vient d'acheter un lead.
NE JAMAIS mentionner de nom ou téléphone client (autorisation de transmission absente).
Ville : {lead.client_ville} — travaux : {lead.type_travaux}.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
            fallback = ("✅ Lead acheté – BâtiSwift", f"<p>Lead acheté à {lead.client_ville} pour {lead.type_travaux}.</p><p>Coordonnées client non transmissibles (autorisation absente).</p>")
    elif type_email == "relance_devis":
        client_nom = (extra or {}).get("client_nom", "le client")
        if lead is not None and not contact_autorise:
            client_nom = "le client"
        days = (extra or {}).get("days", 4)
        prompt = f"""Rédige un email HTML de relance pour l'artisan {artisan.nom} concernant un devis envoyé à {client_nom} il y a {days} jours. Encourage une relance rapide et propose un court modèle de message.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = (f"📧 Relance devis J+{days}", f"<p>Pensez à relancer {client_nom} pour votre devis envoyé il y a {days} jours.</p>")
    elif type_email == "demande_avis":
        prompt = f"""Rédige un email HTML pour demander à {lead.client_nom} de laisser un avis après un chantier réalisé par {artisan.nom}. Travaux : {lead.type_travaux}. Utilise ce lien : {FRONTEND_URL}/avis.html?lead_id={lead.id}&artisan_id={artisan.id}.
Réponds uniquement avec un JSON valide : {{"subject":"...","html":"..."}}"""
        fallback = ("⭐ Votre avis compte pour BâtiSwift", f"<p>Merci pour votre confiance. <a href=\"{FRONTEND_URL}/avis.html?lead_id={lead.id}&artisan_id={artisan.id}\">Laisser un avis</a></p>")
    else:
        return {"subject": "Message de BâtiSwift", "html": "<p>Bonjour, voici un message de BâtiSwift.</p>"}

    return generate_json_email(prompt, fallback[0], fallback[1])


def send_new_lead_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("new_lead", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Nouveau lead"), content.get("html", "<p>Nouveau lead disponible.</p>"))


def send_lead_purchased_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("lead_purchased", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Lead acheté"), content.get("html", "<p>Votre lead a été acheté.</p>"))


def send_relance_email(artisan, lead, statut_lead, days):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("relance_devis", artisan, lead, {"client_nom": lead.client_nom, "days": days, "statut_lead": statut_lead})
        send_brevo_email(artisan.email, content.get("subject", "Relance"), content.get("html", "<p>Pensez à relancer votre client.</p>"))


def send_avis_email(artisan, lead):
    if getattr(artisan, "email", None) and getattr(artisan, "notif_email", True):
        content = generate_email_content("demande_avis", artisan, lead)
        send_brevo_email(artisan.email, content.get("subject", "Demande d'avis"), content.get("html", "<p>Pensez à demander un avis.</p>"))

# ============================================================
# NOTIFICATION ARTISANS
# ============================================================
def can_notify_artisan(artisan, lead):
    """Vérifie si un artisan doit recevoir une notification pour ce lead.
    
    Pour une demande directe : seul l'artisan ciblé (direct_artisan_id) doit être notifié.
    Pour une demande générale : tous les artisans éligibles (zone géographique) sont notifiés.
    """
    # Demande directe : seul l'artisan ciblé
    if lead.demande_type == "directe":
        return artisan.id == lead.direct_artisan_id
    
    # Demande générale : vérification de la zone géographique
    has_coords = (
        artisan.latitude is not None
        and artisan.longitude is not None
        and lead.latitude is not None
        and lead.longitude is not None
    )
    
    if has_coords:
        distance = haversine(
            artisan.latitude, artisan.longitude,
            lead.latitude, lead.longitude,
        )
        return distance <= (artisan.rayon or 30)
    else:
        if not artisan.ville or not lead.client_ville:
            return False
        return artisan.ville.strip().casefold() == lead.client_ville.strip().casefold()


def should_send_notification(destinataire_type, destinataire_id, notification_type, lead_id=None, event_id=None):
    event_id = _notification_event_id(notification_type, lead_id, event_id)
    existing = Notification.query.filter_by(
        destinataire_type=destinataire_type,
        destinataire_id=destinataire_id,
        type=notification_type,
        lead_id=lead_id,
        event_id=event_id
    ).first()
    return existing is None or existing.statut == "failed"


def _notification_event_id(notification_type, lead_id, event_id):
    if event_id:
        return str(event_id)[:100]
    if lead_id is not None:
        return f"{notification_type}:lead:{lead_id}"[:100]
    return str(uuid.uuid4())


def _find_notification_by_key(idempotency_key):
    for attempt in range(8):
        try:
            return Notification.query.filter_by(
                idempotency_key=idempotency_key,
            ).first()
        except OperationalError as exc:
            db.session.rollback()
            if "locked" not in str(exc).lower() or attempt == 7:
                raise
            time.sleep(0.01 * (attempt + 1))


def _claim_notification(
    destinataire_type,
    destinataire_id,
    notification_type,
    lead_id,
    artisan_id,
    canal,
    event_id,
    titre,
    message,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    event_id = _notification_event_id(notification_type, lead_id, event_id)
    idempotency_key = Notification.create_unique_key(
        destinataire_type,
        destinataire_id,
        notification_type,
        lead_id=lead_id,
        event_id=event_id,
        canal=canal,
    )
    existing = _find_notification_by_key(idempotency_key)
    if existing:
        notification_id = existing.id
        if existing.statut in {"sent", "read"}:
            return notification_id, existing.statut, False
        retry_stale_pending = (
            existing.statut == "pending"
            and existing.updated_at is not None
            and existing.updated_at
            < now - timedelta(hours=1)
        )
        if existing.statut != "failed" and not retry_stale_pending:
            return notification_id, existing.statut, False
        retry_query = Notification.query.filter_by(
            id=existing.id,
            statut=existing.statut,
        )
        if existing.statut == "pending":
            retry_query = retry_query.filter(
                Notification.updated_at == existing.updated_at,
            )
        updated = retry_query.update(
            {
                "statut": "pending",
                "attempt_count": Notification.attempt_count + 1,
                "error_message": None,
                "sent_at": None,
                "updated_at": now,
            },
            synchronize_session=False,
        )
        if updated != 1:
            db.session.rollback()
            return None, None, False
        db.session.commit()
        return notification_id, "pending", True

    notification = Notification(
        destinataire_type=destinataire_type,
        destinataire_id=destinataire_id,
        type=notification_type,
        titre=titre,
        message=message,
        lead_id=lead_id,
        artisan_id=artisan_id,
        canal=canal,
        statut="pending",
        event_id=event_id,
        idempotency_key=idempotency_key,
        attempt_count=1,
        created_at=now,
        updated_at=now,
    )
    db.session.add(notification)
    try:
        db.session.flush()
        notification_id = notification.id
        db.session.commit()
        return notification_id, "pending", True
    except IntegrityError:
        db.session.rollback()
        existing = _find_notification_by_key(idempotency_key)
        if not existing:
            return None, None, False
        return existing.id, existing.statut, False
    except OperationalError as exc:
        db.session.rollback()
        if "locked" not in str(exc).lower():
            raise
        existing = _find_notification_by_key(idempotency_key)
        if not existing:
            return None, None, False
        return existing.id, existing.statut, False


def _finish_notification(notification_id, success, error_message=None):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    status = "sent" if success else "failed"
    values = {
        "statut": status,
        "error_message": None if success else error_message,
        "sent_at": now if success else None,
        "updated_at": now,
    }

    # Release the read transaction opened while claiming the notification before
    # upgrading it to a write transaction (notably needed by SQLite).
    db.session.rollback()
    for attempt in range(5):
        try:
            updated = Notification.query.filter_by(
                id=notification_id,
                statut="pending",
            ).update(values, synchronize_session=False)
            if updated != 1:
                db.session.rollback()
                raise RuntimeError(
                    f"Notification {notification_id} n'est plus en attente."
                )
            db.session.commit()
            return
        except OperationalError as exc:
            db.session.rollback()
            if (
                "locked" not in str(exc).lower()
                or attempt == 4
            ):
                raise
            time.sleep(0.01 * (attempt + 1))


def log_notification(destinataire_type, destinataire_id, notification_type, lead_id=None, 
                     artisan_id=None, canal=None, statut='sent', error_message=None, 
                     event_id=None, titre=None, message=None):
    """Enregistre une notification dans la base de données."""
    try:
        event_id = _notification_event_id(notification_type, lead_id, event_id)
        notification = Notification(
            destinataire_type=destinataire_type,
            destinataire_id=destinataire_id,
            type=notification_type,
            titre=titre,
            message=message,
            lead_id=lead_id,
            artisan_id=artisan_id,
            canal=canal,
            statut=statut,
            error_message=error_message,
            event_id=event_id,
            idempotency_key=Notification.create_unique_key(
                destinataire_type,
                destinataire_id,
                notification_type,
                lead_id=lead_id,
                event_id=event_id,
                canal=canal,
            ),
            attempt_count=1,
            sent_at=(
                datetime.now(timezone.utc).replace(tzinfo=None)
                if statut == "sent"
                else None
            ),
        )
        db.session.add(notification)
        db.session.commit()
        return notification
    except Exception as exc:
        db.session.rollback()
        logger.error(f"Erreur enregistrement notification {notification_type}: {exc}")
        return None


def send_notification_to_artisan(artisan, notification_type, lead, canal=None, titre=None, message=None, event_id=None):
    """Envoie une notification à un artisan spécifique.
    
    Respecte les préférences de notification de l'artisan.
    Évite les doublons via la table Notification.
    
    Args:
        artisan: L'artisan destinataire (objet Artisan avec les attributs nécessaires)
        notification_type: Type de notification (ex: 'new_lead', 'lead_purchased')
        lead: Le lead concerné (objet Lead)
        canal: Canal spécifique (whatsapp, email, sms) ou None pour tous
        titre: Titre de la notification (optionnel)
        message: Message de la notification (optionnel)
        event_id: ID de l'événement source pour éviter les doublons (ex: PaymentIntent ID)
    
    Note: Cette fonction doit être appelée dans un contexte Flask app_context pour accéder à la base.
          Les objets artisan et lead doivent être attachés à une session SQLAlchemy valide.
    """
    if not artisan or not lead:
        return False
    
    # Extraire les IDs
    artisan_id = artisan.id if hasattr(artisan, 'id') else artisan
    lead_id = lead.id if hasattr(lead, 'id') else lead

    if (
        getattr(lead, "demande_type", None) == "directe"
        and artisan_id != lead.direct_artisan_id
    ):
        logger.warning(
            "Notification directe refusée pour artisan %s et lead %s",
            artisan_id,
            lead_id,
        )
        return False
    
    # Préparer les messages par défaut si non fournis
    if not titre or not message:
        titre, message = generate_notification_content(notification_type, artisan, lead)
    enabled_channels = {
        "whatsapp": getattr(artisan, "notif_whatsapp", True),
        "email": getattr(artisan, "notif_email", True),
        "sms": getattr(artisan, "notif_sms", True),
    }
    channels = (
        [canal] if canal in enabled_channels and enabled_channels[canal]
        else [] if canal
        else [channel for channel, enabled in enabled_channels.items() if enabled]
    )

    if not channels:
        log_notification(
            "artisan",
            artisan_id,
            notification_type,
            lead_id=lead_id,
            artisan_id=artisan_id,
            statut="skipped",
            error_message="Aucun canal de notification activé.",
            event_id=event_id,
            titre=titre,
            message=message,
        )
        return False

    event_id = _notification_event_id(notification_type, lead_id, event_id)
    any_succeeded = False
    for channel in channels:
        enabled = (
            channel == "whatsapp" and getattr(artisan, "notif_whatsapp", True)
        ) or (
            channel == "email" and getattr(artisan, "notif_email", True)
        ) or (
            channel == "sms" and getattr(artisan, "notif_sms", True)
        )
        if not enabled:
            continue

        notification_id, notification_status, claimed = _claim_notification(
            "artisan",
            artisan_id,
            notification_type,
            lead_id,
            artisan_id,
            channel,
            event_id,
            titre,
            message,
        )
        if not claimed:
            if notification_status in {"sent", "read"}:
                any_succeeded = True
            continue

        try:
            if channel == "whatsapp":
                success = send_whatsapp(artisan.telephone, message)
            elif channel == "email":
                success = send_brevo_email(artisan.email, titre, message)
            elif channel == "sms":
                success = send_sms(artisan.telephone, message)
            else:
                success = False
        except Exception as exc:
            logger.exception(
                "Échec notification %s canal=%s artisan=%s lead=%s",
                notification_type,
                channel,
                artisan_id,
                lead_id,
            )
            success = False
            error_message = str(exc)[:500]
        else:
            error_message = (
                None if success else "Échec d'envoi sur le canal " + channel
            )

        try:
            _finish_notification(notification_id, success, error_message)
        except Exception:
            db.session.rollback()
            logger.exception(
                "Impossible d'enregistrer l'état notification id=%s",
                notification_id,
            )
            continue
        any_succeeded = any_succeeded or success

    return any_succeeded


def send_notification_to_client(artisan, notification_type, lead, event_id, titre, message):
    if not artisan or not lead or not lead.client_telephone:
        return False

    channels = [
        channel
        for channel, enabled in (
            ("whatsapp", getattr(artisan, "notif_whatsapp", True)),
            ("sms", getattr(artisan, "notif_sms", True)),
        )
        if enabled
    ]
    if not channels:
        log_notification(
            "client",
            lead.client_id or 0,
            notification_type,
            lead_id=lead.id,
            artisan_id=artisan.id,
            statut="skipped",
            error_message="Aucun canal de notification activé.",
            event_id=event_id,
            titre=titre,
            message=message,
        )
        return False

    any_succeeded = False
    for channel in channels:
        notification_id, notification_status, claimed = _claim_notification(
            "client",
            lead.client_id or 0,
            notification_type,
            lead.id,
            artisan.id,
            channel,
            event_id,
            titre,
            message,
        )
        if not claimed:
            if notification_status in {"sent", "read"}:
                any_succeeded = True
            continue

        try:
            if channel == "whatsapp":
                success = send_whatsapp(lead.client_telephone, message)
            else:
                success = send_sms(lead.client_telephone, message)
        except Exception:
            logger.exception(
                "Échec notification client %s canal=%s lead=%s",
                notification_type,
                channel,
                lead.id,
            )
            success = False
            error_message = "Exception pendant l'envoi du canal " + channel
        else:
            error_message = (
                None if success else "Échec d'envoi sur le canal " + channel
            )

        try:
            _finish_notification(notification_id, success, error_message)
        except Exception:
            db.session.rollback()
            logger.exception(
                "Impossible d'enregistrer l'état notification client id=%s",
                notification_id,
            )
            continue
        any_succeeded = any_succeeded or success
    return any_succeeded


def generate_notification_content(notification_type, artisan, lead):
    """Génère le titre et le message pour une notification."""
    # RGPD : les coordonnées du client ne sont jamais transmises dans une
    # notification à un artisan sans autorisation de transmission.
    contact_autorise = bool(
        lead is not None and getattr(lead, "consentement_coordonnees", False)
    )
    client_nom = lead.client_nom if contact_autorise else "un client"
    if notification_type == 'new_lead':
        titre = "🔔 Nouveau lead disponible"
        message = f"Nouveau lead à {lead.client_ville} pour {lead.type_travaux}. Urgence: {lead.urgence}. {FRONTEND_URL}/dashboard.html"
    elif notification_type == 'direct_request':
        titre = "🎯 Nouvelle demande directe"
        message = f"Vous avez reçu une demande directe de {client_nom} à {lead.client_ville} pour {lead.type_travaux}. {FRONTEND_URL}/dashboard.html"
    elif notification_type == 'lead_purchased':
        titre = "✅ Lead acheté"
        if contact_autorise:
            message = f"Lead acheté ! Client: {lead.client_nom}, Tél: {lead.client_telephone}, Ville: {lead.client_ville}, Travaux: {lead.type_travaux}"
        else:
            message = (
                "Lead acheté ! Coordonnées client non transmissibles "
                f"(autorisation absente). Ville: {lead.client_ville}, Travaux: {lead.type_travaux}"
            )
    elif notification_type == 'status_change':
        titre = "📊 Statut du lead mis à jour"
        message = f"Le statut du lead pour {client_nom} ({lead.type_travaux}) a été mis à jour."
    elif notification_type == 'relance_artisan':
        titre = "📧 Relance"
        message = f"Pensez à relancer votre client {client_nom} pour le devis."
    elif notification_type == 'relance_client':
        titre = "📧 Relance devis"
        message = f"Bonjour, concernant le devis de {artisan.nom_entreprise or artisan.nom} pour vos travaux ({lead.type_travaux}), avez-vous des questions ?"
    elif notification_type == 'avis_request':
        titre = "⭐ Demande d'avis"
        message = f"Pensez à demander un avis à {client_nom} après le chantier."
    else:
        titre = "BâtiSwift Notification"
        message = "Vous avez une nouvelle notification de BâtiSwift."
    
    return titre, message


def notify_artisans(lead):
    """Notifie les artisans concernés par un nouveau lead.
    
    Pour une demande directe : seul l'artisan ciblé (direct_artisan_id) est notifié.
    Pour une demande générale : tous les artisans éligibles (zone géographique) sont notifiés.
    
    Respecte les préférences de notification et évite les doublons.
    """
    if not lead:
        return
    
    artisans = Artisan.query.filter_by(role="artisan", confirmed=True).all()
    
    for artisan in artisans:
        if not can_notify_artisan(artisan, lead):
            continue
        
        # Déterminer le type de notification
        notification_type = 'direct_request' if lead.demande_type == "directe" else 'new_lead'
        
        # Générer le message
        titre, message = generate_notification_content(notification_type, artisan, lead)
        
        # Envoyer la notification
        send_notification_to_artisan(
            artisan,
            notification_type,
            lead,
            titre=titre,
            message=message,
            event_id=f"{notification_type}:lead:{lead.id}",
        )

# ============================================================
# ROUTES — SANTÉ
# ============================================================
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "BâtiSwift API", "version": "2.3.0"})


@app.route("/api/ready", methods=["GET"])
def readiness():
    if not _db_init_done:
        return jsonify({"status": "not_ready", "database": "initializing"}), 503
    try:
        with db.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Readiness check failed: %s", exc)
        return jsonify({"status": "not_ready", "database": "unavailable"}), 503
    return jsonify({"status": "ready", "database": "ok"}), 200

# ============================================================
# AUTHENTIFICATION
# ============================================================
@app.route("/api/artisan/register", methods=["POST"])
@limiter.limit("5 per hour", key_func=_account_rate_limit_key)
def artisan_register():
    data = request.get_json(silent=True) or {}
    required = ["nom", "email", "password", "telephone", "ville", "role"]

    for field in required:
        if not str(data.get(field, "")).strip():
            return jsonify({"error": f"Le champ « {field} » est obligatoire."}), 400

    role = str(data["role"]).strip().lower()
    if role not in ("artisan", "client"):
        return jsonify({"error": 'Le rôle doit être "artisan" ou "client".'}), 400

    if role == "artisan":
        current_artisans = Artisan.query.filter_by(role="artisan").count()
        if current_artisans >= ARTISAN_LIMIT:
            logger.warning(
                "Inscription artisan refusée : limite atteinte (%s/%s)",
                current_artisans,
                ARTISAN_LIMIT,
            )
            return jsonify({
                "error": (
                    "Capacité maximale d'artisans atteinte. "
                    "Contactez le support à contact@batiswift.com."
                )
            }), 503

    email = str(data["email"]).strip().lower()
    if Artisan.query.filter_by(email=email).first():
        return jsonify({"error": "Un compte existe déjà avec cet e-mail. Connectez-vous."}), 409

    password = data["password"]
    if not is_valid_password(password):
        return jsonify({"error": "Le mot de passe doit contenir entre 12 et 256 caractères."}), 400

    country = str(data.get("country", "")).strip()
    registration_type = str(data.get("registration_type", "")).strip()
    registration_number = str(data.get("registration_number", "")).strip()

    workspace_only = (
        bool(data.get("workspace_only"))
        or str(data.get("account_mode", "")).strip().lower() == "personal"
    )
    if role == "artisan" and not IS_TEST_MODE and not workspace_only:
        if not country:
            return jsonify({"error": "Le pays est obligatoire pour un artisan."}), 400
        if not registration_type:
            return jsonify({"error": "Le type d'immatriculation est obligatoire pour un artisan."}), 400
        if not registration_number:
            return jsonify({"error": "Le numéro d'immatriculation est obligatoire pour un artisan."}), 400

    try:
        rayon = int(data.get("rayon", 30)) if role == "artisan" else None
    except (TypeError, ValueError):
        return jsonify({"error": "Le rayon doit être un nombre entier."}), 400
    rayon = max(1, min(rayon, 500)) if rayon is not None else None

    artisan = Artisan(
        nom=str(data["nom"]).strip(),
        email=email,
        telephone=str(data["telephone"]).strip(),
        ville=str(data["ville"]).strip(),
        rayon=rayon,
        specialite=str(data.get("specialite", "")).strip() if role == "artisan" else "",
        role=role,
        country=country or None,
        registration_type=registration_type or None,
        registration_number=registration_number or None,
        confirmed=False,
        confirmation_token=generate_confirmation_token(),
    )
    artisan.set_password(password)

    lat, lon = geocode_ville(artisan.ville)
    artisan.latitude = lat
    artisan.longitude = lon

    try:
        db.session.add(artisan)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur création compte: %s", exc)
        return jsonify({"error": "Impossible de créer le compte."}), 500

    send_confirmation_email(artisan)
    token = create_token(artisan.id)

    return jsonify({
        "success": True,
        "message": f"Bienvenue, {artisan.nom} ! Un email de confirmation vous a été envoyé.",
        "token": token,
        "artisan": artisan.to_dict(private=True),
    }), 201


@app.route("/api/confirm/<token>", methods=["GET"])
def confirm_account(token):
    artisan = Artisan.query.filter_by(confirmation_token=token).first()

    if not artisan:
        return """
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>Lien invalide</title>
            <style>
                body {
                    font-family: Arial, sans-serif;
                    background: #F5F0EB;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    min-height: 100vh;
                    margin: 0;
                    padding: 20px;
                }

                .box {
                    max-width: 480px;
                    background: #fff;
                    border-radius: 22px;
                    padding: 48px 36px;
                    text-align: center;
                    box-shadow: 0 8px 32px rgba(43,43,43,.1);
                }

                h1 {
                    color: #2B2B2B;
                }

                p {
                    color: #8B8B8B;
                    line-height: 1.6;
                }
            </style>
        </head>

        <body>
            <div class="box">
                <h1>❌ Lien invalide</h1>
                <p>
                    Ce lien de confirmation est invalide ou a déjà été utilisé.
                </p>
            </div>
        </body>
        </html>
        """, 404

    if artisan.confirmed:
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta http-equiv="refresh" content="3;url={FRONTEND_URL}/connexion.html">
            <title>Compte déjà confirmé</title>
        </head>

        <body style="
            font-family:Arial,sans-serif;
            background:#F5F0EB;
            display:flex;
            align-items:center;
            justify-content:center;
            min-height:100vh;
            margin:0;
            padding:20px;
        ">
            <div style="
                max-width:480px;
                background:#fff;
                border-radius:22px;
                padding:48px 36px;
                text-align:center;
                box-shadow:0 8px 32px rgba(43,43,43,.1);
            ">
                <h1 style="color:#2B2B2B;">✅ Compte déjà confirmé</h1>

                <p style="color:#8B8B8B;line-height:1.6;">
                    Votre adresse email est déjà vérifiée.
                    <br>
                    Redirection vers la connexion…
                </p>
            </div>
        </body>
        </html>
        """

    artisan.confirmed = True
    artisan.confirmation_token = None

    try:
        db.session.commit()

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur confirmation compte artisan %s: %s",
            artisan.id,
            exc,
        )

        return jsonify({
            "error": "Impossible de confirmer le compte."
        }), 500

    try:
        send_welcome_email(artisan)
    except Exception as exc:
        logger.exception(
            "Erreur email de bienvenue artisan %s: %s",
            artisan.id,
            exc,
        )

    if getattr(artisan, "notif_sms", True):
        try:
            send_sms(
                artisan.telephone,
                f"🎉 Bienvenue {artisan.nom} sur BâtiSwift ! "
                f"Votre compte est activé. "
                f"{FRONTEND_URL}/dashboard.html"
            )
        except Exception as exc:
            logger.exception(
                "Erreur SMS de bienvenue artisan %s: %s",
                artisan.id,
                exc,
            )

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <meta http-equiv="refresh" content="3;url={FRONTEND_URL}/dashboard.html">
        <title>Confirmation réussie</title>

        <style>
            body {{
                font-family: Arial, sans-serif;
                background: #F5F0EB;
                display: flex;
                align-items: center;
                justify-content: center;
                min-height: 100vh;
                margin: 0;
                padding: 20px;
            }}

            .box {{
                max-width: 480px;
                background: #fff;
                border-radius: 22px;
                padding: 48px 36px;
                text-align: center;
                box-shadow: 0 8px 32px rgba(43,43,43,.1);
            }}

            h1 {{
                color: #2B2B2B;
            }}

            p {{
                color: #8B8B8B;
                line-height: 1.6;
            }}
        </style>
    </head>

    <body>
        <div class="box">
            <h1>✅ Compte confirmé !</h1>

            <p>
                Votre adresse email a bien été vérifiée.
                <br>
                Redirection vers votre tableau de bord…
            </p>
        </div>
    </body>
    </html>
    """


@app.route("/api/resend-confirmation", methods=["POST"])
def resend_confirmation():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    if not email:
        return jsonify({"error": "Email requis."}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan:
        return jsonify({"success": True, "message": "Si ce compte existe et n'est pas confirmé, un lien a été envoyé."})

    if artisan.confirmed:
        return jsonify({"message": "Ce compte est déjà confirmé. Connectez-vous."}), 200

    artisan.confirmation_token = generate_confirmation_token()
    db.session.commit()
    send_confirmation_email(artisan)
    return jsonify({"success": True, "message": "Un nouveau lien de confirmation vous a été envoyé."})


@app.route("/api/resend-welcome", methods=["POST"])
@require_auth
def resend_welcome():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    if not artisan.confirmed:
        return jsonify({"error": "Veuillez d'abord confirmer votre compte."}), 403
    send_welcome_email(artisan)
    return jsonify({"success": True, "message": "Email de bienvenue renvoyé."})


@app.route("/api/artisan/login", methods=["POST"])
@limiter.limit("10 per 15 minutes", key_func=_account_rate_limit_key)
def artisan_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    if not email or not password:
        return jsonify({"error": "E-mail et mot de passe requis."}), 400

    artisan = Artisan.query.filter_by(email=email).first()
    if not artisan or not artisan.check_password(password):
        return jsonify({"error": "E-mail ou mot de passe incorrect."}), 401

    if not artisan.confirmed:
        return jsonify({
            "error": "Veuillez confirmer votre email avant de vous connecter.",
            "need_confirmation": True,
            "email": artisan.email,
        }), 403

    token = create_token(artisan.id)
    return jsonify({
        "success": True,
        "message": f"Bienvenue, {artisan.nom} !",
        "token": token,
        "artisan": artisan.to_dict(private=True),
    })


@app.route("/api/artisan/logout", methods=["POST"])
def artisan_logout():
    return jsonify({"success": True, "message": "Déconnexion réussie."})


@app.route("/api/me", methods=["GET"])
@require_auth
def get_me():
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable.", "authenticated": False}), 404
    return jsonify({"authenticated": True, "artisan": artisan.to_dict(private=True)})

# ============================================================
# AUTH0 — ÉCHANGE D'ACCESS TOKEN ET ASSOCIATION DE COMPTE
# ============================================================
# Principes de sécurité :
# - Seuls les Access Tokens Auth0 sont validés (RS256/JWKS, iss, aud, exp) ;
#   les ID Tokens ne sont jamais utilisés comme Access Tokens.
# - /api/auth/exchange ne CRÉE et ne LIE jamais de compte : il résout
#   uniquement un couple (iss, sub) déjà associé.
# - /api/auth/link exige le JWT interne (session mot de passe active) ET
#   la preuve de propriété : email Auth0 vérifié identical à l'email du
#   compte BâtiSwift. Aucune association sur la seule égalité des emails.
# - Artisan.id reste l'identifiant métier ; le JWT interne HS256 et
#   create_token() sont inchangés.


def _auth0_access_token_from_body():
    data = request.get_json(silent=True) or {}
    token = str(data.get("access_token", "") or "").strip()
    if not token:
        return None, (jsonify({"error": "access_token requis."}), 400)
    return token, None


def _decode_auth0_or_error(access_token):
    """Retourne ``(claims, error_response)`` pour un Access Token Auth0."""
    try:
        return get_auth0_validator().decode_access_token(access_token), None
    except Auth0NotConfiguredError:
        return None, (
            jsonify({"error": "Authentification Auth0 non configurée sur cette instance."}),
            503,
        )
    except Auth0TokenError:
        # Ne jurnalise jamais le jeton.
        return None, (
            jsonify({"error": "Access Token Auth0 invalide ou expiré.", "code": "AUTH0_TOKEN_INVALID"}),
            401,
        )


@app.route("/api/auth/exchange", methods=["POST"])
@limiter.limit("10 per 15 minutes")
def auth0_exchange():
    """Échange un Access Token Auth0 contre le JWT interne Agent BTP.

    Ne crée aucun compte et n'en associe aucun : si le couple (iss, sub)
    n'est pas déjà lié à un Artisan, la réponse invite à l'association
    explicite via /api/auth/link.
    """
    access_token, error = _auth0_access_token_from_body()
    if error:
        return error
    claims, error = _decode_auth0_or_error(access_token)
    if error:
        return error

    artisan = Artisan.query.filter_by(
        auth0_issuer=claims["iss"], auth0_sub=claims["sub"]
    ).first()
    if artisan is None:
        return jsonify({
            "error": (
                "Aucun compte BâtiSwift n'est associé à cette identité Auth0. "
                "Connectez-vous avec votre compte existant, puis liez votre "
                "compte Auth0."
            ),
            "code": "AUTH0_ASSOCIATION_REQUIRED",
        }), 409
    if not artisan.confirmed:
        return jsonify({
            "error": "Veuillez confirmer votre email avant de vous connecter.",
            "need_confirmation": True,
            "email": artisan.email,
        }), 403

    token = create_token(artisan.id)
    return jsonify({
        "success": True,
        "token": token,
        "artisan": artisan.to_dict(private=True),
    })


@app.route("/api/auth/link", methods=["POST"])
@limiter.limit("10 per 15 minutes")
@require_auth
def auth0_link():
    """Associe l'identité Auth0 au compte Artisan de la session interne.

    Preuve de propriété exigée :
    1. la session est authentifiée par le JWT interne (connexion email +
       mot de passe existante) — jamais par un Access Token Auth0 ;
    2. l'email retourné par Auth0 /userinfo est ``email_verified`` et
       identique (normalisé) à l'email du compte BâtiSwift.
    """
    if getattr(request, "auth_method", "internal") != "internal":
        return jsonify({
            "error": "La liaison exige une session par mot de passe (JWT interne)."
        }), 403

    access_token, error = _auth0_access_token_from_body()
    if error:
        return error
    claims, error = _decode_auth0_or_error(access_token)
    if error:
        return error

    try:
        userinfo = get_auth0_validator().fetch_userinfo(
            access_token, expected_sub=claims["sub"]
        )
    except Auth0UserinfoError:
        return jsonify({"error": "Vérification du compte Auth0 impossible."}), 502

    email = str(userinfo.get("email") or "").strip().lower()
    if userinfo.get("email_verified") is not True or not email:
        return jsonify({
            "error": "L'adresse email du compte Auth0 n'est pas vérifiée."
        }), 403

    artisan = db.session.get(Artisan, request.artisan_id)
    if artisan is None:
        return jsonify({"error": "Compte introuvable."}), 404
    if str(artisan.email or "").strip().lower() != email:
        return jsonify({
            "error": (
                "L'email du compte Auth0 ne correspond pas à celui de votre "
                "compte BâtiSwift. Aucune association n'a été effectuée."
            ),
            "code": "AUTH0_EMAIL_MISMATCH",
        }), 403

    existing = Artisan.query.filter_by(
        auth0_issuer=claims["iss"], auth0_sub=claims["sub"]
    ).first()
    if existing is not None and existing.id != artisan.id:
        return jsonify({
            "error": "Cette identité Auth0 est déjà associée à un autre compte.",
            "code": "AUTH0_IDENTITY_ALREADY_LINKED",
        }), 409
    if artisan.auth0_sub and (
        artisan.auth0_issuer != claims["iss"] or artisan.auth0_sub != claims["sub"]
    ):
        return jsonify({
            "error": "Ce compte est déjà associé à une autre identité Auth0.",
            "code": "AUTH0_ACCOUNT_ALREADY_LINKED",
        }), 409

    artisan.auth0_issuer = claims["iss"]
    artisan.auth0_sub = claims["sub"]
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Cette identité Auth0 est déjà associée à un autre compte.",
            "code": "AUTH0_IDENTITY_ALREADY_LINKED",
        }), 409

    return jsonify({"success": True, "artisan": artisan.to_dict(private=True)})

# ============================================================
# PROFIL & NOTIFICATIONS
# ============================================================

@app.route("/api/artisan/settings", methods=["PUT"])
@require_artisan
def update_settings():
    """Enregistre TOUS les paramètres de l'artisan en une seule opération."""

    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    data = request.get_json(silent=True) or {}

    try:
        for field in (
            "nom",
            "telephone",
            "specialite",
            "nom_entreprise",
            "adresse",
            "siret",
            "tva_number",
        ):
            if field in data and data[field] is not None:
                setattr(artisan, field, str(data[field]).strip())

        if "profil_public" in data:
            if not isinstance(data["profil_public"], bool):
                return jsonify({"error": "profil_public doit être un booléen."}), 400
            artisan.profil_public = data["profil_public"]

        if "ville" in data and data["ville"] is not None:
            artisan.ville = str(data["ville"]).strip()
            artisan.latitude, artisan.longitude = geocode_ville(artisan.ville)

        if "rayon" in data and data["rayon"] is not None:
            try:
                artisan.rayon = max(1, min(int(data["rayon"]), 500))
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le rayon doit être un nombre entier."
                }), 400

        if "budget_minimum" in data and data["budget_minimum"] is not None:
            try:
                artisan.budget_minimum = int(data["budget_minimum"])
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le budget minimum doit être un nombre entier."
                }), 400

        if "departements" in data:
            artisan.departements = json.dumps(
                data["departements"] or [],
                ensure_ascii=False
            )

        if "agent_tone" in data and data["agent_tone"] is not None:
            artisan.agent_tone = str(data["agent_tone"]).strip()

        if "deepl_enabled" in data:
            artisan.deepl_enabled = bool(data["deepl_enabled"])

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        for field in (
            "notif_sms",
            "notif_whatsapp",
            "notif_email",
        ):
            if field in data:
                setattr(artisan, field, bool(data[field]))

        for field in (
            "horaires_debut",
            "horaires_fin",
        ):
            if field in data and data[field] is not None:
                setattr(artisan, field, str(data[field]).strip())

        if data.get("password"):
            password = data["password"]

            if not is_valid_password(password):
                return jsonify({
                    "error": "Le mot de passe doit contenir entre 12 et 256 caractères."
                }), 400

            artisan.set_password(password)

        for field in (
            "country",
            "registration_type",
            "registration_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Tous les paramètres ont été enregistrés.",
            "artisan": artisan.to_dict(private=True),
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur sauvegarde paramètres artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible d'enregistrer les paramètres."
        }), 500


@app.route("/api/artisan/profile", methods=["PUT"])
@require_auth
def update_profile():
    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Non authentifié."}), 401

    data = request.get_json(silent=True) or {}

    try:
        for field in (
            "nom",
            "telephone",
            "specialite",
            "nom_entreprise",
            "adresse",
            "siret",
            "tva_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        if "ville" in data and data["ville"] is not None:
            artisan.ville = str(data["ville"]).strip()
            artisan.latitude, artisan.longitude = geocode_ville(
                artisan.ville
            )

        if "rayon" in data and data["rayon"] is not None:
            try:
                artisan.rayon = max(
                    1,
                    min(int(data["rayon"]), 500)
                )
            except (TypeError, ValueError):
                return jsonify({
                    "error": "Le rayon doit être un nombre entier."
                }), 400

        if "budget_minimum" in data and data["budget_minimum"] is not None:
            try:
                artisan.budget_minimum = int(
                    data["budget_minimum"]
                )
            except (TypeError, ValueError):
                return jsonify({
                    "error": "budget_minimum doit être un entier."
                }), 400

        if "departements" in data:
            artisan.departements = json.dumps(
                data["departements"] or [],
                ensure_ascii=False
            )

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        if "agent_tone" in data and data["agent_tone"] is not None:
            artisan.agent_tone = str(
                data["agent_tone"]
            ).strip()

        if "deepl_enabled" in data:
            artisan.deepl_enabled = bool(
                data["deepl_enabled"]
            )

        if data.get("password"):
            password = data["password"]

            if not is_valid_password(password):
                return jsonify({
                    "error": "Le mot de passe doit contenir entre 12 et 256 caractères."
                }), 400

            artisan.set_password(password)

        for field in (
            "country",
            "registration_type",
            "registration_number",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        db.session.commit()

        return jsonify({
            "success": True,
            "artisan": artisan.to_dict(private=True)
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur mise à jour profil artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible de mettre à jour le profil."
        }), 500


@app.route("/api/artisan/notifications", methods=["PUT"])
@require_artisan
def update_notifications():
    artisan = db.session.get(Artisan, request.artisan_id)

    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    data = request.get_json(silent=True) or {}
    boolean_fields = (
        "notif_sms",
        "notif_whatsapp",
        "notif_email",
        "deepl_enabled",
    )
    if any(
        field in data and not isinstance(data[field], bool)
        for field in boolean_fields
    ):
        return jsonify({"error": "Les préférences doivent être booléennes."}), 400

    try:
        for field in boolean_fields:
            if field in data:
                setattr(artisan, field, data[field])

        for field in (
            "horaires_debut",
            "horaires_fin",
        ):
            if field in data and data[field] is not None:
                setattr(
                    artisan,
                    field,
                    str(data[field]).strip()
                )

        if "langues" in data:
            artisan.langues = json.dumps(
                data["langues"] or [],
                ensure_ascii=False
            )

        db.session.commit()

        return jsonify({
            "success": True,
            "artisan": artisan.to_dict(private=True)
        })

    except Exception as exc:
        db.session.rollback()

        logger.exception(
            "Erreur mise à jour notifications artisan %s: %s",
            request.artisan_id,
            exc
        )

        return jsonify({
            "error": "Impossible de mettre à jour les notifications."
        }), 500

# ============================================================
# CLIENT — QUALIFICATION IA
# ============================================================
def _process_client_request(data):
    """Logique métier du traitement d'une demande client."""
    description = str(data.get("description", "")).strip()
    if not description:
        return jsonify({"error": "Veuillez décrire votre problème."}), 400

    historique = list(data.get("historique") or [])
    historique.append({"role": "user", "content": description})

    if not selected_provider_names():
        return jsonify({
            "response": "Bonjour ! Décrivez-moi votre problème et indiquez votre ville afin que je puisse organiser la mise en relation avec un artisan.",
            "qualification": {},
            "historique": historique,
            "lead_created": False,
        }), 503

    try:
        conversation = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}"
            for m in historique[-10:]
            if isinstance(m, dict)
        )
        full_prompt = f"{QUALIFICATION_PROMPT}\n\nConversation récente :\n{conversation}"
        full_text = run_text(full_prompt)
    except Exception as exc:
        logger.exception("Gemini erreur: %s", exc)
        return jsonify({
            "response": "Je rencontre momentanément un problème avec l'assistant. Réessayez dans quelques instants.",
            "qualification": {},
            "historique": historique,
            "lead_created": False,
        }), 503

    response_text, qualification = parse_ai_response(full_text)
    historique.append({"role": "assistant", "content": response_text})

    lead_id = None
    complete = qualification.get("qualification_complete") is True
    ville = str(qualification.get("localisation") or "").strip()
    contact_fourni = False
    consent_donne = False

    # Tarification déterministe côté serveur ; l'IA ne décide jamais du prix.
    pricing_result = classify_and_price_lead(data, qualification)
    quality_result = evaluate_lead_quality(data, qualification, pricing_result)

    if complete and ville:
        lat, lon = geocode_ville(ville)
        # ─── RGPD : consentement à la TRANSMISSION des coordonnées ───
        # La demande elle-même (description + ville) est le service rendu au
        # client (mesures précontractuelles). En revanche, transmettre son
        # nom/téléphone à des artisans tiers payants est un traitement
        # DISTINCT qui requiert une autorisation explicite.
        # Sans cette autorisation : la demande est enregistrée mais les
        # coordonnées ne sont PAS stockées (lead anonymisé) et le lead
        # n'est pas commercialisable (voir create_payment_intent).
        raw_nom = str(data.get("nom", "")).strip()
        raw_telephone = str(
            data.get("telephone", qualification.get("contact", ""))
        ).strip()
        contact_fourni = bool(raw_nom or raw_telephone)
        consent_flag = data.get("consentement_coordonnees")
        consent_donne = consent_flag is True
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

        if contact_fourni and not consent_donne:
            logger.info(
                "Demande générale sans autorisation de transmission : "
                "coordonnées non stockées (lead anonymisé)."
            )
            client_nom_value = "Anonyme"
            client_telephone_value = ""
        else:
            client_nom_value = raw_nom or "Anonyme"
            client_telephone_value = raw_telephone

        # Preuves du choix : date + version du texte présenté + finalité +
        # destinataires, tracés dans l'historique du lead.
        consent_traces = []
        if contact_fourni and consent_flag is not None:
            consent_traces.append({
                "type": (
                    "consentement_transmission_accorde"
                    if consent_donne
                    else "consentement_transmission_refuse"
                ),
                "date": now_naive.replace(tzinfo=timezone.utc).isoformat(),
                "version": GENERAL_REQUEST_CONSENT_VERSION,
                "finalite": "transmission_coordonnees_artisans",
                "destinataires": "artisans_payants_marketplace",
            })
        elif contact_fourni:
            consent_traces.append({
                "type": "coordonnees_non_stockees_consentement_absent",
                "date": now_naive.replace(tzinfo=timezone.utc).isoformat(),
                "finalite": "transmission_coordonnees_artisans",
            })

        lead = Lead(
            client_id=data.get("_client_id"),
            client_nom=client_nom_value,
            client_telephone=client_telephone_value,
            client_ville=ville,
            description=str(qualification.get("description_qualifiee") or description).strip(),
            type_travaux=qualification.get("type_travaux", "autre"),
            urgence=qualification.get("urgence", "normale"),
            statut="disponible",
            latitude=lat,
            longitude=lon,
            surface_estimee=data.get("surface_estimee"),
            materiau_checklist=json.dumps(data.get("materiaux", []), ensure_ascii=False) if data.get("materiaux") else None,
            budget_estime=data.get("budget_estime"),
            sector=pricing_result.get("sector", "btp"),
            project_category=pricing_result.get("project_category", "intermediaire"),
            price_cents=pricing_result.get("price_cents", 1000),
            quality_score=quality_result.get("quality_score", 50),
            quality_level=quality_result.get("quality_level", "moyenne"),
            needs_human_review=pricing_result.get("needs_human_review", False),
            consentement_coordonnees=bool(contact_fourni and consent_donne),
            consentement_at=(
                now_naive if (contact_fourni and consent_flag is not None) else None
            ),
            consentement_version=(
                GENERAL_REQUEST_CONSENT_VERSION
                if (contact_fourni and consent_flag is not None)
                else None
            ),
        )
        lead.set_project_details(pricing_result.get("project_details", {}))
        lead.set_historique(historique + consent_traces)
        try:
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id
        except Exception as exc:
            db.session.rollback()
            logger.exception("Erreur création lead: %s", exc)
            return jsonify({
                "response": response_text,
                "qualification": qualification,
                "historique": historique,
                "lead_created": False,
                "error": "La demande a été qualifiée mais le lead n'a pas pu être enregistré.",
            }), 500

        try:
            notify_artisans(lead)
        except Exception as exc:
            logger.exception("Erreur notifications lead %s: %s", lead.id, exc)

    return jsonify({
        "response": response_text,
        "qualification": qualification,
        "historique": historique,
        "lead_created": lead_id is not None,
        "lead_id": lead_id,
        # Information RGPD : les coordonnées ne sont transmises aux
        # artisans que si l'utilisateur a explicitement autorisé cette
        # transmission (sinon le lead est enregistré anonymisé).
        "contact_transmission_authorized": bool(contact_fourni and consent_donne),
        "consentement_version": (
            GENERAL_REQUEST_CONSENT_VERSION if contact_fourni else None
        ),
        "project_category": pricing_result.get("project_category"),
        "project_category_label": pricing_result.get("project_category_label"),
        "price_eur": pricing_result.get("price_eur"),
        "quality_level": quality_result.get("quality_level"),
        "quality_score": quality_result.get("quality_score"),
    })


@app.route("/api/client/request", methods=["POST"])
@limiter.limit("10 per hour")
@limiter.limit("10 per hour", key_func=_user_rate_limit_key)
def client_request():
    data = request.get_json(silent=True) or {}
    # Associe la demande au compte connecté si un JWT valide est fourni.
    # La valeur provient du JWT signé, jamais d'un client_id envoyé dans le JSON.
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            payload = decode_agent_token(auth[7:].strip())
            account_id = payload.get("sub")
            if account_id is not None:
                data["_client_id"] = int(account_id)
        except (jwt.InvalidTokenError, TypeError, ValueError):
            pass  # les demandes publiques restent possibles sans compte valide
    return _process_client_request(data)


def _matches_direct_request(lead, artisan_id, client_id, fields):
    return (
        lead.demande_type == "directe"
        and lead.direct_artisan_id == artisan_id
        and lead.client_id == client_id
        and lead.client_nom == fields["client_nom"]
        and lead.client_telephone == fields["client_telephone"]
        and lead.client_ville == fields["client_ville"]
        and lead.description == fields["description"]
        and lead.type_travaux == fields["type_travaux"]
        and lead.urgence == fields["urgence"]
    )


@app.route(
    "/api/artisans/public/<int:artisan_id>/requests",
    methods=["POST"],
)
@limiter.limit("5 per hour")
@limiter.limit("5 per hour", key_func=_user_rate_limit_key)
def create_direct_artisan_request(artisan_id):
    if not app.config.get("DIRECT_REQUESTS_ENABLED", False):
        return jsonify({
            "error": "Les demandes directes ne sont pas encore activées."
        }), 503

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Le formulaire est invalide."}), 400

    client_id = None
    authorization = request.headers.get("Authorization", "").strip()
    if authorization:
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not token.strip():
            return jsonify({"error": "Token invalide."}), 401
        try:
            payload = decode_agent_token(
                token.strip(),
            )
            client_id = int(payload.get("sub"))
        except (jwt.InvalidTokenError, TypeError, ValueError):
            return jsonify({"error": "Token invalide."}), 401
        if not db.session.get(Artisan, client_id):
            return jsonify({"error": "Compte introuvable."}), 401

    client_nom = data.get("client_nom")
    client_telephone = data.get("client_telephone")
    client_ville = data.get("client_ville")
    description = data.get("description")
    type_travaux = data.get("type_travaux")
    urgence = data.get("urgence")
    submission_key = data.get("submission_key")

    fields = {
        "client_nom": client_nom,
        "client_telephone": client_telephone,
        "client_ville": client_ville,
        "description": description,
        "type_travaux": type_travaux,
        "urgence": urgence,
    }
    if not all(isinstance(value, str) for value in fields.values()):
        return jsonify({"error": "Tous les champs du formulaire sont requis."}), 400
    fields = {key: value.strip() for key, value in fields.items()}
    client_nom = fields["client_nom"]
    client_telephone = fields["client_telephone"]
    client_ville = fields["client_ville"]
    description = fields["description"]
    type_travaux = fields["type_travaux"]
    urgence = fields["urgence"]

    if not 2 <= len(client_nom) <= 100:
        return jsonify({"error": "Le nom doit contenir entre 2 et 100 caractères."}), 400
    phone_digits = re.sub(r"\D", "", client_telephone)
    if (
        len(client_telephone) > 24
        or not re.fullmatch(r"\+?[0-9().\s-]{7,23}", client_telephone)
        or not 8 <= len(phone_digits) <= 15
    ):
        return jsonify({"error": "Le numéro de téléphone est invalide."}), 400
    if not 2 <= len(client_ville) <= 100:
        return jsonify({"error": "La ville doit contenir entre 2 et 100 caractères."}), 400
    if not 10 <= len(description) <= 5000:
        return jsonify({"error": "La description doit contenir entre 10 et 5 000 caractères."}), 400

    allowed_work_types = {
        "plomberie",
        "electricite",
        "peinture",
        "maconnerie",
        "chauffage",
        "menuiserie",
        "toiture",
        "serrurerie",
        "autre",
    }
    if type_travaux not in allowed_work_types:
        return jsonify({"error": "Le type de travaux est invalide."}), 400
    if urgence not in {"immediate", "normale", "faible"}:
        return jsonify({"error": "Le niveau d'urgence est invalide."}), 400
    if data.get("consentement_coordonnees") is not True:
        return jsonify({
            "error": "Votre consentement au partage des coordonnées est obligatoire."
        }), 400

    try:
        parsed_key = uuid.UUID(str(submission_key))
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "Identifiant de soumission invalide."}), 400
    submission_key = str(parsed_key)

    target = _public_artisan_query().filter_by(id=artisan_id).first()
    if not target:
        return jsonify({"error": "Profil artisan introuvable."}), 404

    existing = Lead.query.filter_by(submission_key=submission_key).first()
    if existing:
        if _matches_direct_request(
            existing,
            target.id,
            client_id,
            fields,
        ):
            return jsonify({
                "success": True,
                "lead_id": existing.id,
                "duplicate": True,
            }), 200
        return jsonify({
            "error": "Cet identifiant de soumission a déjà été utilisé."
        }), 409

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    latitude, longitude = geocode_ville(client_ville)
    # Tarification déterministe côté serveur, sans intervention de l'IA.
    direct_pricing = classify_and_price_lead({
        "description": description,
        "type_travaux": type_travaux,
        "urgence": urgence,
        "nom": client_nom,
        "telephone": client_telephone,
        "ville": client_ville,
    })
    direct_quality = evaluate_lead_quality(
        {"nom": client_nom, "telephone": client_telephone, "ville": client_ville},
        {"localisation": client_ville, "qualification_complete": True},
        direct_pricing,
    )
    direct_pricing_fields = {
        "sector": direct_pricing.get("sector", "btp"),
        "project_category": direct_pricing.get("project_category", "intermediaire"),
        "price_cents": direct_pricing.get("price_cents", 1000),
        "quality_score": direct_quality.get("quality_score", 50),
        "quality_level": direct_quality.get("quality_level", "moyenne"),
        "needs_human_review": direct_pricing.get("needs_human_review", False),
    }
    lead = Lead(
        client_id=client_id,
        client_nom=client_nom,
        client_telephone=client_telephone,
        client_ville=client_ville,
        latitude=latitude,
        longitude=longitude,
        description=description,
        type_travaux=type_travaux,
        urgence=urgence,
        statut="disponible",
        artisan_id=None,
        direct_artisan_id=target.id,
        demande_type="directe",
        consentement_coordonnees=True,
        consentement_at=now,
        consentement_version=DIRECT_REQUEST_CONSENT_VERSION,
        submission_key=submission_key,
        statut_lead="nouveau",
        **direct_pricing_fields,
    )
    lead.set_historique([{
        "type": "demande_directe_creee",
        "date": now.replace(tzinfo=timezone.utc).isoformat(),
        "consentement_version": DIRECT_REQUEST_CONSENT_VERSION,
    }])

    try:
        db.session.add(lead)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = Lead.query.filter_by(submission_key=submission_key).first()
        if existing and _matches_direct_request(
            existing,
            target.id,
            client_id,
            fields,
        ):
            return jsonify({
                "success": True,
                "lead_id": existing.id,
                "duplicate": True,
            }), 200
        if existing:
            return jsonify({
                "error": "Cet identifiant de soumission a déjà été utilisé."
            }), 409
        logger.error("Contrainte de base de données lors d'une demande directe.")
        return jsonify({"error": "La demande n'a pas pu être enregistrée."}), 500
    except SQLAlchemyError as exc:
        db.session.rollback()
        logger.error(
            "Erreur de base de données lors d'une demande directe (%s).",
            type(exc).__name__,
        )
        return jsonify({"error": "La demande n'a pas pu être enregistrée."}), 500

    try:
        send_notification_to_artisan(
            target,
            "direct_request",
            lead,
            event_id=f"direct-request:{lead.id}",
        )
    except Exception:
        db.session.rollback()
        logger.exception(
            "Erreur notification de demande directe lead=%s artisan=%s",
            lead.id,
            target.id,
        )

    return jsonify({
        "success": True,
        "lead_id": lead.id,
        "duplicate": False,
    }), 201


@app.route("/api/client/leads", methods=["GET"])
@require_auth
def client_leads():
    """Retourne uniquement les demandes créées depuis le compte authentifié."""
    account = db.session.get(Artisan, request.artisan_id)
    if not account:
        return jsonify({"error": "Compte introuvable."}), 404
    if account.role != "client":
        return jsonify({"error": "Cette fonctionnalité est réservée aux clients."}), 403
    leads = (Lead.query.filter_by(client_id=account.id)
             .order_by(Lead.date_creation.desc()).all())
    return jsonify({"leads": [lead.to_client_dict() for lead in leads], "total": len(leads)})

# ============================================================
# LEADS
# ============================================================
@app.route("/api/leads/available", methods=["GET"])
def leads_available():
    leads = (
        Lead.query
        .filter_by(statut="disponible", demande_type="generale")
        .order_by(Lead.date_creation.desc())
        .all()
    )
    return jsonify({"leads": [lead.to_dict() for lead in leads], "total": len(leads)})


@app.route("/api/artisan/leads", methods=["GET"])
@require_artisan
def artisan_leads():
    artisan = db.session.get(Artisan, request.artisan_id)

    available_raw = (
        Lead.query
        .filter(
            Lead.statut == "disponible",
            or_(
                Lead.demande_type == "generale",
                and_(
                    Lead.demande_type == "directe",
                    Lead.direct_artisan_id == artisan.id,
                ),
            ),
        )
        .order_by(Lead.date_creation.desc())
        .all()
    )
    available = []
    for lead in available_raw:
        distance = None
        if artisan.latitude is not None and artisan.longitude is not None and lead.latitude is not None and lead.longitude is not None:
            distance = haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude)
            if (
                lead.demande_type == "generale"
                and distance > (artisan.rayon or 30)
            ):
                continue

        lead_dict = lead.to_dict()
        # Lead Lock : la distance est arrondie à 5 km près pour les leads
        # non achetés. Sans cet arrondi, un artisan peut trianguler la
        # position GPS exacte du client en modifiant plusieurs fois sa
        # propre ville (chaque modification redéclenche un géocodage et
        # renvoie une nouvelle distance au 0,1 km près).
        lead_dict["distance_km"] = (
            round(distance / 5) * 5 if distance is not None else None
        )
        available.append(lead_dict)

    purchased_all = (
        Lead.query
        .filter_by(artisan_id=artisan.id)
        .order_by(Lead.date_creation.desc())
        .all()
    )

    # Contrôle d'accès centralisé : ne renvoyer les coordonnées que pour
    # les leads effectivement payés. Un lead attribué sans statut "acheté"
    # est anormal : on le filtre et on le signale dans les logs.
    purchased = []
    refusals_logged = 0
    for lead in purchased_all:
        if artisan_can_access_lead_contact(artisan, lead):
            purchased.append(lead)
            # Traçabilité : on note qu'un artisan a consulté les
            # coordonnées de ce lead.
            log_lead_access(artisan.id, lead.id)
        else:
            # Refus journalisé (RGPD : consentement de transmission
            # absent, lead non acheté, ou lead d'un autre artisan).
            log_lead_access_refusal(
                artisan.id,
                lead.id,
                lead_contact_access_refusal_reason(artisan, lead),
            )
            refusals_logged += 1

    if purchased or refusals_logged:
        try:
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning("Impossible d'enregistrer les logs d'accès : %s", exc)

    return jsonify({
        "success": True,
        "available": available,
        "purchased": [lead.to_dict(include_contact=True) for lead in purchased],
        "total_available": len(available),
        "total_purchased": len(purchased),
        "radius_km": artisan.rayon or 30,
        "price_eur": 10,
    })

# ============================================================
# CARTES
# ============================================================

@app.route("/api/artisan/purchases", methods=["GET"])
@require_artisan
def artisan_purchases():
    """Retourne l'historique d'achats de l'artisan : leads + abonnement Pro."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    purchased_all = (
        Lead.query
        .filter_by(artisan_id=artisan.id, statut="acheté")
        .order_by(Lead.date_creation.desc())
        .all()
    )
    purchased = []
    refusals_logged = 0
    for lead in purchased_all:
        if artisan_can_access_lead_contact(artisan, lead):
            purchased.append(lead)
            # Traçabilité : on note chaque consultation de coordonnées
            # via cette route.
            log_lead_access(artisan.id, lead.id)
        else:
            # Refus journalisé (RGPD : consentement de transmission
            # absent, lead non acheté, ou lead d'un autre artisan).
            log_lead_access_refusal(
                artisan.id,
                lead.id,
                lead_contact_access_refusal_reason(artisan, lead),
            )
            refusals_logged += 1

    if purchased or refusals_logged:
        try:
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning("Impossible d'enregistrer les logs d'accès : %s", exc)

    # Abonnement Pro affiché depuis le registre central (source de verite).
    rights = get_effective_rights(artisan.id)
    plan_code = rights.get("plan")
    plan_definition = catalogue_by_code().get(plan_code) or {}
    plan_price_cents = plan_definition.get("price_cents")
    subscription = {
        "active": rights["pro_active"],
        "plan": plan_code or "standard",
        "subscription_id": getattr(artisan, "stripe_subscription_id", None),
        "customer_id": getattr(artisan, "stripe_customer_id", None),
        "price_eur": (plan_price_cents / 100) if plan_price_cents else None,
        "interval": plan_definition.get("interval"),
        "current_period_end": rights["current_period_end"],
        "cancel_at_period_end": rights["cancel_at_period_end"],
        "status": "active" if rights["pro_active"] else "inactive",
    }

    subscription_id = getattr(artisan, "stripe_subscription_id", None)
    if stripe.api_key and subscription_id:
        try:
            stripe_sub = stripe.Subscription.retrieve(subscription_id)
            period_end = stripe_sub.get("current_period_end")
            subscription.update({
                "active": stripe_sub.get("status") in ("active", "trialing"),
                "status": stripe_sub.get("status", "unknown"),
                "current_period_end": (
                    datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
                    if period_end else None
                ),
                "cancel_at_period_end": bool(stripe_sub.get("cancel_at_period_end", False)),
            })
        except Exception as exc:
            logger.warning("Impossible de récupérer l'abonnement Stripe %s: %s", subscription_id, exc)

    return jsonify({
        "success": True,
        "subscription": subscription,
        "leads": [lead.to_dict(include_contact=True) for lead in purchased],
        "total_leads": len(purchased),
    })

@app.route("/api/leads/map", methods=["GET"])
def leads_map():
    rayon = request.args.get("rayon", type=int)
    lat = request.args.get("lat", type=float)
    lon = request.args.get("lon", type=float)

    leads = Lead.query.filter_by(
        statut="disponible",
        demande_type="generale",
    ).all()
    if rayon is not None and lat is not None and lon is not None:
        leads = [
            lead for lead in leads
            if lead.latitude is not None and lead.longitude is not None
            and haversine(lat, lon, lead.latitude, lead.longitude) <= rayon
        ]

    zones = {}
    for lead in leads:
        ville = lead.client_ville or "Inconnu"
        if ville not in zones:
            lat_ville, lon_ville = lead.latitude, lead.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                "count": 0,
                "lat": lat_ville if lat_ville is not None else 46.6,
                "lon": lon_ville if lon_ville is not None else 2.5,
                "type_travaux": [],
            }
        zones[ville]["count"] += 1
        if lead.type_travaux not in zones[ville]["type_travaux"]:
            zones[ville]["type_travaux"].append(lead.type_travaux)

    return jsonify({"zones": zones, "total": sum(z["count"] for z in zones.values())})


@app.route("/api/artisans/map", methods=["GET"])
def artisans_map():
    artisans = Artisan.query.filter_by(role="artisan", confirmed=True).all()
    zones = {}

    for artisan in artisans:
        ville = artisan.ville or "Inconnu"
        if ville not in zones:
            lat_ville, lon_ville = artisan.latitude, artisan.longitude
            if lat_ville is None or lon_ville is None:
                lat_ville, lon_ville = geocode_ville(ville)
            zones[ville] = {
                "count": 0,
                "lat": lat_ville if lat_ville is not None else 46.6,
                "lon": lon_ville if lon_ville is not None else 2.5,
                "specialites": [],
            }
        zones[ville]["count"] += 1
        if artisan.specialite and artisan.specialite not in zones[ville]["specialites"]:
            zones[ville]["specialites"].append(artisan.specialite)

    return jsonify({"zones": zones, "total": sum(z["count"] for z in zones.values())})


def _public_artisan_query():
    return Artisan.query.filter_by(
        role="artisan",
        confirmed=True,
        profil_public=True,
    )


def _public_artisan_specialties(artisan):
    values = re.split(r"[,;]", artisan.specialite or "")
    return sorted(
        {value.strip() for value in values if value.strip()},
        key=str.casefold,
    )


def _city_level_public_coordinates(artisan):
    if artisan.latitude is None or artisan.longitude is None:
        return None, None
    try:
        city_latitude = float(artisan.latitude)
        city_longitude = float(artisan.longitude)
    except (TypeError, ValueError):
        return None, None

    if not math.isfinite(city_latitude) or not math.isfinite(city_longitude):
        return None, None
    return round(city_latitude, 2), round(city_longitude, 2)


def _public_artisan_profile(artisan):
    return {
        "id": artisan.id,
        "nom_entreprise": (artisan.nom_entreprise or "").strip() or None,
        "specialites": _public_artisan_specialties(artisan),
        "ville": (artisan.ville or "").strip(),
    }


def _normalize_public_filter(value):
    return "".join(
        character
        for character in unicodedata.normalize("NFD", value.casefold())
        if unicodedata.category(character) != "Mn"
    )


@app.route("/api/artisans/public/map", methods=["GET"])
def public_artisans_map():
    try:
        latitude = float(request.args["lat"])
        longitude = float(request.args["lon"])
        radius = int(request.args["rayon"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "lat, lon et rayon sont requis."}), 400

    if (
        not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
        or not 1 <= radius <= 500
    ):
        return jsonify({"error": "Le centre ou le rayon est invalide."}), 400

    requested_specialty = _normalize_public_filter(
        request.args.get("specialite", "").strip()
    )
    if len(requested_specialty) > 100:
        return jsonify({"error": "Le filtre métier est trop long."}), 400

    profiles = []
    artisans = _public_artisan_query().order_by(Artisan.id.asc()).all()
    for artisan in artisans:
        city = (artisan.ville or "").strip()
        city_latitude, city_longitude = _city_level_public_coordinates(artisan)
        if not city or city_latitude is None or city_longitude is None:
            continue
        if not -90 <= city_latitude <= 90 or not -180 <= city_longitude <= 180:
            continue
        if haversine(latitude, longitude, city_latitude, city_longitude) > radius:
            continue

        profile = _public_artisan_profile(artisan)
        if requested_specialty and not any(
            _normalize_public_filter(specialty) == requested_specialty
            for specialty in profile["specialites"]
        ):
            continue

        profile["latitude"] = city_latitude
        profile["longitude"] = city_longitude
        profiles.append(profile)

    return jsonify({"artisans": profiles, "total": len(profiles)})


@app.route("/api/artisans/public/<int:artisan_id>", methods=["GET"])
def public_artisan_detail(artisan_id):
    artisan = _public_artisan_query().filter_by(id=artisan_id).first()
    if not artisan:
        return jsonify({"error": "Profil artisan introuvable."}), 404
    return jsonify({"artisan": _public_artisan_profile(artisan)})


@app.route("/api/map/stats", methods=["GET"])
def map_stats():
    return jsonify({
        "total_artisans": Artisan.query.filter_by(role="artisan", confirmed=True).count(),
        "total_leads": Lead.query.filter_by(
            statut="disponible",
            demande_type="generale",
        ).count(),
    })

# ============================================================
# AVIS
# ============================================================
@app.route("/api/avis", methods=["POST"])
@require_auth
def deposer_avis():
    data = request.get_json(silent=True) or {}
    artisan_id = data.get("artisan_id")
    lead_id = data.get("lead_id")
    commentaire = str(data.get("commentaire", "")).strip()
    client_nom = str(data.get("client_nom", "Anonyme")).strip() or "Anonyme"

    try:
        note = int(data.get("note"))
    except (TypeError, ValueError):
        return jsonify({"error": "La note doit être comprise entre 1 et 5."}), 400

    if not artisan_id:
        return jsonify({"error": "artisan_id est requis."}), 400
    if note < 1 or note > 5:
        return jsonify({"error": "La note doit être comprise entre 1 et 5."}), 400

    artisan = db.session.get(Artisan, artisan_id)
    if not artisan:
        return jsonify({"error": "Artisan introuvable."}), 404

    if lead_id:
        lead = db.session.get(Lead, lead_id)
        if not lead or lead.artisan_id != artisan.id:
            return jsonify({"error": "Lead invalide pour cet artisan."}), 400

    avis = Avis(
        artisan_id=artisan.id,
        lead_id=lead_id,
        client_nom=client_nom,
        note=note,
        commentaire=commentaire,
    )
    db.session.add(avis)
    db.session.commit()
    return jsonify({"success": True, "message": "Avis déposé avec succès.", "avis": avis.to_dict()}), 201


@app.route("/api/artisan/avis", methods=["GET"])
@require_artisan
def get_avis():
    avis_list = Avis.query.filter_by(artisan_id=request.artisan_id).order_by(Avis.date_creation.desc()).all()
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None
    return jsonify({"avis": [a.to_dict() for a in avis_list], "moyenne": moyenne, "total": len(avis_list)})


@app.route("/api/artisan/note/<int:artisan_id>", methods=["GET"])
def get_note_artisan(artisan_id):
    artisan = db.session.get(Artisan, artisan_id)
    if not artisan:
        return jsonify({"error": "Artisan introuvable."}), 404
    avis_list = Avis.query.filter_by(artisan_id=artisan_id).all()
    moyenne = round(sum(a.note for a in avis_list) / len(avis_list), 1) if avis_list else None
    return jsonify({"moyenne": moyenne, "total": len(avis_list)})

# ============================================================
# TAGS / STATUT / NOTES / TEMPS
# ============================================================
@app.route("/api/leads/<int:lead_id>/tag", methods=["POST"])
@require_artisan
def add_tag(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    tag = str(data.get("tag", "")).strip()
    if tag:
        tags = lead.get_tags()
        if tag not in tags:
            tags.append(tag)
            lead.set_tags(tags)
            db.session.commit()
    return jsonify({"success": True, "tags": lead.get_tags()})


@app.route("/api/leads/<int:lead_id>/statut", methods=["PUT"])
@require_artisan
def update_lead_statut(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    new_statut = str(data.get("statut_lead", "")).strip()
    allowed = {"nouveau", "contacté", "devis envoyé", "gagné", "perdu", "terminé"}
    if new_statut and new_statut not in allowed:
        return jsonify({"error": "Statut invalide."}), 400

    old_statut = lead.statut_lead
    if new_statut:
        lead.statut_lead = new_statut
        db.session.commit()
        
        # Envoyer notification de changement de statut
        if new_statut != old_statut:
            artisan = db.session.get(Artisan, request.artisan_id)
            if artisan:
                send_notification_to_artisan(
                    artisan,
                    'status_change',
                    lead,
                    event_id=f"statut_{new_statut}_{lead.id}"
                )
        
        # Notification spécifique pour demander un avis quand le chantier est terminé
        if new_statut == "terminé":
            artisan = db.session.get(Artisan, request.artisan_id)
            if artisan:
                send_notification_to_artisan(
                    artisan,
                    'avis_request',
                    lead,
                    event_id=f"avis_request_{lead.id}"
                )

    return jsonify({"success": True, "statut_lead": lead.statut_lead})


@app.route("/api/leads/<int:lead_id>/note", methods=["POST"])
@require_artisan
def add_lead_note(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    note = str(data.get("note", "")).strip()
    if note:
        historique = lead.get_historique()
        historique.append({"role": "artisan", "content": note, "date": datetime.now(timezone.utc).isoformat()})
        lead.set_historique(historique)
        db.session.commit()
    return jsonify({"success": True})


@app.route("/api/leads/<int:lead_id>/temps", methods=["PUT"])
@require_artisan
def update_lead_temps(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    data = request.get_json(silent=True) or {}
    if data.get("temps_reel") is not None:
        try:
            temps = int(data["temps_reel"])
            if temps < 0:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"error": "temps_reel doit être un entier positif."}), 400
        lead.temps_reel = temps
        db.session.commit()
    return jsonify({"success": True, "temps_reel": lead.temps_reel})


@app.route("/api/leads/<int:lead_id>/avis", methods=["POST"])
@require_artisan
def request_avis(lead_id):
    lead = Lead.query.filter_by(id=lead_id, artisan_id=request.artisan_id).first()
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404

    artisan = db.session.get(Artisan, request.artisan_id)
    if artisan:
        send_notification_to_artisan(
            artisan,
            'avis_request',
            lead,
            event_id=f"manual_avis_{lead.id}_{datetime.now(timezone.utc).isoformat()}"
        )
    return jsonify({"success": True, "message": "Demande d'avis envoyée."})

# ============================================================
# DEVIS PAR IA (GEMINI) — RÉSERVÉ PRO
# ============================================================
QUOTE_PROMPT = """Tu es l'assistant de rédaction de devis de BâtiSwift, pour un artisan du BTP.
À partir des informations qualifiées ci-dessous, rédige une ÉBAUCHE de devis clair et professionnel
en français, à destination du client final. Ne facture jamais un montant précis si le budget n'est
pas connu : indique alors une fourchette réaliste ou "à confirmer sur place".

Structure attendue (texte brut, pas de markdown) :
1. Objet des travaux
2. Description succincte de l'intervention prévue
3. Estimation de durée
4. Estimation budgétaire (fourchette si besoin)
5. Une phrase de politesse invitant le client à valider ou poser des questions

Informations sur la demande :
- Type de travaux : {type_travaux}
- Ville : {ville}
- Urgence : {urgence}
- Description : {description}
- Surface estimée : {surface}
- Budget estimé indiqué par le client : {budget}
- Durée estimée (minutes) : {duree}

Rédige uniquement le texte du devis, sans préambule ni signature d'IA."""


@app.route("/api/leads/<int:lead_id>/generate-quote", methods=["POST"])
@require_pro
def generate_quote(lead_id):
    """Génère une ébauche de devis via Gemini pour un lead déjà acheté par l'artisan Pro connecté."""
    artisan = db.session.get(Artisan, request.artisan_id)
    lead = db.session.get(Lead, lead_id)

    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if lead.artisan_id != artisan.id:
        return jsonify({"error": "Ce lead ne vous appartient pas."}), 403
    if not selected_provider_names():
        return jsonify({"error": "Le générateur de devis IA n'est pas configuré (GEMINI_API_KEY manquante)."}), 503

    prompt = QUOTE_PROMPT.format(
        type_travaux=lead.type_travaux or "non précisé",
        ville=lead.client_ville or "non précisée",
        urgence=lead.urgence or "normale",
        description=lead.description or "aucune description fournie",
        surface=lead.surface_estimee or "non précisée",
        budget=f"{lead.budget_estime} €" if lead.budget_estime else "non précisé",
        duree=lead.temps_estime or "non précisée",
    )

    try:
        quote_draft = run_text(prompt)
    except Exception as exc:
        logger.exception("Erreur génération devis Gemini pour lead %s: %s", lead_id, exc)
        return jsonify({"error": "Impossible de générer le devis pour le moment."}), 502

    return jsonify({"success": True, "lead_id": lead.id, "quote_draft": quote_draft})


@app.route("/api/leads/<int:lead_id>/send-quote", methods=["POST"])
@require_pro
def send_quote(lead_id):
    """Envoie le texte du devis au client par SMS/WhatsApp."""
    artisan = db.session.get(Artisan, request.artisan_id)
    lead = db.session.get(Lead, lead_id)

    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if lead.artisan_id != artisan.id:
        return jsonify({"error": "Ce lead ne vous appartient pas."}), 403

    data = request.get_json(silent=True) or {}
    quote_text = str(data.get("quote_text", "")).strip()
    if not quote_text:
        return jsonify({"error": "Le texte du devis est requis."}), 400
    if not lead.client_telephone:
        return jsonify({"error": "Aucun numéro de téléphone client enregistré pour ce lead."}), 400

    message = f"📄 Devis de {artisan.nom_entreprise or artisan.nom} — BâtiSwift\n\n{quote_text}"
    sent = send_whatsapp(lead.client_telephone, message)
    if not sent:
        sent = send_sms(lead.client_telephone, message)

    if not sent:
        return jsonify({"error": "Envoi du devis impossible (SMS/WhatsApp indisponible)."}), 502

    lead.devis_envoye_at = datetime.now(timezone.utc)
    lead.relance_client_envoyee = False
    historique = lead.get_historique()
    historique.append({
        "role": "system",
        "content": "devis_envoye",
        "date": lead.devis_envoye_at.isoformat(),
    })
    lead.set_historique(historique)

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur enregistrement envoi devis lead %s: %s", lead_id, exc)
        return jsonify({"error": "Le devis a été envoyé mais n'a pas pu être enregistré."}), 500

    return jsonify({"success": True, "message": "Devis envoyé au client.", "devis_envoye_at": lead.devis_envoye_at.isoformat()})

# ============================================================
# RAPPORT ROI MENSUEL — RÉSERVÉ PRO
# ============================================================
def build_roi_report(artisan, period_start, period_end):
    """Calcule les indicateurs ROI d'un artisan Pro sur une période donnée."""
    leads_periode = Lead.query.filter(
        Lead.artisan_id == artisan.id,
        Lead.date_creation >= period_start,
        Lead.date_creation < period_end,
    ).all()

    devis_envoyes = [
        lead for lead in leads_periode
        if lead.devis_envoye_at and period_start <= lead.devis_envoye_at.replace(
            tzinfo=lead.devis_envoye_at.tzinfo or timezone.utc
        ) < period_end
    ]

    ca_estime = sum((lead.budget_estime or 0) for lead in devis_envoyes)

    return {
        "periode_debut": period_start.isoformat(),
        "periode_fin": period_end.isoformat(),
        "appels_recuperes": len(leads_periode),
        "devis_generes": len(devis_envoyes),
        "chiffre_affaires_estime": ca_estime,
    }


@app.route("/api/artisan/roi", methods=["GET"])
@require_pro
def artisan_roi():
    """Rapport ROI à la demande pour le mois en cours."""
    artisan = db.session.get(Artisan, request.artisan_id)
    now = datetime.now(timezone.utc)
    period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    report = build_roi_report(artisan, period_start, now)
    return jsonify({"success": True, "roi": report})


def _pro_artisans_from_registry():
    """Artisans titulaires d'un droit Pro actif dans le registre central."""
    artisans = []
    entitlements = Entitlement.query.filter_by(right="pro", status="active").all()
    for entitlement in entitlements:
        artisan = db.session.get(Artisan, entitlement.artisan_id)
        if artisan is None:
            continue
        if get_effective_rights(artisan.id).get("pro_active"):
            artisans.append(artisan)
    return artisans


def send_monthly_roi_reports():
    """Envoie par email le rapport ROI du mois écoulé à chaque artisan Pro actif."""
    with app.app_context():
        now = datetime.now(timezone.utc)
        this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_end = this_month_start
        last_month_start = (this_month_start - timedelta(days=1)).replace(day=1)

        pro_artisans = _pro_artisans_from_registry()
        for artisan in pro_artisans:
            try:
                report = build_roi_report(artisan, last_month_start, last_month_end)
                html_content = f"""
                <h2>Votre rapport BâtiSwift — {last_month_start.strftime('%B %Y')}</h2>
                <ul>
                    <li>📞 Appels/leads récupérés : <strong>{report['appels_recuperes']}</strong></li>
                    <li>📄 Devis générés : <strong>{report['devis_generes']}</strong></li>
                    <li>💶 Chiffre d'affaires estimé : <strong>{report['chiffre_affaires_estime']} €</strong></li>
                </ul>
                <p><em>Chiffre d'affaires estimé à partir des budgets déclarés lors de la qualification, pas un montant facturé encaissé.</em></p>
                """
                sent = send_roi_report_once(
                    artisan.id,
                    artisan.email,
                    "📊 Votre rapport ROI mensuel BâtiSwift",
                    html_content,
                    last_month_start.strftime("%Y-%m"),
                )
                if sent:
                    logger.info("Rapport ROI mensuel envoyé à %s", artisan.email)
            except Exception as exc:
                logger.exception("Erreur envoi rapport ROI pour artisan %s: %s", artisan.id, exc)


def send_roi_report_once(recipient_id, email, subject, html_content, period_key):
    """Record an ROI delivery before sending to avoid duplicate emails."""
    from database import SchedulerJobDelivery

    delivery = SchedulerJobDelivery(
        job_name="roi_monthly_email",
        recipient_id=recipient_id,
        period_key=period_key,
        status="sending",
    )
    db.session.add(delivery)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False

    try:
        sent = send_brevo_email(email, subject, html_content)
        delivery.status = "sent" if sent else "failed"
        delivery.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
        return bool(sent)
    except Exception:
        db.session.rollback()
        logger.exception(
            "ROI delivery result is uncertain for artisan %s and period %s",
            recipient_id,
            period_key,
        )
        return False


def check_monthly_roi_job():
    """Job planifié : n'envoie réellement les rapports que le 1er jour du mois."""
    if datetime.now(timezone.utc).day == 1:
        send_monthly_roi_reports()


_scheduler_local_locks = {}
_scheduler_locks_guard = threading.Lock()


def _scheduler_lock_key(job_name):
    """Return a stable signed 64-bit key for PostgreSQL advisory locks."""
    digest = hashlib.blake2b(job_name.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def run_scheduled_job(job_name, slot, job):
    """Run each UTC slot once across workers; failed slots remain retryable."""
    from database import SchedulerJobState

    with app.app_context():
        connection = None
        lock_key = _scheduler_lock_key(job_name)
        local_lock = None
        locked = False
        try:
            connection = db.engine.connect()
            if db.engine.dialect.name == "postgresql":
                locked = bool(connection.execute(
                    text("SELECT pg_try_advisory_lock(:lock_key)"),
                    {"lock_key": lock_key},
                ).scalar())
                if not locked:
                    return False
            else:
                with _scheduler_locks_guard:
                    local_lock = _scheduler_local_locks.setdefault(
                        job_name, threading.Lock()
                    )
                locked = local_lock.acquire(blocking=False)
                if not locked:
                    return False

            state = db.session.get(SchedulerJobState, job_name)
            if state and state.last_successful_slot == slot:
                return False

            job()
            if state is None:
                state = SchedulerJobState(job_name=job_name)
                db.session.add(state)
            state.last_successful_slot = slot
            state.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
            return True
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                logger.exception("Scheduled job %s rollback failed for slot %s", job_name, slot)
            logger.exception("Scheduled job %s failed for slot %s", job_name, slot)
            return False
        finally:
            if connection is not None:
                if db.engine.dialect.name == "postgresql" and locked:
                    try:
                        connection.execute(
                            text("SELECT pg_advisory_unlock(:lock_key)"),
                            {"lock_key": lock_key},
                        )
                    except Exception:
                        logger.warning(
                            "Failed to release PostgreSQL advisory lock for job %s (slot %s)",
                            job_name,
                            slot,
                            exc_info=True,
                        )
                        if hasattr(connection, "invalidate"):
                            connection.invalidate()
                try:
                    connection.close()
                except Exception:
                    logger.warning(
                        "Failed to close database connection for job %s (slot %s)",
                        job_name,
                        slot,
                        exc_info=True,
                    )
            if local_lock and locked:
                local_lock.release()
            try:
                db.session.remove()
            except Exception:
                logger.warning(
                    "Failed to remove database session after job %s (slot %s)",
                    job_name,
                    slot,
                    exc_info=True,
                )


def _run_relance_slot():
    slot = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    return run_scheduled_job("relance_job", slot, check_relances)


def _run_roi_slot():
    slot = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return run_scheduled_job("roi_monthly_job", slot, check_monthly_roi_job)


def _run_marketplace_sync_retry_slot():
    slot = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    return run_scheduled_job("marketplace_sync_retry", slot, retry_marketplace_sync_jobs)

# ============================================================
# FAQ
# ============================================================
FAQ_KNOWLEDGE = """
BâtiSwift est une plateforme qui met en relation des clients ayant des travaux et des artisans qualifiés.
Les artisans paient 10€ par lead (client intéressé). Les clients déposent leur demande gratuitement.
Les délais de réponse varient selon les artisans.
Pour tout problème technique, contactez support@batiswift.fr.
"""


@app.route("/api/artisan/dashboard-stats", methods=["GET"])
@require_artisan
def artisan_dashboard_stats():
    """Indicateurs KPI du tableau de bord artisan (données isolées par artisan)."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    def _norm_label(value):
        raw = str(value or "").strip().lower()
        normalized = unicodedata.normalize("NFKD", raw)
        return "".join(c for c in normalized if not unicodedata.combining(c))

    now = datetime.utcnow()
    specialite = _norm_label(artisan.specialite)
    rayon_km = artisan.rayon or 30

    candidates = Lead.query.filter(
        Lead.statut == "disponible",
        or_(
            Lead.demande_type == "generale",
            and_(
                Lead.demande_type == "directe",
                Lead.direct_artisan_id == artisan.id,
            ),
        ),
        or_(
            Lead.purchase_pending_artisan_id.is_(None),
            Lead.purchase_pending_artisan_id == artisan.id,
            Lead.purchase_pending_expires_at.is_(None),
            Lead.purchase_pending_expires_at <= now,
        ),
    ).all()

    leads_disponibles = 0
    for lead in candidates:
        if lead.demande_type == "directe":
            leads_disponibles += 1
            continue
        has_geo = (
            artisan.latitude is not None
            and artisan.longitude is not None
            and lead.latitude is not None
            and lead.longitude is not None
        )
        if has_geo:
            if haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude) <= rayon_km:
                leads_disponibles += 1
            continue
        # Pas de géolocalisation fiable : la spécialité métier détermine
        # la pertinence du lead au lieu du rayon géographique.
        lead_trade = _norm_label(lead.type_travaux)
        if not specialite or not lead_trade or lead_trade in specialite or specialite in lead_trade:
            leads_disponibles += 1

    leads_achetes = (
        db.session.query(func.count(Lead.id))
        .filter(Lead.artisan_id == artisan.id, Lead.statut == "achet\u00e9")
        .scalar() or 0
    )

    avis_total, note_moyenne = db.session.query(
        func.count(Avis.id),
        func.avg(Avis.note),
    ).filter(Avis.artisan_id == artisan.id).one()
    avis_total = avis_total or 0
    note_moyenne = round(float(note_moyenne), 1) if note_moyenne is not None else None

    credit_cents = artisan.credit_cents or 0
    unread_notifications = (
        db.session.query(func.count(Notification.id))
        .filter(
            Notification.destinataire_type == "artisan",
            Notification.destinataire_id == artisan.id,
            Notification.statut == "sent",
        )
        .scalar() or 0
    )

    return jsonify({
        "success": True,
        "leads_disponibles": leads_disponibles,
        "leads_achetes": leads_achetes,
        "avis_total": avis_total,
        "note_moyenne": note_moyenne,
        "credit_cents": credit_cents,
        "balance_eur": round(credit_cents / 100, 2),
        "unread_notifications": unread_notifications,
        "rayon_km": rayon_km,
        "specialite": artisan.specialite or "",
        "plan": artisan.plan or "standard",
        "subscription_active": bool(artisan.subscription_active),
        "stripe_account_status": artisan.stripe_account_status or "not_created",
    })


@app.route("/api/faq", methods=["POST"])
@limiter.limit("30 per hour")
def faq():
    data = request.get_json(silent=True) or {}
    question = str(data.get("question", "")).strip()
    if not question:
        return jsonify({"error": "Question requise"}), 400
    if not selected_provider_names():
        return jsonify({"error": "Service FAQ indisponible"}), 503

    prompt = f"""Tu es l'assistant de BâtiSwift. Base-toi UNIQUEMENT sur la documentation suivante.
Si la documentation ne permet pas de répondre, dis clairement que l'information n'est pas disponible.
Documentation :
{FAQ_KNOWLEDGE}
Question : {question}
Réponse courte et utile :"""
    try:
        return jsonify({"reponse": run_text(prompt)})
    except Exception as exc:
        logger.error("FAQ Gemini error: %s", exc)
        return jsonify({"error": "Service FAQ indisponible"}), 503

# ============================================================
# STATS
# ============================================================
@app.route("/api/stats", methods=["GET"])
def stats():
    return jsonify({
        "leads_disponibles": Lead.query.filter_by(
            statut="disponible",
            demande_type="generale",
        ).count(),
        "artisans_inscrits": Artisan.query.filter_by(role="artisan").count(),
        "leads_total": Lead.query.filter_by(demande_type="generale").count(),
        "leads_vendus": Lead.query.filter_by(
            statut="acheté",
            demande_type="generale",
        ).count(),
    })

# ============================================================
# STRIPE — ACHAT LEAD
# ============================================================
def _payment_intent_value(intent, key, default=None):
    getter = getattr(intent, "get", None)
    if callable(getter):
        return getter(key, default)
    return getattr(intent, key, default)


def _clear_lead_payment_lock(attempt):
    Lead.query.filter(
        Lead.id == attempt.lead_id,
        Lead.purchase_pending_artisan_id == attempt.artisan_id,
        Lead.purchase_pending_request_key == attempt.request_key,
    ).update(
        {
            "purchase_pending_artisan_id": None,
            "purchase_pending_request_key": None,
            "purchase_pending_expires_at": None,
        },
        synchronize_session=False,
    )


def _payment_attempt_status(attempt, intent):
    status = _payment_intent_value(intent, "status", "")
    if status in {
        "requires_payment_method",
        "requires_confirmation",
        "requires_action",
        "processing",
        "requires_capture",
        "succeeded",
        "canceled",
    }:
        attempt.status = status
    return status


def _intent_matches_attempt(intent, attempt):
    metadata = _payment_intent_value(intent, "metadata", {}) or {}
    return (
        _payment_intent_value(intent, "id") == attempt.stripe_payment_intent_id
        and _payment_intent_value(intent, "amount") == attempt.amount_cents
        and str(_payment_intent_value(intent, "currency", "")).lower()
        == attempt.currency.lower()
        and str(metadata.get("purchase_type", "")) == "lead_purchase"
        and str(metadata.get("lead_id", "")) == str(attempt.lead_id)
        and str(metadata.get("artisan_id", "")) == str(attempt.artisan_id)
        and str(metadata.get("attempt_id", "")) == str(attempt.id)
    )


def _create_or_retrieve_attempt_intent(attempt):
    if attempt.stripe_payment_intent_id:
        intent = stripe.PaymentIntent.retrieve(attempt.stripe_payment_intent_id)
        if not _intent_matches_attempt(intent, attempt):
            raise ValueError("Le PaymentIntent ne correspond pas à la tentative.")
    else:
        intent = stripe.PaymentIntent.create(
            amount=attempt.amount_cents,
            currency=attempt.currency,
            metadata={
                "purchase_type": "lead_purchase",
                "lead_id": str(attempt.lead_id),
                "artisan_id": str(attempt.artisan_id),
                "attempt_id": str(attempt.id),
            },
            description=f"BâtiSwift — achat lead #{attempt.lead_id}",
            idempotency_key=attempt.stripe_idempotency_key,
        )
        intent_id = _payment_intent_value(intent, "id")
        if not intent_id or not _payment_intent_value(intent, "client_secret"):
            raise ValueError("Stripe n'a pas retourné un PaymentIntent utilisable.")
        if (
            _payment_intent_value(intent, "amount") != attempt.amount_cents
            or str(_payment_intent_value(intent, "currency", "")).lower()
            != attempt.currency.lower()
        ):
            raise ValueError("Le PaymentIntent créé ne correspond pas à la tentative.")
        metadata = _payment_intent_value(intent, "metadata", {}) or {}
        if (
            str(metadata.get("purchase_type", "")) != "lead_purchase"
            or str(metadata.get("lead_id", "")) != str(attempt.lead_id)
            or str(metadata.get("artisan_id", "")) != str(attempt.artisan_id)
            or str(metadata.get("attempt_id", "")) != str(attempt.id)
        ):
            raise ValueError("Les métadonnées du PaymentIntent sont incohérentes.")
        attempt.stripe_payment_intent_id = intent_id

    status = _payment_attempt_status(attempt, intent)
    if status == "succeeded":
        attempt.status = "awaiting_webhook"
    elif status == "canceled":
        _clear_lead_payment_lock(attempt)
    elif status not in {
        "requires_payment_method",
        "requires_confirmation",
        "requires_action",
        "processing",
        "requires_capture",
    }:
        raise ValueError("Statut PaymentIntent non pris en charge.")

    db.session.commit()
    return intent


def _payment_intent_response(attempt):
    if attempt.status == "succeeded":
        return jsonify({
            "status": "succeeded",
            "request_key": attempt.request_key,
        }), 200
    if attempt.status == "awaiting_webhook":
        return jsonify({
            "status": "awaiting_webhook",
            "request_key": attempt.request_key,
        }), 202
    if attempt.status in {"canceled", "refunded", "refund_pending"}:
        return jsonify({"error": "Cette tentative de paiement n'est plus active."}), 409

    try:
        intent = _create_or_retrieve_attempt_intent(attempt)
    except ValueError as exc:
        db.session.rollback()
        logger.error(
            "PaymentIntent incohérent pour lead=%s artisan=%s: %s",
            attempt.lead_id,
            attempt.artisan_id,
            exc,
        )
        return jsonify({"error": "Le paiement ne peut pas être préparé."}), 502
    except Exception:
        db.session.rollback()
        logger.exception(
            "Erreur Stripe PaymentIntent lead=%s artisan=%s",
            attempt.lead_id,
            attempt.artisan_id,
        )
        return jsonify({"error": "Erreur lors de la création du paiement Stripe."}), 502

    if attempt.status == "awaiting_webhook":
        return jsonify({
            "status": "awaiting_webhook",
            "request_key": attempt.request_key,
        }), 202
    if attempt.status == "canceled":
        return jsonify({"error": "Cette tentative de paiement a été annulée."}), 409

    return jsonify({
        "client_secret": _payment_intent_value(intent, "client_secret"),
        "publishable_key": os.environ.get("STRIPE_PUBLISHABLE_KEY", ""),
        "request_key": attempt.request_key,
        "status": attempt.status,
    })


def _cancel_expired_lead_payment(lead, attempt):
    if not attempt:
        result = Lead.query.filter(
            Lead.id == lead.id,
            Lead.purchase_pending_request_key
            == lead.purchase_pending_request_key,
            Lead.purchase_pending_expires_at <= datetime.utcnow(),
        ).update(
            {
                "purchase_pending_artisan_id": None,
                "purchase_pending_request_key": None,
                "purchase_pending_expires_at": None,
            },
            synchronize_session=False,
        )
        db.session.commit()
        return result == 1

    try:
        intent = _create_or_retrieve_attempt_intent(attempt)
        status = _payment_intent_value(intent, "status", "")
        if status in {"succeeded", "processing", "requires_capture"}:
            attempt.status = (
                "awaiting_webhook" if status == "succeeded" else status
            )
            lead.purchase_pending_expires_at = (
                datetime.utcnow()
                + timedelta(minutes=LEAD_PAYMENT_RESERVATION_MINUTES)
            )
            db.session.commit()
            return False
        if status != "canceled":
            intent = stripe.PaymentIntent.cancel(
                attempt.stripe_payment_intent_id,
                idempotency_key=(
                    "lead-purchase-cancel:"
                    + attempt.stripe_payment_intent_id
                ),
            )
            if _payment_intent_value(intent, "status") != "canceled":
                db.session.rollback()
                return False
        attempt.status = "canceled"
        _clear_lead_payment_lock(attempt)
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        logger.exception(
            "Impossible d'annuler la tentative expirée du lead %s",
            lead.id,
        )
        return False


@app.route("/api/create-payment-intent", methods=["POST"])
@require_artisan
def create_payment_intent():
    if not app.config.get("LEAD_PAYMENTS_ENABLED", False):
        return jsonify({"error": "Les achats de leads sont désactivés."}), 503
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    artisan = db.session.get(Artisan, request.artisan_id)
    data = request.get_json(silent=True) or {}
    if "amount" in data or "currency" in data:
        return jsonify({
            "error": "Le montant et la devise sont déterminés par le serveur."
        }), 400

    try:
        lead_id = int(data.get("lead_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "lead_id invalide."}), 400
    if lead_id < 1:
        return jsonify({"error": "lead_id invalide."}), 400

    try:
        request_key = str(uuid.UUID(str(data.get("request_key", ""))))
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "request_key doit être un UUID valide."}), 400

    try:
        attempt = LeadPaymentAttempt.query.filter_by(
            request_key=request_key,
        ).first()
        if attempt:
            if attempt.lead_id != lead_id or attempt.artisan_id != artisan.id:
                return jsonify({"error": "Cette clé de paiement est déjà utilisée."}), 409
            if attempt.status in {"canceled", "refunded", "refund_pending"}:
                return jsonify({"error": "Cette tentative de paiement n'est plus active."}), 409
            return _payment_intent_response(attempt)

        lead = db.session.get(Lead, lead_id)
    except OperationalError as exc:
        db.session.rollback()
        message = str(exc).lower()
        if "locked" not in message and "deadlock" not in message:
            raise
        logger.info("Lecture concurrente du lead %s reportée.", lead_id)
        return jsonify({"error": "Ce lead est déjà réservé ou acheté."}), 409
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    if (
        lead.statut != "disponible"
        or lead.artisan_id is not None
        or lead.stripe_payment_id is not None
    ):
        return jsonify({"error": "Ce lead n'est plus disponible."}), 409
    if lead.demande_type not in {"generale", "directe"}:
        return jsonify({"error": "Le type de demande ne permet pas un achat."}), 409
    if (
        lead.demande_type == "directe"
        and lead.direct_artisan_id != artisan.id
    ):
        return jsonify({"error": "Cette demande est réservée à l'artisan ciblé."}), 403

    # RGPD : un lead n'est commercialisable que si la personne a autorisé
    # la transmission de ses coordonnées à des artisans partenaires.
    # L'achat du lead par un artisan ne vaut JAMAIS autorisation de la
    # personne concernée.
    if not getattr(lead, "consentement_coordonnees", False):
        logger.info(
            "Achat refusé lead %s artisan %s : autorisation de transmission "
            "des coordonnées absente.",
            lead_id, artisan.id,
        )
        return jsonify({
            "error": "Ce lead n'est pas commercialisable : l'autorisation de "
                     "transmission des coordonnées est absente."
        }), 409

    if (
        artisan.latitude is not None
        and artisan.longitude is not None
        and lead.latitude is not None
        and lead.longitude is not None
    ):
        distance = haversine(artisan.latitude, artisan.longitude, lead.latitude, lead.longitude)
        if distance > (artisan.rayon or 30):
            return jsonify({"error": "Ce lead est hors de votre rayon."}), 403

    now = datetime.utcnow()
    if lead.purchase_pending_request_key:
        try:
            pending_attempt = LeadPaymentAttempt.query.filter_by(
                request_key=lead.purchase_pending_request_key,
            ).first()
        except OperationalError as exc:
            db.session.rollback()
            message = str(exc).lower()
            if "locked" not in message and "deadlock" not in message:
                raise
            logger.info("Lecture concurrente de la tentative du lead %s reportée.", lead_id)
            return jsonify({"error": "Ce lead est déjà réservé ou acheté."}), 409
        if (
            lead.purchase_pending_expires_at
            and lead.purchase_pending_expires_at > now
        ):
            if lead.purchase_pending_artisan_id != artisan.id:
                return jsonify({"error": "Un paiement pour ce lead est déjà en cours."}), 409
            if not pending_attempt:
                return jsonify({"error": "La réservation du lead doit être réconciliée."}), 409
            return _payment_intent_response(pending_attempt)
        if not _cancel_expired_lead_payment(lead, pending_attempt):
            return jsonify({
                "error": "Le paiement précédent est encore en cours de vérification."
            }), 409
        db.session.expire_all()
        lead = db.session.get(Lead, lead_id)

    request_key_filter = Lead.purchase_pending_request_key.is_(None)
    try:
        result = Lead.query.filter(
            Lead.id == lead_id,
            Lead.statut == "disponible",
            Lead.artisan_id.is_(None),
            Lead.stripe_payment_id.is_(None),
            Lead.purchase_pending_artisan_id.is_(None),
            request_key_filter,
            or_(
                Lead.demande_type == "generale",
                and_(
                    Lead.demande_type == "directe",
                    Lead.direct_artisan_id == artisan.id,
                ),
            ),
        ).update(
            {
                "purchase_pending_artisan_id": artisan.id,
                "purchase_pending_request_key": request_key,
                "purchase_pending_expires_at": now
                + timedelta(minutes=LEAD_PAYMENT_RESERVATION_MINUTES),
            },
            synchronize_session=False,
        )
    except OperationalError as exc:
        db.session.rollback()
        message = str(exc).lower()
        if "locked" not in message and "deadlock" not in message:
            raise
        logger.info("Réservation concurrente du lead %s refusée.", lead_id)
        return jsonify({"error": "Ce lead est déjà réservé ou acheté."}), 409
    if result != 1:
        db.session.rollback()
        db.session.expire_all()
        existing_attempt = LeadPaymentAttempt.query.filter_by(
            request_key=request_key,
            lead_id=lead_id,
            artisan_id=artisan.id,
        ).first()
        if existing_attempt:
            return _payment_intent_response(existing_attempt)
        return jsonify({"error": "Ce lead est déjà réservé ou acheté."}), 409

    attempt = LeadPaymentAttempt(
        lead_id=lead_id,
        artisan_id=artisan.id,
        request_key=request_key,
        stripe_idempotency_key="lead-purchase:" + request_key,
        amount_cents=lead.effective_price_cents,
        currency=LEAD_CURRENCY,
        status="creating",
    )
    db.session.add(attempt)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing_attempt = LeadPaymentAttempt.query.filter_by(
            request_key=request_key,
        ).first()
        if (
            existing_attempt
            and existing_attempt.lead_id == lead_id
            and existing_attempt.artisan_id == artisan.id
        ):
            return _payment_intent_response(existing_attempt)
        return jsonify({"error": "Cette tentative de paiement existe déjà."}), 409

    return _payment_intent_response(attempt)


@app.route("/api/artisan/lead-purchases/<string:request_key>", methods=["GET"])
@require_artisan
def artisan_lead_purchase_status(request_key):
    attempt = LeadPaymentAttempt.query.filter_by(
        request_key=request_key,
        artisan_id=request.artisan_id,
    ).first()
    if not attempt:
        return jsonify({"error": "Tentative de paiement introuvable."}), 404

    lead = db.session.get(Lead, attempt.lead_id)
    return jsonify({
        "request_key": attempt.request_key,
        "status": attempt.status,
        "lead_status": lead.statut if lead else None,
        "purchased": bool(
            lead
            and lead.statut == "acheté"
            and lead.artisan_id == request.artisan_id
            and lead.stripe_payment_id == attempt.stripe_payment_intent_id
        ),
    })


@app.route(
    "/api/artisan/lead-purchases/<string:request_key>/cancel",
    methods=["POST"],
)
@require_artisan
def cancel_artisan_lead_purchase(request_key):
    attempt = LeadPaymentAttempt.query.filter_by(
        request_key=request_key,
        artisan_id=request.artisan_id,
    ).first()
    if not attempt:
        return jsonify({"error": "Tentative de paiement introuvable."}), 404
    if attempt.status == "canceled":
        return jsonify({"status": "canceled"})
    if attempt.status in {"succeeded", "awaiting_webhook", "refund_pending"}:
        return jsonify({
            "error": "Le paiement est en cours de confirmation et ne peut pas être annulé ici."
        }), 409
    if not attempt.stripe_payment_intent_id:
        return jsonify({"error": "Le paiement est encore en préparation."}), 409

    try:
        intent = stripe.PaymentIntent.retrieve(
            attempt.stripe_payment_intent_id,
        )
        status = _payment_intent_value(intent, "status", "")
        if status in {"succeeded", "processing", "requires_capture"}:
            attempt.status = (
                "awaiting_webhook" if status == "succeeded" else status
            )
            db.session.commit()
            return jsonify({
                "error": "Le paiement est en cours de confirmation."
            }), 409
        if status != "canceled":
            intent = stripe.PaymentIntent.cancel(
                attempt.stripe_payment_intent_id,
                idempotency_key=(
                    "lead-purchase-cancel:"
                    + attempt.stripe_payment_intent_id
                ),
            )
            if _payment_intent_value(intent, "status") != "canceled":
                return jsonify({"error": "Stripe n'a pas annulé le paiement."}), 502
        attempt.status = "canceled"
        _clear_lead_payment_lock(attempt)
        db.session.commit()
        return jsonify({"status": "canceled"})
    except Exception:
        db.session.rollback()
        logger.exception(
            "Erreur d'annulation du paiement lead=%s artisan=%s",
            attempt.lead_id,
            attempt.artisan_id,
        )
        return jsonify({"error": "Impossible d'annuler le paiement Stripe."}), 502

# ============================================================
# STRIPE — ABONNEMENT
# ============================================================
@app.route("/api/create-subscription", methods=["POST"])
@require_artisan
def create_subscription():
    """Alias de route vers le catalogue central BâtiSwift Pro.

    Cette route est un simple alias de POST /api/pro/v1/checkout : une seule
    logique de checkout existe (offre par defaut pro_independant) et les droits
    restent centralises dans le registre Entitlement. La vue Flask enregistree
    est appelee dans le contexte de la requete courante (le corps JSON, vide
    ou absent, est gere par le checkout central qui retient le plan par
    defaut). Si la vue centrale est introuvable, on repond 503 avec un
    pointeur.
    """
    checkout_view = current_app.view_functions.get("pro_checkout_create")
    if checkout_view is None:
        return jsonify({
            "error": "Le checkout central n'est pas disponible.",
            "use": "/api/pro/v1/checkout",
        }), 503
    return checkout_view()

# ============================================================
# FACTURATION / PORTAIL STRIPE
# ============================================================
@app.route("/api/artisan/billing", methods=["GET"])
@require_artisan
def get_billing_info():
    artisan = db.session.get(Artisan, request.artisan_id)
    customer_id = getattr(artisan, "stripe_customer_id", None)
    if not customer_id:
        return jsonify({"card": None, "invoices": []})

    try:
        payment_methods = stripe.PaymentMethod.list(customer=customer_id, type="card", limit=1)
        card = None
        if payment_methods.data:
            pm = payment_methods.data[0]
            card = {
                "brand": pm.card.brand,
                "last4": pm.card.last4,
                "exp_month": pm.card.exp_month,
                "exp_year": pm.card.exp_year,
            }

        invoices = stripe.Invoice.list(customer=customer_id, limit=12, status="paid")
        invoice_list = []
        for invoice in invoices.auto_paging_iter():
            invoice_list.append({
                "id": invoice.id,
                "date": datetime.fromtimestamp(invoice.created, tz=timezone.utc).strftime("%d/%m/%Y"),
                "description": invoice.lines.data[0].description if invoice.lines.data else "Facture BâtiSwift",
                "amount_paid": invoice.amount_paid / 100,
                "currency": invoice.currency,
                "invoice_pdf": invoice.invoice_pdf,
            })
        return jsonify({"card": card, "invoices": invoice_list})
    except Exception as exc:
        logger.exception("Erreur facturation Stripe: %s", exc)
        return jsonify({"error": "Impossible de récupérer les informations de facturation."}), 502


@app.route("/api/artisan/portal", methods=["POST"])
@require_artisan
def stripe_portal():
    artisan = db.session.get(Artisan, request.artisan_id)
    customer_id = getattr(artisan, "stripe_customer_id", None)
    if not customer_id:
        return jsonify({"error": "Aucun abonnement Stripe associé à ce compte."}), 400

    try:
        session = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=f"{FRONTEND_URL}/parametres.html",
        )
        return jsonify({"portal_url": session.url})
    except Exception as exc:
        logger.exception("Erreur portail Stripe: %s", exc)
        return jsonify({"error": "Impossible d'ouvrir le portail Stripe."}), 502            

# ============================================================
# STRIPE CONNECT — ONBOARDING ARTISAN
# ============================================================
# Stripe Connect Express : l'artisan remplit un formulaire hébergé
# par Stripe (IBAN, identité, etc.). BâtiSwift ne stocke que
# l'identifiant de compte et le statut.
STRIPE_CONNECT_COUNTRY = os.environ.get("STRIPE_CONNECT_COUNTRY", "FR")


def _sign_refresh_token(artisan_id):
    """Signe un token HMAC pour l'URL de refresh.

    Stripe revient en GET sans header Authorization : on ne peut pas
    utiliser le JWT habituel. On signe donc un token court qui contient
    l'artisan_id et qu'on peut vérifier en retour.
    """
    msg = str(artisan_id).encode()
    sig = hmac.new(JWT_SECRET.encode(), msg, hashlib.sha256).hexdigest()
    return f"{artisan_id}.{sig}"


def _verify_refresh_token(token):
    """Vérifie un token de refresh. Retourne l'artisan_id ou None."""
    try:
        parts = (token or "").split(".")
        if len(parts) != 2:
            return None
        artisan_id_str, sig = parts
        expected = hmac.new(
            JWT_SECRET.encode(),
            artisan_id_str.encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        return int(artisan_id_str)
    except Exception:
        return None


def _create_express_account(artisan):
    """Crée un compte Stripe Connect Express (API v2) pour l'artisan."""
    account = stripe.v2.core.accounts.create({
        "contact_email": artisan.email,
        "display_name": artisan.nom,
        "identity": {
            "country": STRIPE_CONNECT_COUNTRY,
            "entity_type": "individual",
        },
        "dashboard": "express",
        "defaults": {
            "responsibilities": {
                "fees_collector": "application",
                "losses_collector": "application",
            }
        },
        "configuration": {
            "recipient": {
                "capabilities": {
                    "stripe_transfers": {"requested": True}
                }
            }
        },
        "metadata": {"artisan_id": str(artisan.id)},
    })
    artisan.stripe_account_id = account.id
    artisan.stripe_account_status = "pending"
    db.session.commit()
    return account


def _create_account_link(artisan):
    """Génère un lien d'onboarding Stripe (API v2) pour l'artisan."""
    refresh_token = _sign_refresh_token(artisan.id)
    link = stripe.v2.core.account_links.create({
        "account": artisan.stripe_account_id,
        "use_case": {
            "type": "account_onboarding",
            "account_onboarding": {
                "configurations": ["recipient"],
                "refresh_url": (
                    f"{BACKEND_URL}/api/artisan/stripe/connect/refresh"
                    f"?token={refresh_token}"
                ),
                "return_url": f"{FRONTEND_URL}/stripe.html?stripe=success",
            }
        }
    })
    return link.url


def _compute_stripe_status(account):
    """Calcule le statut BâtiSwift à partir de l'objet Stripe Account."""
    if not account.get("details_submitted"):
        return "pending"
    if account.get("charges_enabled") and account.get("payouts_enabled"):
        return "verified"
    if account.get("requirements", {}).get("disabled_reason"):
        return "restricted"
    return "pending"


@app.route("/api/artisan/stripe/connect", methods=["POST"])
@require_artisan
def stripe_connect():
    """Crée le compte Stripe Express de l'artisan (si pas déjà créé)
    et renvoie l'URL d'onboarding à ouvrir dans le navigateur."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    try:
        if not artisan.stripe_account_id:
            _create_express_account(artisan)

        url = _create_account_link(artisan)
        return jsonify({
            "success": True,
            "onboarding_url": url,
            "status": artisan.stripe_account_status or "pending",
        })
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe Connect artisan %s: %s", artisan.id, exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502
    except Exception as exc:
        logger.exception(
            "Erreur inattendue Stripe Connect artisan %s: %s",
            artisan.id, exc,
        )
        return jsonify({"error": "Impossible de créer le compte Stripe."}), 500


@app.route("/api/artisan/stripe/connect/refresh", methods=["GET"])
def stripe_connect_refresh():
    """Stripe redirige ici quand le lien d'onboarding a expiré.

    On régénère un lien et on redirige automatiquement l'artisan
    vers Stripe. Il ne voit rien, l'expérience est fluide.
    """
    token = request.args.get("token", "")
    artisan_id = _verify_refresh_token(token)
    if not artisan_id:
        return jsonify({"error": "Lien invalide."}), 400

    artisan = db.session.get(Artisan, artisan_id)
    if not artisan or not artisan.stripe_account_id:
        return jsonify({"error": "Compte introuvable."}), 404

    try:
        url = _create_account_link(artisan)
        return redirect(url)
    except Exception as exc:
        logger.exception(
            "Erreur régénération lien onboarding artisan %s: %s",
            artisan.id, exc,
        )
        return jsonify({"error": "Impossible de régénérer le lien."}), 502


@app.route("/api/artisan/stripe/status", methods=["GET"])
@require_artisan
def stripe_status():
    """Renvoie le statut Stripe Connect de l'artisan connecté (API v2)."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404

    if not artisan.stripe_account_id:
        return jsonify({
            "success": True,
            "status": "not_created",
            "account_id": None,
            "charges_enabled": False,
            "payouts_enabled": False,
            "details_submitted": False,
        })

    try:
        account = stripe.v2.core.accounts.retrieve(artisan.stripe_account_id)

        # En v2, le statut se lit via les configurations et les exigences
        recipient_config = account.get("configuration", {}).get("recipient", {})
        capabilities = recipient_config.get("capabilities", {})
        requirements = account.get("requirements", {})

        transfers_enabled = capabilities.get("stripe_transfers", {}).get("status") == "active"
        details_submitted = requirements.get("summary", {}).get("minimum_deadline", {}).get("status") == "passed"

        if transfers_enabled:
            status = "verified"
        elif details_submitted:
            status = "pending"
        elif requirements.get("disabled_reason"):
            status = "restricted"
        else:
            status = "pending"

        if artisan.stripe_account_status != status:
            artisan.stripe_account_status = status
            db.session.commit()

        return jsonify({
            "success": True,
            "status": status,
            "account_id": artisan.stripe_account_id,
            "charges_enabled": transfers_enabled,
            "payouts_enabled": transfers_enabled,
            "details_submitted": details_submitted,
        })
    except stripe.error.StripeError as exc:
        logger.warning("Impossible de récupérer le compte Stripe artisan %s: %s", artisan.id, exc)
        return jsonify({
            "success": True,
            "status": artisan.stripe_account_status or "not_created",
            "account_id": artisan.stripe_account_id,
        })
    except Exception as exc:
        logger.exception("Erreur inattendue stripe_status artisan %s: %s", artisan.id, exc)
        return jsonify({"error": "Erreur interne."}), 500

# ============================================================
# WEBHOOK STRIPE
# ============================================================
def _refund_lead_payment(attempt, payment_intent_id, reason):
    if attempt:
        attempt.status = "refund_pending"
        attempt.failure_code = reason[:100]
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception(
                "Impossible d'enregistrer le remboursement du PaymentIntent %s",
                payment_intent_id,
            )
            return False

    try:
        refund = stripe.Refund.create(
            payment_intent=payment_intent_id,
            idempotency_key="lead-purchase-refund:" + payment_intent_id,
        )
    except Exception:
        db.session.rollback()
        logger.exception(
            "Échec du remboursement du PaymentIntent %s (%s)",
            payment_intent_id,
            reason,
        )
        return False

    if attempt:
        attempt.refund_id = _payment_intent_value(refund, "id")
        attempt.status = (
            "refunded"
            if _payment_intent_value(refund, "status") == "succeeded"
            else "refund_pending"
        )
        if attempt.status == "refunded":
            _clear_lead_payment_lock(attempt)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception(
                "Remboursement Stripe créé mais statut non enregistré pour %s",
                payment_intent_id,
            )
            return False
    logger.error(
        "PaymentIntent %s remboursé ou en remboursement (%s)",
        payment_intent_id,
        reason,
    )
    return True


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


MAX_MARKETPLACE_SYNC_ATTEMPTS = max(1, int(os.environ.get("MAX_MARKETPLACE_SYNC_ATTEMPTS", "12")))
MARKETPLACE_SYNC_RETRY_BASE_MINUTES = 15
MARKETPLACE_SYNC_RETRY_MAX_MINUTES = 360


def _schedule_marketplace_sync_retry(job, error):
    retryable = job.attempts < MAX_MARKETPLACE_SYNC_ATTEMPTS
    job.status = "pending" if retryable else "failed"
    job.last_error = str(error)[:1000]
    if retryable:
        delay_minutes = min(
            MARKETPLACE_SYNC_RETRY_BASE_MINUTES * (2 ** max(job.attempts - 1, 0)),
            MARKETPLACE_SYNC_RETRY_MAX_MINUTES,
        )
        job.next_attempt_at = _utcnow() + timedelta(minutes=delay_minutes)
    else:
        job.next_attempt_at = None
    return retryable


def _get_marketplace_sync_job(lead, connection):
    job = MarketplaceSyncJob.query.filter_by(
        lead_id=lead.id,
        laz_company_id=connection.laz_company_id,
    ).first()
    if job is None:
        job = MarketplaceSyncJob(
            artisan_id=lead.artisan_id,
            lead_id=lead.id,
            laz_company_id=connection.laz_company_id,
            status="pending",
        )
        db.session.add(job)
        db.session.flush()
    return job


def _sync_lead_to_laz(lead, artisan):
    """Synchronise un lead acheté sans bloquer le paiement.

    Une seule connexion activée est acceptée. Si plusieurs entreprises sont
    connectées, la synchronisation est refusée plutôt que choisie arbitrairement.
    Les erreurs temporaires restent dans une file persistante de reprise.
    """
    if not getattr(lead, "consentement_coordonnees", False):
        return
    if lead.statut != "acheté" or lead.artisan_id != artisan.id:
        return
    connections = LazConnection.query.filter_by(
        artisan_id=artisan.id,
        sync_enabled=True,
    ).all()
    if not connections or len(connections) > 1:
        # Ne jamais laisser une file orpheline tourner indéfiniment lorsqu'aucune
        # connexion unique ne permet de déterminer l'entreprise cible.
        jobs = MarketplaceSyncJob.query.filter_by(
            lead_id=lead.id,
            artisan_id=artisan.id,
        ).all()
        for job in jobs:
            job.status = "failed"
            job.last_error = (
                "Connexion Laz absente ou révoquée."
                if not connections
                else "Mapping multi-entreprises requis."
            )
            job.next_attempt_at = None
        if jobs:
            db.session.commit()
        if not connections:
            return
        logger.warning(
            "Synchro Laz lead=%s ignorée : plusieurs entreprises connectées, mapping requis.",
            lead.id,
        )
        return
    connection = connections[0]
    job = _get_marketplace_sync_job(lead, connection)
    if job.status == "succeeded":
        return
    from pro_laz_sync import resolve_or_refresh_laz_connection

    delegated, conn_err = resolve_or_refresh_laz_connection(connection)
    if conn_err is not None or delegated is None:
        job.attempts += 1
        if conn_err == "TOKEN_REFRESH_UNAVAILABLE":
            retryable = _schedule_marketplace_sync_retry(
                job,
                "Laz temporairement indisponible pendant le renouvellement du jeton.",
            )
        else:
            retryable = False
            job.status = "failed"
            job.last_error = (
                "Jeton de renouvellement Laz refusé : reconnexion requise."
                if conn_err == "TOKEN_REJECTED"
                else (
                    "Jeton Laz expiré : reconnexion requise."
                    if conn_err == "TOKEN_EXPIRED"
                    else "Jeton Laz illisible : reconnexion requise."
                )
            )
            job.next_attempt_at = None
        db.session.commit()
        logger.warning(
            "Synchro Laz lead=%s %s (%s, tentative %s/%s).",
            lead.id,
            "reportée" if retryable else "arrêtée",
            conn_err,
            job.attempts,
            MAX_MARKETPLACE_SYNC_ATTEMPTS,
        )
        return
    scopes = delegated.scopes
    if "contacts:write" not in scopes and "admin" not in scopes:
        job.status = "failed"
        job.last_error = "Scope contacts:write absent."
        job.next_attempt_at = None
        db.session.commit()
        logger.warning("Synchro Laz lead=%s en échec : contacts:write absent.", lead.id)
        return
    notes_parts = [
        "Lead Marketplace BâtiSwift",
        f"Ville : {lead.client_ville}" if lead.client_ville else "",
        f"Type de travaux : {lead.type_travaux}" if lead.type_travaux else "",
    ]
    contact_data = {
        "name": lead.client_nom or "Anonyme",
        "phone": lead.client_telephone or "",
        "address": lead.client_ville or "",
        "contact_type": "client",
        "source": "marketplace",
        "marketplace_lead_id": str(lead.id),
        "notes": " | ".join(p for p in notes_parts if p),
    }
    job.attempts += 1
    job.status = "pending"
    job.last_error = None
    db.session.commit()
    try:
        laz_create_contact(
            delegated,
            contact_data,
            f"marketplace-lead-{lead.id}-{connection.laz_company_id}",
        )
    except LazConnectorError as exc:
        retryable = (
            exc.code == "TEMPORARY_UNAVAILABLE"
            and job.attempts < MAX_MARKETPLACE_SYNC_ATTEMPTS
        )
        if retryable:
            _schedule_marketplace_sync_retry(job, exc)
        else:
            job.status = "failed"
            job.last_error = str(exc)[:1000]
            job.next_attempt_at = None
        db.session.commit()
        logger.error("Synchro Laz lead=%s échouée (non bloquante) : %s", lead.id, exc)
        return
    except Exception as exc:
        _schedule_marketplace_sync_retry(job, exc)
        db.session.commit()
        logger.exception("Synchro Laz lead=%s reportée : erreur inattendue.", lead.id)
        return
    job.status = "succeeded"
    job.last_error = None
    job.next_attempt_at = None
    db.session.commit()
    logger.info(
        "Synchro Laz lead=%s -> contact créé/mis à jour (company=%s).",
        lead.id, connection.laz_company_id,
    )


def _process_marketplace_sync_job(job):
    """Exécute un job sans laisser une erreur SQL invalider tout le lot."""
    job_id = job.id
    try:
        lead = db.session.get(Lead, job.lead_id)
        artisan = db.session.get(Artisan, job.artisan_id)
        if lead is None or artisan is None:
            job.status = "failed"
            job.last_error = "Lead ou artisan supprimé."
            job.next_attempt_at = None
            db.session.commit()
            return
        _sync_lead_to_laz(lead, artisan)
    except Exception:
        # Une erreur de flush peut invalider la session SQLAlchemy. On la
        # réinitialise puis on replanifie ce seul job, sans bloquer les autres.
        db.session.rollback()
        logger.exception("Erreur inattendue pendant la synchro Laz job=%s.", job_id)
        try:
            current = db.session.get(MarketplaceSyncJob, job_id)
            if current is not None:
                current.attempts += 1
                _schedule_marketplace_sync_retry(
                    current, "Erreur interne : nouvelle tentative planifiée."
                )
                db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Impossible de replanifier la synchro Laz job=%s.", job_id)


def retry_marketplace_sync_jobs():
    """Traite les synchronisations temporairement en attente."""
    now = _utcnow()
    jobs = MarketplaceSyncJob.query.filter(
        MarketplaceSyncJob.status == "pending",
        or_(
            MarketplaceSyncJob.next_attempt_at.is_(None),
            MarketplaceSyncJob.next_attempt_at <= now,
        ),
    ).limit(50).all()
    for job in jobs:
        _process_marketplace_sync_job(job)


@app.post("/api/artisan/laz-sync/retry")
@limiter.limit("30 per hour", key_func=_user_rate_limit_key)
@require_artisan
def artisan_laz_sync_retry():
    """Réarme au maximum 50 synchronisations après correction de la connexion."""
    jobs = MarketplaceSyncJob.query.filter(
        MarketplaceSyncJob.artisan_id == request.artisan_id,
        MarketplaceSyncJob.status.in_(["pending", "failed"]),
    ).order_by(MarketplaceSyncJob.created_at).limit(50).all()
    job_ids = [job.id for job in jobs]
    for job in jobs:
        job.status = "pending"
        job.attempts = 0
        job.next_attempt_at = _utcnow()
        job.last_error = None
    db.session.commit()
    for job_id in job_ids:
        job = db.session.get(MarketplaceSyncJob, job_id)
        if job is not None:
            _process_marketplace_sync_job(job)
    serialized_jobs = []
    for job_id in job_ids:
        job = db.session.get(MarketplaceSyncJob, job_id)
        if job is not None:
            serialized_jobs.append(job.to_dict())
    return jsonify({
        "retry_scheduled": len(job_ids),
        "jobs": serialized_jobs,
    })


def _handle_lead_payment_intent_event(event_type, intent):
    payment_intent_id = _payment_intent_value(intent, "id")
    if not payment_intent_id:
        logger.error("Webhook PaymentIntent sans identifiant.")
        return False

    metadata = _payment_intent_value(intent, "metadata", {}) or {}
    attempt = LeadPaymentAttempt.query.filter_by(
        stripe_payment_intent_id=payment_intent_id,
    ).first()
    if not attempt:
        attempt_id = metadata.get("attempt_id")
        try:
            attempt_id = int(attempt_id)
        except (TypeError, ValueError):
            attempt_id = None
        if attempt_id:
            attempt = db.session.get(LeadPaymentAttempt, attempt_id)
            if (
                attempt
                and attempt.stripe_payment_intent_id is None
                and str(metadata.get("lead_id", "")) == str(attempt.lead_id)
                and str(metadata.get("artisan_id", "")) == str(attempt.artisan_id)
                and str(metadata.get("purchase_type", "")) == "lead_purchase"
            ):
                attempt.stripe_payment_intent_id = payment_intent_id
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    attempt = LeadPaymentAttempt.query.filter_by(
                        stripe_payment_intent_id=payment_intent_id,
                    ).first()
                except Exception:
                    db.session.rollback()
                    logger.exception(
                        "Impossible de rattacher le PaymentIntent %s à sa tentative",
                        payment_intent_id,
                    )
                    return False

    if not attempt:
        if (
            event_type == "payment_intent.succeeded"
            and metadata.get("purchase_type") == "lead_purchase"
        ):
            return _refund_lead_payment(
                None,
                payment_intent_id,
                "unmatched_payment_intent",
            )
        return True

    if not _intent_matches_attempt(intent, attempt):
        if event_type == "payment_intent.succeeded":
            return _refund_lead_payment(
                attempt,
                payment_intent_id,
                "payment_intent_mismatch",
            )
        logger.error(
            "Webhook PaymentIntent incohérent pour la tentative %s",
            attempt.id,
        )
        return True

    if event_type != "payment_intent.succeeded":
        if attempt.status in {
            "succeeded",
            "awaiting_webhook",
            "refund_pending",
            "refunded",
            "canceled",
        }:
            return True
        status = _payment_intent_value(intent, "status", "")
        if event_type == "payment_intent.payment_failed":
            attempt.status = "requires_payment_method"
            error = _payment_intent_value(intent, "last_payment_error", {}) or {}
            attempt.failure_code = str(error.get("code") or "payment_failed")[:100]
        elif event_type == "payment_intent.canceled" and status == "canceled":
            attempt.status = "canceled"
            _clear_lead_payment_lock(attempt)
        elif event_type == "payment_intent.processing" and status == "processing":
            attempt.status = "processing"
        else:
            return True
        db.session.commit()
        return True

    if attempt.status in {"refunded", "refund_pending"}:
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            attempt.failure_code or "payment_requires_refund",
        )

    if (
        _payment_intent_value(intent, "status") != "succeeded"
        or _payment_intent_value(intent, "amount_received")
        != attempt.amount_cents
    ):
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            "payment_status_or_amount_mismatch",
        )

    lead = db.session.get(Lead, attempt.lead_id)
    artisan = db.session.get(Artisan, attempt.artisan_id)
    if not lead or not artisan or artisan.role != "artisan" or not artisan.confirmed:
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            "lead_or_artisan_unavailable",
        )
    if (
        lead.demande_type not in {"generale", "directe"}
        or (
            lead.demande_type == "directe"
            and lead.direct_artisan_id != attempt.artisan_id
        )
    ):
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            "lead_target_mismatch",
        )

    # RGPD backstop : même si une réservation a été créée avant durcissement
    # (ou par une anomalie), un paiement abouti sur un lead dont l'autorisation
    # de transmission des coordonnées est absente est REMBOURSÉ et le lead
    # n'est pas attribué. L'achat ne vaut jamais autorisation de la personne.
    if not getattr(lead, "consentement_coordonnees", False):
        logger.warning(
            "Paiement %s remboursé : lead %s sans autorisation de transmission "
            "des coordonnées.",
            payment_intent_id, attempt.lead_id,
        )
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            "lead_transmission_not_authorized",
        )

    if (
        lead.statut == "acheté"
        and lead.artisan_id == attempt.artisan_id
        and lead.stripe_payment_id == payment_intent_id
    ):
        attempt.status = "succeeded"
        db.session.commit()
        # Lot E : réjeu du webhook (même event id) — synchro Laz idempotente
        # grâce à Idempotency-Key marketplace-lead-{lead.id}.
        try:
            _sync_lead_to_laz(lead, artisan)
        except Exception:
            logger.exception("Erreur inattendue lors de la synchro Laz lead=%s.", lead.id)
        return True

    result = Lead.query.filter(
        Lead.id == attempt.lead_id,
        Lead.statut == "disponible",
        Lead.artisan_id.is_(None),
        Lead.stripe_payment_id.is_(None),
        Lead.purchase_pending_artisan_id == attempt.artisan_id,
        Lead.purchase_pending_request_key == attempt.request_key,
        or_(
            Lead.demande_type == "generale",
            and_(
                Lead.demande_type == "directe",
                Lead.direct_artisan_id == attempt.artisan_id,
            ),
        ),
    ).update(
        {
            "statut": "acheté",
            "artisan_id": attempt.artisan_id,
            "stripe_payment_id": payment_intent_id,
            "purchased_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "purchase_pending_artisan_id": None,
            "purchase_pending_request_key": None,
            "purchase_pending_expires_at": None,
        },
        synchronize_session=False,
    )
    if result != 1:
        db.session.rollback()
        return _refund_lead_payment(
            attempt,
            payment_intent_id,
            "lead_already_purchased_or_not_reserved",
        )

    attempt.status = "succeeded"
    attempt.failure_code = None
    db.session.commit()

    lead = db.session.get(Lead, attempt.lead_id)
    artisan = db.session.get(Artisan, attempt.artisan_id)
    try:
        log_lead_access(artisan.id, lead.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception(
            "Achat attribué, mais journal d'accès non enregistré lead=%s artisan=%s",
            lead.id,
            artisan.id,
        )

    # Envoyer notification d'achat via le nouveau système (évite les doublons)
    send_notification_to_artisan(
        artisan, 
        'lead_purchased', 
        lead,
        event_id=payment_intent_id  # Utiliser le PaymentIntent ID comme event_id pour éviter les doublons
    )

    # Lot E : synchro Marketplace→Laz après attribution confirmed.
    # Non bloquante : toute erreur est journalisée, jamais le paiement.
    try:
        _sync_lead_to_laz(lead, artisan)
    except Exception:
        logger.exception("Erreur inattendue lors de la synchro Laz lead=%s.", lead.id)

    return True


def _handle_lead_refund_event(charge):
    payment_intent = _payment_intent_value(charge, "payment_intent")
    payment_intent_id = (
        payment_intent
        if isinstance(payment_intent, str)
        else _payment_intent_value(payment_intent, "id")
    )
    if not payment_intent_id:
        return True
    attempt = LeadPaymentAttempt.query.filter_by(
        stripe_payment_intent_id=payment_intent_id,
    ).first()
    if not attempt or attempt.status not in {"refund_pending", "refunded"}:
        return True
    amount_refunded = _payment_intent_value(charge, "amount_refunded", 0) or 0
    attempt.status = (
        "refunded"
        if amount_refunded >= attempt.amount_cents
        else "refund_pending"
    )
    if attempt.status == "refunded":
        _clear_lead_payment_lock(attempt)
    db.session.commit()
    return True


def _stripe_ts_to_datetime(value):
    """Convertit un timestamp Unix Stripe en datetime UTC naive (ou None)."""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _sync_pro_subscription_periods(pro_subscription, stripe_object):
    """Synchronise current_period_start/end d'un abonnement Stripe.

    Ne met à jour que les champs présents dans l'objet Stripe ; les
    valeurs absentes sont ignorées (les événements de test notamment).
    """
    if pro_subscription is None or not isinstance(stripe_object, dict):
        return
    period_start = _stripe_ts_to_datetime(stripe_object.get("current_period_start"))
    period_end = _stripe_ts_to_datetime(stripe_object.get("current_period_end"))
    if period_start is not None:
        pro_subscription.current_period_start = period_start
    if period_end is not None:
        pro_subscription.current_period_end = period_end


def _subscription_price_id(stripe_object):
    items = stripe_object.get("items") or {}
    rows = items.get("data") or []
    price_ids = set()
    for row in rows:
        price = row.get("price") or {}
        price_id = price if isinstance(price, str) else price.get("id")
        if price_id:
            price_ids.add(str(price_id))
    return (
        next(iter(price_ids)) if len(price_ids) == 1 else None,
        bool(rows),
    )


def _sync_commercial_entitlement_rights(pro_subscription, status, event_id, stripe_object=None):
    """Keep the plan subscription and its single effective right in sync."""
    plan_code = pro_subscription.plan_code or "pro_independant"
    price_id, has_price_rows = _subscription_price_id(stripe_object or {})
    if has_price_rows and not price_id:
        pro_subscription.status = "suspended"
        for entitlement in Entitlement.query.filter_by(
            artisan_id=pro_subscription.artisan_id
        ).all():
            if entitlement.stripe_subscription_id == pro_subscription.stripe_subscription_id:
                entitlement.status = "suspended"
        return
    if price_id:
        plan_code = plan_code_for_price_id(price_id, fallback=plan_code)
        if plan_code is None:
            pro_subscription.status = "suspended"
            for entitlement in Entitlement.query.filter_by(
                artisan_id=pro_subscription.artisan_id
            ).all():
                if entitlement.stripe_subscription_id == pro_subscription.stripe_subscription_id:
                    entitlement.status = "suspended"
            return
        pro_subscription.plan_code = plan_code

    definition = catalogue_by_code().get(plan_code)
    if definition is None:
        pro_subscription.status = "suspended"
        for entitlement in Entitlement.query.filter_by(
            artisan_id=pro_subscription.artisan_id
        ).all():
            if entitlement.stripe_subscription_id == pro_subscription.stripe_subscription_id:
                entitlement.status = "suspended"
        return

    common = {
        "period_start": pro_subscription.current_period_start,
        "period_end": pro_subscription.current_period_end,
        "stripe_subscription_id": pro_subscription.stripe_subscription_id,
        "cancel_at_period_end": pro_subscription.cancel_at_period_end,
        "stripe_event_id": event_id,
    }
    if definition["includes_pro"]:
        upsert_pro_entitlement(
            pro_subscription.artisan_id,
            status=status,
            plan_code=plan_code,
            **common,
        )
        laz_entitlement = Entitlement.query.filter_by(
            artisan_id=pro_subscription.artisan_id,
            right="laz",
        ).first()
        if (
            laz_entitlement
            and laz_entitlement.stripe_subscription_id
            == pro_subscription.stripe_subscription_id
        ):
            upsert_laz_entitlement(
                pro_subscription.artisan_id,
                status="canceled",
                plan_code=laz_entitlement.plan_source,
                period_start=laz_entitlement.current_period_start,
                period_end=laz_entitlement.current_period_end,
                stripe_subscription_id=pro_subscription.stripe_subscription_id,
                stripe_event_id=event_id,
            )
    elif definition["includes_laz"]:
        pro_entitlement = Entitlement.query.filter_by(
            artisan_id=pro_subscription.artisan_id,
            right="pro",
        ).first()
        if (
            pro_entitlement
            and pro_entitlement.stripe_subscription_id
            == pro_subscription.stripe_subscription_id
        ):
            upsert_pro_entitlement(
                pro_subscription.artisan_id,
                status="canceled",
                plan_code=pro_entitlement.plan_source,
                period_start=pro_entitlement.current_period_start,
                period_end=pro_entitlement.current_period_end,
                stripe_subscription_id=pro_subscription.stripe_subscription_id,
                stripe_event_id=event_id,
            )
        upsert_laz_entitlement(
            pro_subscription.artisan_id,
            status=status,
            plan_code=plan_code,
            **common,
        )


def _sync_commercial_entitlement(pro_subscription, status, event_id, stripe_object=None):
    _sync_commercial_entitlement_rights(pro_subscription, status, event_id, stripe_object)
    from company_ecosystem_routes import sync_subscription_team_for_artisan
    sync_subscription_team_for_artisan(
        artisan_id=pro_subscription.artisan_id,
        stripe_subscription_id=pro_subscription.stripe_subscription_id,
        plan_code=pro_subscription.plan_code,
        status=pro_subscription.status,
        period_end=pro_subscription.current_period_end,
    )

def _ack_stripe_event(event_id, event_type):
    """Accuse réception d'un webhook Stripe en enregistrant son idempotence.

    L'event id n'est enregistré qu'APRÈS un traitement réussi : en cas
    d'erreur (500), Stripe peut renvoyer l'événement et il sera retraité.
    Silencieux si l'enregistrement échoue (les handlers ont leurs propres
    mécanismes d'idempotence).
    """
    if event_id:
        try:
            db.session.add(StripeProcessedEvent(
                event_id=event_id,
                event_type=event_type,
            ))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning(
                "Impossible d'enregistrer l'idempotence du webhook %s : %s",
                event_id, exc,
            )
    return jsonify({"received": True})


@app.route("/api/webhook/stripe", methods=["POST"])
def stripe_webhook():
    payload = request.data
    signature = request.headers.get("Stripe-Signature", "")
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

    # Sécurité : ne jamais accepter un webhook Stripe sans secret de signature,
    # quel que soit FLASK_ENV (Render ne définit pas toujours cette variable).
    if not webhook_secret:
        logger.critical(
            "STRIPE_WEBHOOK_SECRET manquant : webhook Stripe refusé par sécurité."
        )
        return jsonify({"error": "Configuration webhook Stripe indisponible."}), 500

    try:
        if not signature:
            logger.warning("Webhook Stripe reçu sans en-tête Stripe-Signature.")
            return jsonify({"error": "Signature Stripe manquante."}), 400
        event = stripe.Webhook.construct_event(payload, signature, webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError) as exc:
        logger.warning("Signature ou payload webhook Stripe invalide : %s", exc)
        return jsonify({"error": "Webhook Stripe invalide."}), 400
    except Exception:
        logger.exception("Erreur inattendue lors de la validation du webhook Stripe.")
        return jsonify({"error": "Impossible de valider le webhook Stripe."}), 400

    event_type = event["type"]
    obj = event["data"]["object"]
    event_id = str(event.get("id") or "").strip()

    # Idempotence : un événement Stripe déjà traité avec succès est refusé
    # sans nouveau traitement (évite les doubles activations / notifications).
    # Les événements sans id (payloads synthétiques de test) passent.
    if event_id:
        try:
            already_processed = db.session.get(StripeProcessedEvent, event_id)
        except Exception:
            db.session.rollback()
            already_processed = None
        if already_processed is not None:
            logger.info(
                "Webhook Stripe dupliqué ignoré (%s, type=%s).",
                event_id, event_type,
            )
            return jsonify({"received": True, "duplicate": True}), 200

    try:
        if event_type in {
            "payment_intent.succeeded",
            "payment_intent.payment_failed",
            "payment_intent.canceled",
            "payment_intent.processing",
        }:
            if not _handle_lead_payment_intent_event(event_type, obj):
                return jsonify({"error": "Le traitement du paiement doit être réessayé."}), 500

        elif event_type == "charge.refunded":
            _handle_lead_refund_event(obj)

        elif event_type == "checkout.session.completed":
            session = obj
            metadata = session.get("metadata", {})

            # ─── Cas A : Souscription aux modules BâtiSwift AI ─────────
            # Toute session explicitement marquée ai_module reste dans cette
            # branche, même si ses métadonnées sont incomplètes : elle ne doit
            # jamais être interprétée comme un abonnement marketplace.
            if metadata.get("type") in ("batiswift_pro", "ecosystem_subscription"):
                if session.get("mode") != "subscription":
                    return _ack_stripe_event(event_id, event_type)
                try:
                    artisan_id = int(metadata.get("artisan_id") or session.get("client_reference_id"))
                except (TypeError, ValueError):
                    return _ack_stripe_event(event_id, event_type)
                checkout_id = session.get("id")
                subscription = ProSubscription.query.filter_by(
                    artisan_id=artisan_id,
                    stripe_checkout_session_id=checkout_id,
                ).with_for_update().first()
                if not subscription:
                    logger.error("Unknown Pro checkout session %s", checkout_id)
                    return jsonify({"error": "Unknown subscription session."}), 500
                stripe_subscription_id = session.get("subscription")
                if subscription.status != "checkout_pending":
                    if subscription.stripe_subscription_id != stripe_subscription_id:
                        logger.warning("Ignoring stale Pro checkout webhook %s", checkout_id)
                    return _ack_stripe_event(event_id, event_type)
                subscription.stripe_subscription_id = stripe_subscription_id
                subscription.stripe_customer_id = session.get("customer")
                if session.get("payment_status") in ("paid", "no_payment_required"):
                    subscription.status = "active"
                # Synchronisation des périodes de facturation depuis
                # l'objet Subscription Stripe (requête serveur-à-serveur,
                # désactivée en mode test pour rester hermétique).
                stripe_sub = None
                if stripe_subscription_id and not IS_TEST_MODE and stripe.api_key:
                    try:
                        stripe_sub = stripe.Subscription.retrieve(stripe_subscription_id)
                        _sync_pro_subscription_periods(subscription, stripe_sub)
                    except Exception as exc:
                        logger.warning(
                            "Impossible de synchroniser les périodes de "
                            "l'abonnement %s : %s",
                            stripe_subscription_id, exc,
                        )
                # Une seule écriture des droits : le registre central alimente
                # l'entitlement Pro dès que le paiement est confirmé.
                if subscription.status == "active":
                    _sync_commercial_entitlement(
                        subscription,
                        "active",
                        event_id,
                        stripe_sub,
                    )
                db.session.commit()
                return _ack_stripe_event(event_id, event_type)

            if metadata.get("type") == "ai_module":
                artisan_id = (
                    metadata.get("artisan_id")
                    or session.get("client_reference_id")
                )

                # Format multi (module_ids JSON) ou legacy (module_id)
                module_ids = []
                raw_ids = metadata.get("module_ids")
                if raw_ids:
                    try:
                        parsed = json.loads(raw_ids)
                        if isinstance(parsed, list):
                            module_ids = [str(m) for m in parsed if m]
                    except (json.JSONDecodeError, TypeError):
                        logger.warning(
                            "metadata.module_ids illisible (session=%s) : %r",
                            session.get("id"), raw_ids,
                        )
                if not module_ids and metadata.get("module_id"):
                    module_ids = [metadata["module_id"]]

                allowed_modules = {
                    "qualification", "chantier", "achats",
                    "travaux_sup", "coordination",
                }
                module_ids = [m for m in module_ids if m in allowed_modules]

                if not module_ids or not artisan_id:
                    logger.error(
                        "Session Checkout ai_module malformée "
                        "(session=%s, module_ids=%r, artisan_id_present=%s).",
                        session.get("id"), module_ids, bool(artisan_id),
                    )
                    # Accuser réception pour éviter une boucle de retries,
                    # mais ne rien activer et surtout ne pas tomber dans le
                    # traitement des abonnements marketplace ci-dessous.
                    return _ack_stripe_event(event_id, event_type)

                # Une session « terminée » n'est pas forcément payée : on
                # n'active les modules que si Stripe confirme l'encaissement.
                if session.get("payment_status") not in (
                    "paid", "no_payment_required"
                ):
                    logger.warning(
                        "Session Checkout ai_module %s terminée sans "
                        "paiement confirmé (payment_status=%r) : "
                        "activation différée.",
                        session.get("id"), session.get("payment_status"),
                    )
                    return _ack_stripe_event(event_id, event_type)

                try:
                    artisan_id_int = int(artisan_id)
                    # Périodes de facturation depuis l'abonnement Stripe
                    # (requête serveur-à-serveur, désactivée en mode test
                    # pour rester hermétique).
                    stripe_subscription_id = session.get("subscription")
                    period_start = None
                    period_end = None
                    if stripe_subscription_id and not IS_TEST_MODE and stripe.api_key:
                        try:
                            stripe_sub = stripe.Subscription.retrieve(
                                stripe_subscription_id
                            )
                            period_start = _stripe_ts_to_datetime(
                                stripe_sub.get("current_period_start")
                            )
                            period_end = _stripe_ts_to_datetime(
                                stripe_sub.get("current_period_end")
                            )
                        except Exception as exc:
                            logger.warning(
                                "Impossible de synchroniser les périodes de "
                                "l'abonnement IA %s : %s",
                                stripe_subscription_id, exc,
                            )
                    activated = []
                    for module_id in module_ids:
                        sub = ArtisanAISubscription.query.filter_by(
                            artisan_id=artisan_id_int,
                            module_id=module_id,
                        ).first()
                        if not sub:
                            sub = ArtisanAISubscription(
                                artisan_id=artisan_id_int,
                                module_id=module_id,
                            )
                            db.session.add(sub)
                        sub.status = "active"
                        sub.stripe_subscription_id = session.get("subscription")
                        sub.stripe_customer_id = session.get("customer")
                        sub.date_debut = datetime.utcnow()
                        # Réabonnement après résiliation : sans cette remise à
                        # zéro, l'ancienne date_fin (passée) bloquait l'accès
                        # malgré status='active'.
                        sub.date_fin = None
                        sub.auto_renew = True
                        activated.append(module_id)
                        # Écriture miroir dans le registre central : le droit
                        # ai_module:<name> décide désormais de l'accès.
                        upsert_ai_module_entitlement(
                            artisan_id_int,
                            module_id,
                            status="active",
                            period_start=period_start or sub.date_debut,
                            period_end=period_end,
                            stripe_subscription_id=stripe_subscription_id,
                            stripe_event_id=event_id,
                        )
                    db.session.commit()
                    logger.info(
                        "Modules IA activés avec succès : %s (artisan_id=%s)",
                        activated, artisan_id_int,
                    )
                except Exception as exc:
                    db.session.rollback()
                    logger.exception(
                        "Erreur enregistrement souscriptions IA artisan=%s: %s",
                        artisan_id, exc,
                    )
                    return jsonify({
                        "error": "Erreur lors de l'activation des modules IA."
                    }), 500

                return _ack_stripe_event(event_id, event_type)

            # Les sessions Checkout sans type reconnu (offre legacy retiree du
            # catalogue de lancement) sont accusees sans effet : elles ne
            # creent aucun droit et ne modifient aucun champ legacy.

        elif event_type in ("customer.subscription.deleted", "customer.subscription.paused"):
            subscription = obj
            sub_id = subscription.get("id")

            pro_subscription = ProSubscription.query.filter_by(
                stripe_subscription_id=sub_id
            ).first() if sub_id else None
            if pro_subscription:
                mapped_status = (
                    "suspended"
                    if event_type == "customer.subscription.paused"
                    else "canceled"
                )
                pro_subscription.status = mapped_status
                pro_subscription.cancel_at_period_end = bool(subscription.get("cancel_at_period_end"))
                _sync_pro_subscription_periods(pro_subscription, subscription)
                _sync_commercial_entitlement(
                    pro_subscription,
                    mapped_status,
                    event_id,
                    subscription,
                )
                db.session.commit()
                return _ack_stripe_event(event_id, event_type)

            # 1. Vérification si abonnement de modules IA.
            #    Un abonnement multi-lignes Stripe partage le même
            #    stripe_subscription_id : on doit donc mettre à jour
            #    TOUTES les lignes correspondantes, pas seulement la
            #    première (bug latent corrigé ici).
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                for ai_sub in ai_subs:
                    ai_sub.status = "canceled"
                    if not ai_sub.date_fin:
                        ai_sub.date_fin = datetime.utcnow()
                    # Révocation miroir dans le registre central.
                    upsert_ai_module_entitlement(
                        ai_sub.artisan_id,
                        ai_sub.module_id,
                        status="canceled",
                        period_end=ai_sub.date_fin,
                        stripe_subscription_id=sub_id,
                        stripe_event_id=event_id,
                    )
                db.session.commit()
                logger.info(
                    "Modules IA résiliés : %s (artisan_id=%s)",
                    [s.module_id for s in ai_subs],
                    ai_subs[0].artisan_id,
                )
                return _ack_stripe_event(event_id, event_type)

            # Abonnement IA introuvable en base : ne surtout pas rétrograder
            # le plan marketplace.
            if (subscription.get("metadata") or {}).get("type") == "ai_module":
                logger.warning(
                    "Abonnement IA %s supprimé côté Stripe mais absent de la base.",
                    sub_id,
                )
                return _ack_stripe_event(event_id, event_type)

            # Abonnement sans ProSubscription ni ArtisanAISubscription
            # correspondant : « unknown subscription », accuse sans effet.
            # Les champs legacy Artisan ne sont ni lus ni modifies : ils ne
            # donnent aucun droit (registre central = unique reference).

        elif event_type == "customer.subscription.updated":
            sub_id = obj.get("id")
            pro_subscription = ProSubscription.query.filter_by(
                stripe_subscription_id=sub_id
            ).first() if sub_id else None
            if pro_subscription:
                status_map = {
                    "active": "active", "trialing": "active",
                    "past_due": "past_due", "unpaid": "past_due",
                    "canceled": "canceled", "incomplete_expired": "canceled",
                    "incomplete": "checkout_pending", "paused": "suspended",
                }
                mapped = status_map.get(obj.get("status"))
                if mapped:
                    pro_subscription.status = mapped
                    pro_subscription.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
                    _sync_pro_subscription_periods(pro_subscription, obj)
                    _sync_commercial_entitlement(
                        pro_subscription, mapped, event_id, obj
                    )
                    db.session.commit()
                return _ack_stripe_event(event_id, event_type)
            # Un abonnement multi-lignes partage le même sub_id :
            # on synchronise toutes les lignes IA associées.
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                status_map = {
                    "active": "active", "trialing": "active",
                    "past_due": "past_due", "unpaid": "unpaid",
                    "canceled": "canceled", "incomplete_expired": "canceled",
                }
                new_status = status_map.get(obj.get("status"))
                if new_status:
                    period_start = _stripe_ts_to_datetime(
                        obj.get("current_period_start")
                    )
                    period_end = _stripe_ts_to_datetime(
                        obj.get("current_period_end")
                    )
                    for ai_sub in ai_subs:
                        ai_sub.status = new_status
                        if new_status == "active":
                            ai_sub.date_fin = None
                        elif new_status == "canceled" and not ai_sub.date_fin:
                            ai_sub.date_fin = datetime.utcnow()
                        ai_sub.auto_renew = not bool(obj.get("cancel_at_period_end"))
                        # Synchronisation miroir dans le registre central.
                        upsert_ai_module_entitlement(
                            ai_sub.artisan_id,
                            ai_sub.module_id,
                            status=new_status,
                            period_start=period_start,
                            period_end=period_end,
                            stripe_subscription_id=sub_id,
                            cancel_at_period_end=bool(
                                obj.get("cancel_at_period_end")
                            ),
                            stripe_event_id=event_id,
                        )
                    db.session.commit()
                    logger.info(
                        "Abonnement IA multi-modules synchronisé "
                        "(stripe=%s, artisan_id=%s, modules=%s)",
                        obj.get("status"),
                        ai_subs[0].artisan_id,
                        [s.module_id for s in ai_subs],
                    )
            # Abonnement sans ProSubscription ni ArtisanAISubscription
            # correspondant : « unknown subscription », accuse sans effet.
            # Les champs legacy Artisan ne sont ni lus ni modifies.

        elif event_type == "invoice.payment_failed":
            invoice = obj
            sub_id = invoice.get("subscription")

            pro_subscription = ProSubscription.query.filter_by(
                stripe_subscription_id=sub_id
            ).first() if sub_id else None
            if pro_subscription:
                pro_subscription.status = "past_due"
                _sync_commercial_entitlement(
                    pro_subscription, "past_due", event_id
                )
                db.session.commit()
                return _ack_stripe_event(event_id, event_type)

            # Multi-lignes IA : on passe toutes les lignes en past_due.
            ai_subs = (
                ArtisanAISubscription.query
                .filter_by(stripe_subscription_id=sub_id)
                .all()
                if sub_id else []
            )
            if ai_subs:
                for ai_sub in ai_subs:
                    ai_sub.status = "past_due"
                    # Synchronisation miroir dans le registre central.
                    upsert_ai_module_entitlement(
                        ai_sub.artisan_id,
                        ai_sub.module_id,
                        status="past_due",
                        stripe_subscription_id=sub_id,
                        stripe_event_id=event_id,
                    )
                db.session.commit()
                logger.warning(
                    "Paiement échoué sur %d module(s) IA (sub=%s)",
                    len(ai_subs), sub_id,
                )
                return _ack_stripe_event(event_id, event_type)

            # Abonnement sans ProSubscription ni ArtisanAISubscription
            # correspondant : « unknown subscription », accuse sans effet.
            # Les champs legacy Artisan ne sont ni lus ni modifies.

        elif event_type == "invoice.payment_succeeded":
            invoice = obj
            sub_id = invoice.get("subscription")
            if sub_id:
                pro_subscription = ProSubscription.query.filter_by(
                    stripe_subscription_id=sub_id
                ).first()
                if pro_subscription:
                    pro_subscription.status = "active"
                    _sync_commercial_entitlement(
                        pro_subscription, "active", event_id
                    )
                    db.session.commit()
                    return _ack_stripe_event(event_id, event_type)
                # Multi-lignes IA : on remet toutes les lignes en active.
                ai_subs = ArtisanAISubscription.query.filter_by(
                    stripe_subscription_id=sub_id
                ).all()
                for ai_sub in ai_subs:
                    ai_sub.status = "active"
                    ai_sub.date_fin = None
                    # Réactivation miroir dans le registre central.
                    upsert_ai_module_entitlement(
                        ai_sub.artisan_id,
                        ai_sub.module_id,
                        status="active",
                        stripe_subscription_id=sub_id,
                        stripe_event_id=event_id,
                    )
                if ai_subs:
                    db.session.commit()
                    logger.info(
                        "Renouvellement réussi sur %d module(s) IA "
                        "(sub=%s, artisan_id=%s)",
                        len(ai_subs), sub_id, ai_subs[0].artisan_id,
                    )
            # Abonnement sans ProSubscription ni ArtisanAISubscription
            # correspondant : « unknown subscription », accuse sans effet.
            # Les champs legacy Artisan ne sont ni lus ni modifies.

    except Exception as exc:
        db.session.rollback()
        logger.exception("Erreur traitement webhook Stripe %s: %s", event_type, exc)
        return jsonify({"error": "Erreur interne webhook."}), 500

    return _ack_stripe_event(event_id, event_type)

# ============================================================
# INFOBIP WEBHOOK
# ============================================================
@app.route("/api/webhook/infobip", methods=["POST"])
def infobip_webhook():
    data = request.get_json(silent=True) or {}
    results = data.get("results", [])

    try:
        for result in results:
            from_num = result.get("from", "")
            text = result.get("message", {}).get("text", "")
            if not from_num or not text:
                continue

            response_data, status_code = _process_client_request({
                "description": text,
                "telephone": from_num,
            })
            response_json = response_data.get_json() or {}
            ai_response = response_json.get("response", "Votre demande a été reçue.")
            send_whatsapp(from_num, ai_response)
    except Exception as exc:
        logger.exception("Infobip webhook error: %s", exc)

    return jsonify({"status": "ok"})

# ============================================================
# APPELS MANQUÉS — AGENT DE RÉPONSE AUTOMATIQUE (RÉSERVÉ PRO)
# ============================================================
MISSED_CALL_KEYWORDS = ("MISS", "NO_ANSWER", "NOANSWER", "UNANSWERED", "CANCEL")


@app.route("/api/webhook/infobip/missed-call", methods=["POST"])
def infobip_missed_call_webhook():
    data = request.get_json(silent=True) or {}
    events = data.get("results") or data.get("calls") or [data]

    for event in events:
        if not isinstance(event, dict):
            continue

        caller = event.get("from") or event.get("callerNumber") or event.get("caller")
        callee = event.get("to") or event.get("calledNumber") or event.get("callee")
        status = str(
            event.get("state") or event.get("status") or event.get("callStatus") or ""
        ).upper()

        if not caller or not callee:
            continue
        if status and not any(keyword in status for keyword in MISSED_CALL_KEYWORDS):
            continue

        callee_digits = "".join(ch for ch in str(callee) if ch.isdigit())
        artisan = Artisan.query.filter_by(telephone=callee).first()
        if not artisan and callee_digits:
            artisan = Artisan.query.filter(Artisan.telephone.like(f"%{callee_digits[-9:]}")).first()

        if not artisan:
            logger.info("Appel manqué reçu pour un numéro non reconnu: %s", callee)
            continue
        if not get_effective_rights(artisan.id).get("pro_active"):
            logger.info("Appel manqué pour %s ignoré (pas abonné Pro).", artisan.email)
            continue

        try:
            message = (
                f"Bonjour, vous avez essayé de joindre {artisan.nom_entreprise or artisan.nom} via BâtiSwift. "
                "Pouvez-vous nous décrire vos travaux et votre ville ? Nous revenons vers vous immédiatement."
            )
            if not send_whatsapp(caller, message):
                send_sms(caller, message)
            logger.info("Agent appel manqué déclenché pour artisan %s, appelant %s", artisan.id, caller)
        except Exception as exc:
            logger.exception("Erreur agent appel manqué (artisan %s): %s", artisan.id, exc)

    return jsonify({"status": "ok"})

# ============================================================
# DEEPL — PRO
# ============================================================
@app.route("/api/translate", methods=["POST"])
@require_pro
def translate():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    target_lang = str(data.get("target_lang", "FR")).upper()
    source_lang = data.get("source_lang")
    if not text:
        return jsonify({"error": "Texte requis"}), 400

    return jsonify({"translated_text": translate_text(text, target_lang, source_lang)})

# ============================================================
# ADMIN — PROTECTION PAR TOKEN SECRET
# ============================================================
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "")


def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not ADMIN_SECRET:
            logger.error("ADMIN_SECRET non configuré : route admin bloquée.")
            return jsonify({"error": "Administration non configurée."}), 503

        provided = request.headers.get("X-Admin-Secret", "")
        if not secrets.compare_digest(provided, ADMIN_SECRET):
            return jsonify({"error": "Accès administrateur refusé."}), 403
        return f(*args, **kwargs)
    return decorated


@app.route("/api/admin/leads", methods=["GET"])
@require_admin
def admin_leads():
    leads = Lead.query.order_by(Lead.date_creation.desc()).all()
    return jsonify([lead.to_dict(include_contact=True) for lead in leads])


@app.route("/api/admin/artisans", methods=["GET"])
@require_admin
def admin_artisans():
    return jsonify([artisan.to_dict(private=True) for artisan in Artisan.query.all()])


@app.route("/api/admin/stats", methods=["GET"])
@require_admin
def admin_stats():
    return jsonify({
        "total_artisans": Artisan.query.filter_by(role="artisan").count(),
        "total_leads": Lead.query.count(),
        "leads_disponibles": Lead.query.filter_by(statut="disponible").count(),
        "leads_vendus": Lead.query.filter_by(statut="acheté").count(),
    })


def _safe_int_env(key, default):
    val = os.environ.get(key, "").strip()
    return int(val) if val.isdigit() else default

ARTISAN_LIMIT = _safe_int_env("ARTISAN_LIMIT", 500)
DB_SIZE_LIMIT_MB = _safe_int_env("DB_SIZE_LIMIT_MB", 1024)
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")


def get_database_size_mb():
    """Taille réelle de la base PostgreSQL, indépendamment du plan Render."""
    try:
        result = db.session.execute(db.text("SELECT pg_database_size(current_database())")).scalar()
        return round(result / (1024 * 1024), 2) if result else None
    except Exception as exc:
        logger.info("Taille DB non disponible (probablement SQLite en local): %s", exc)
        return None


def get_render_service_info():
    """Best-effort : infos sur le service Render."""
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"configured": False}
    try:
        response = requests.get(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}",
            headers={"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"},
            timeout=8,
        )
        response.raise_for_status()
        data = response.json()
        return {
            "configured": True,
            "plan": data.get("serviceDetails", {}).get("plan") or data.get("plan"),
            "status": data.get("suspended") or data.get("status") or "unknown",
        }
    except Exception as exc:
        logger.warning("Impossible de récupérer les infos Render: %s", exc)
        return {"configured": True, "error": "Requête API Render échouée."}


# ============================================================
# ADMIN — STRIPE FINANCE (performances BâtiSwift)
# ============================================================

# ============================================================
# ADMIN — MÉTRIQUES MARKETPLACE (BâtiAdmin)
# ============================================================
MARKETPLACE_TIERS = {
    "depannage": {"label": "Dépannage & petite réparation", "price_eur": 5},
    "intermediaire": {"label": "Intervention intermédiaire", "price_eur": 10},
    "projet_moyen": {"label": "Projet moyen / lot unique", "price_eur": 30},
    "gros_projet": {"label": "Gros projet / rénovation complète", "price_eur": 50},
}


@app.route("/api/admin/ai/usage", methods=["GET"])
@require_admin
def admin_ai_usage():
    period_days = 30
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=period_days)
    provider_rows = (
        db.session.query(
            AIUsageEvent.provider,
            AIUsageEvent.model,
            func.count(AIUsageEvent.id).label("calls"),
            func.sum(case((AIUsageEvent.status == "succeeded", 1), else_=0)).label("successful_calls"),
            func.sum(case((AIUsageEvent.status == "failed", 1), else_=0)).label("failed_calls"),
            func.sum(AIUsageEvent.input_tokens).label("input_tokens"),
            func.sum(AIUsageEvent.output_tokens).label("output_tokens"),
            func.sum(AIUsageEvent.total_tokens).label("total_tokens"),
            func.max(AIUsageEvent.created_at).label("last_call_at"),
        )
        .filter(AIUsageEvent.created_at >= since)
        .group_by(AIUsageEvent.provider, AIUsageEvent.model)
        .all()
    )
    task_rows = (
        db.session.query(
            AIUsageEvent.task,
            func.count(AIUsageEvent.id).label("calls"),
            func.sum(AIUsageEvent.total_tokens).label("total_tokens"),
            func.count(AIUsageEvent.total_tokens).label("token_measurements"),
            func.sum(case((AIUsageEvent.status == "failed", 1), else_=0)).label("failed_calls"),
        )
        .filter(AIUsageEvent.created_at >= since)
        .group_by(AIUsageEvent.task)
        .order_by(func.count(AIUsageEvent.id).desc())
        .limit(20)
        .all()
    )
    configured_providers = provider_configurations()
    selected_providers = selected_provider_names()
    providers = {}
    for row in provider_rows:
        item = providers.setdefault(row.provider, {
            "configured": configured_providers.get(row.provider, {}).get("configured", False),
            "models": [],
            "calls": 0,
            "successful_calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "tokens_measured": True,
            "last_call_at": None,
        })
        item["models"].append({
            "model": row.model,
            "calls": row.calls,
            "input_tokens": row.input_tokens if not row.failed_calls else None,
            "output_tokens": row.output_tokens if not row.failed_calls else None,
            "total_tokens": row.total_tokens if not row.failed_calls else None,
        })
        item["calls"] += row.calls
        item["successful_calls"] += row.successful_calls
        item["failed_calls"] += row.failed_calls
        if row.failed_calls:
            item["tokens_measured"] = False
        for token_field in ("input_tokens", "output_tokens", "total_tokens"):
            if getattr(row, token_field) is None:
                item["tokens_measured"] = False
            else:
                item[token_field] += getattr(row, token_field)
        if row.last_call_at and (
            item["last_call_at"] is None or row.last_call_at > item["last_call_at"]
        ):
            item["last_call_at"] = row.last_call_at

    for provider_name, configuration in configured_providers.items():
        providers.setdefault(provider_name, {
            "configured": configuration.get("configured", False),
            "models": [],
            "calls": 0,
            "successful_calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "tokens_measured": True,
            "last_call_at": None,
        })
    for selected_provider in selected_providers:
        providers.setdefault(selected_provider, {
            "configured": configured_providers.get(selected_provider, {}).get(
                "configured", False
            ),
            "models": [],
            "calls": 0,
            "successful_calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "tokens_measured": True,
            "last_call_at": None,
        })
    for provider_name, item in providers.items():
        item["model"] = configured_providers.get(provider_name, {}).get("model")
        item["usage_status"] = (
            "measured" if item["tokens_measured"] or item["calls"] == 0 else "partial"
        )
        if not item["tokens_measured"]:
            item["input_tokens"] = None
            item["output_tokens"] = None
            item["total_tokens"] = None
        item["cost_eur"] = None
        item["cost_status"] = "unavailable"
        if item["last_call_at"]:
            item["last_call_at"] = item["last_call_at"].isoformat()
        del item["tokens_measured"]

    return jsonify({
        "period_days": period_days,
        "since": since.isoformat(),
        "current_provider": selected_providers[0] if selected_providers else "unknown",
        "current_providers": selected_providers,
        "providers": providers,
        "tasks": [
            {
                "task": row.task,
                "calls": row.calls,
                "total_tokens": (
                    row.total_tokens
                    if row.token_measurements == row.calls and row.failed_calls == 0
                    else None
                ),
                "usage_status": (
                    "measured"
                    if row.token_measurements == row.calls and row.failed_calls == 0
                    else "partial"
                ),
            }
            for row in task_rows
        ],
        "cost_status": "unavailable",
    })
@app.route("/api/admin/marketplace/metrics", methods=["GET"])
@require_admin
def admin_marketplace_metrics():
    """Métriques consolidées du marketplace pour BâtiAdmin.

    Agrégations SQL pures (aucun chargement complet des leads en mémoire),
    revenus nets déduits des remboursements, et grille limitée aux quatre
    niveaux validés (5 / 10 / 30 / 50 €).
    """
    total_leads = db.session.query(func.count(Lead.id)).scalar() or 0

    statut_rows = (
        db.session.query(Lead.statut, func.count(Lead.id))
        .group_by(Lead.statut)
        .all()
    )
    by_statut = {statut: count for statut, count in statut_rows}

    category_rows = (
        db.session.query(Lead.project_category, func.count(Lead.id))
        .group_by(Lead.project_category)
        .all()
    )
    leads_by_category = {
        (category or "intermediaire"): count for category, count in category_rows
    }

    sold_rows = (
        db.session.query(
            Lead.project_category,
            func.count(Lead.id),
            func.coalesce(func.sum(Lead.price_cents), 0),
        )
        .filter(Lead.statut == "achet\u00e9")
        .group_by(Lead.project_category)
        .all()
    )
    sales_by_category = {
        (category or "intermediaire"): {"count": count, "revenue_cents": revenue}
        for category, count, revenue in sold_rows
    }

    refunded_cents = (
        db.session.query(
            func.coalesce(func.sum(LeadPaymentAttempt.amount_cents), 0)
        )
        .filter(LeadPaymentAttempt.status.in_(("refunded", "refund_pending")))
        .scalar() or 0
    )

    quality_rows = (
        db.session.query(Lead.quality_level, func.count(Lead.id))
        .group_by(Lead.quality_level)
        .all()
    )
    quality_by_level = {level: count for level, count in quality_rows}
    avg_score = (
        db.session.query(func.avg(Lead.quality_score))
        .filter(Lead.quality_score.isnot(None))
        .scalar()
    )
    avg_score = round(float(avg_score), 1) if avg_score is not None else 0.0

    payment_rows = (
        db.session.query(LeadPaymentAttempt.status, func.count(LeadPaymentAttempt.id))
        .group_by(LeadPaymentAttempt.status)
        .all()
    )
    payments_by_status = {status: count for status, count in payment_rows}

    sector_rows = (
        db.session.query(Lead.sector, func.count(Lead.id))
        .group_by(Lead.sector)
        .all()
    )
    sectors = {(sector or "btp"): count for sector, count in sector_rows}

    tiers = {}
    for code, info in MARKETPLACE_TIERS.items():
        sold = sales_by_category.get(code, {"count": 0, "revenue_cents": 0})
        tiers[code] = {
            "label": info["label"],
            "price_eur": info["price_eur"],
            "total_leads": leads_by_category.get(code, 0),
            "sales_count": sold["count"],
            "revenue_eur": round(sold["revenue_cents"] / 100, 2),
        }

    total_sales = sum(tier["sales_count"] for tier in tiers.values())
    gross_revenue_cents = sum(
        tier["revenue_eur"] * 100 for tier in tiers.values()
    )
    net_revenue_eur = round(
        max(0, gross_revenue_cents - refunded_cents) / 100, 2
    )

    return jsonify({
        "status": "ok",
        "overview": {
            "total_leads": total_leads,
            "leads_disponibles": by_statut.get("disponible", 0),
            "leads_vendus": by_statut.get("achet\u00e9", 0),
            "leads_archives": by_statut.get("archiv\u00e9", 0),
            "total_sales": total_sales,
            "gross_revenue_eur": round(gross_revenue_cents / 100, 2),
            "refunded_eur": round(refunded_cents / 100, 2),
            "total_revenue_eur": net_revenue_eur,
            "needs_human_review": (
                db.session.query(func.count(Lead.id))
                .filter(Lead.needs_human_review.is_(True))
                .scalar() or 0
            ),
        },
        "quality": {
            "average_score": avg_score,
            "elevee": quality_by_level.get("elevee", 0),
            "moyenne": quality_by_level.get("moyenne", 0),
            "faible": quality_by_level.get("faible", 0),
        },
        "price_tiers": tiers,
        "sectors": sectors,
        "departments": {},
        "payments": {
            "total_attempts": sum(payments_by_status.values()),
            "succeeded": payments_by_status.get("succeeded", 0),
            "failed": payments_by_status.get("failed", 0),
            "refunded": (
                payments_by_status.get("refunded", 0)
                + payments_by_status.get("refund_pending", 0)
            ),
            "canceled": (
                payments_by_status.get("canceled", 0)
                + payments_by_status.get("cancelled", 0)
            ),
        },
    })


@app.route("/api/admin/stripe/overview", methods=["GET"])
@require_admin
def admin_stripe_overview():
    """KPI financiers du compte Stripe BâtiSwift."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        def add_currency_amount(target, currency, amount):
            code = str(currency or "").lower()
            if not code:
                return
            target[code] = target.get(code, 0) + int(amount or 0)

        # Solde disponible
        balance = stripe.Balance.retrieve()
        available_by_currency = {}
        pending_by_currency = {}
        for item in balance.get("available", []):
            add_currency_amount(available_by_currency, item.get("currency"), item.get("amount"))
        for item in balance.get("pending", []):
            add_currency_amount(pending_by_currency, item.get("currency"), item.get("amount"))

        # Paiements des 30 derniers jours
        now_ts = int(datetime.now(timezone.utc).timestamp())
        thirty_days_ago = now_ts - (30 * 86400)

        pi_30d = stripe.PaymentIntent.list(created={"gte": thirty_days_ago}, limit=100)
        ca_30d_by_currency = {}
        daily_by_currency = {}
        for pi in pi_30d.auto_paging_iter():
            if pi.status != "succeeded":
                continue
            currency = str(pi.currency or "").lower()
            add_currency_amount(ca_30d_by_currency, currency, pi.amount)
            day = datetime.fromtimestamp(pi.created, tz=timezone.utc).strftime("%Y-%m-%d")
            day_bucket = daily_by_currency.setdefault(day, {})
            add_currency_amount(day_bucket, currency, pi.amount)

        # Paiements totaux (limité aux 500 plus récents pour perf)
        pi_all = stripe.PaymentIntent.list(limit=100)
        ca_total_by_currency = {}
        nb_transactions = 0
        for pi in pi_all.auto_paging_iter():
            if pi.status != "succeeded":
                continue
            add_currency_amount(ca_total_by_currency, pi.currency, pi.amount)
            nb_transactions += 1
            if nb_transactions >= 500:
                break

        # Abonnements actifs → MRR
        subs = stripe.Subscription.list(status="active", limit=100)
        mrr_by_currency = {}
        nb_subs = 0
        for sub in subs.auto_paging_iter():
            nb_subs += 1
            for item in sub.get("items", {}).get("data", []):
                price = item.get("price", {})
                amount = price.get("unit_amount") or 0
                rec = price.get("recurring")
                if rec:
                    if rec.get("interval") == "month":
                        add_currency_amount(mrr_by_currency, price.get("currency"), amount)
                    elif rec.get("interval") == "year":
                        add_currency_amount(
                            mrr_by_currency,
                            price.get("currency"),
                            int(amount / 12),
                        )

        currencies = set(ca_total_by_currency)
        currencies.update(ca_30d_by_currency)
        currencies.update(mrr_by_currency)
        currencies.update(available_by_currency)
        currencies.update(pending_by_currency)
        currency_totals = {
            code.upper(): {
                "revenue_total": round(ca_total_by_currency.get(code, 0) / 100, 2),
                "revenue_30d": round(ca_30d_by_currency.get(code, 0) / 100, 2),
                "mrr": round(mrr_by_currency.get(code, 0) / 100, 2),
                "balance_available": round(available_by_currency.get(code, 0) / 100, 2),
                "balance_pending": round(pending_by_currency.get(code, 0) / 100, 2),
            }
            for code in sorted(currencies)
        }
        euro_daily = {
            day: amounts.get("eur", 0)
            for day, amounts in daily_by_currency.items()
            if amounts.get("eur")
        }

        return jsonify({
            "success": True,
            "balance": {
                "available_eur": round(available_by_currency.get("eur", 0) / 100, 2),
                "pending_eur": round(pending_by_currency.get("eur", 0) / 100, 2),
                "available_by_currency": available_by_currency,
                "pending_by_currency": pending_by_currency,
            },
            "revenue": {
                "ca_total_eur": round(ca_total_by_currency.get("eur", 0) / 100, 2),
                "ca_30d_eur": round(ca_30d_by_currency.get("eur", 0) / 100, 2),
                "mrr_eur": round(mrr_by_currency.get("eur", 0) / 100, 2),
                "nb_transactions": nb_transactions,
                "nb_subscriptions_actives": nb_subs,
                "currency_totals": currency_totals,
            },
            "daily_30d": [
                {"date": d, "amount_eur": round(v / 100, 2)}
                for d, v in sorted(euro_daily.items())
            ],
            "daily_30d_by_currency": [
                {
                    "date": day,
                    "currency": currency.upper(),
                    "amount": round(amount / 100, 2),
                }
                for day, amounts in sorted(daily_by_currency.items())
                for currency, amount in sorted(amounts.items())
            ],
            "mode": "test" if stripe.api_key.startswith("sk_test_") else "live",
        })

    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe overview: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502


@app.route("/api/admin/stripe/payments", methods=["GET"])
@require_admin
def admin_stripe_payments():
    """Derniers paiements Stripe."""
    if not stripe.api_key:
        return jsonify({"error": "Stripe n'est pas configuré."}), 503

    try:
        limit = request.args.get("limit", type=int, default=20)
        limit = max(1, min(limit, 100))

        pis = stripe.PaymentIntent.list(limit=limit)
        items = []
        for pi in pis.auto_paging_iter():
            currency = str(pi.currency or "").lower()
            items.append({
                "id": pi.id,
                "amount_minor_units": pi.amount,
                "amount_eur": round(pi.amount / 100, 2) if currency == "eur" else None,
                "currency": currency,
                "status": pi.status,
                "description": pi.description or "",
                "created": datetime.fromtimestamp(pi.created, tz=timezone.utc).isoformat(),
                "metadata": dict(pi.metadata) if pi.get("metadata") else {},
            })
            if len(items) >= limit:
                break

        return jsonify({"success": True, "payments": items})
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe payments: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502


@app.route("/api/admin/stripe/subscriptions", methods=["GET"])
@require_admin
def admin_stripe_subscriptions():
    """Abonnements Pro (actifs et récents)."""
    if not stripe.api_key:
        return jsonify({
            "error": "Stripe n'est pas configuré.",
            "code": "stripe_not_configured",
        }), 503

    try:
        subs = stripe.Subscription.list(status="all", limit=50)
        items = []
        for sub in subs.auto_paging_iter():
            try:
                price = sub["items"]["data"][0]["price"]
                amount_cents = price.get("unit_amount") or 0
                currency = str(price.get("currency") or "").lower()
                recurring = price.get("recurring") or {}
            except (KeyError, IndexError, TypeError):
                amount_cents = 0
                currency = ""
                recurring = {}
                price = {}

            items.append({
                "id": sub.id,
                "status": sub.status,
                "customer": sub.get("customer"),
                "amount_minor_units": amount_cents,
                "amount_eur": (
                    round(amount_cents / 100, 2) if currency == "eur" else None
                ),
                "currency": currency,
                "interval": recurring.get("interval"),
                "price": price.get("id"),
                "plan_name": price.get("nickname") or price.get("product"),
                "created": datetime.fromtimestamp(sub.created, tz=timezone.utc).isoformat(),
                "current_period_end": (
                    datetime.fromtimestamp(sub.current_period_end, tz=timezone.utc).isoformat()
                    if sub.get("current_period_end") else None
                ),
                "cancel_at_period_end": sub.get("cancel_at_period_end", False),
            })
            if len(items) >= 50:
                break

        return jsonify({"success": True, "subscriptions": items})
    except stripe.error.StripeError as exc:
        logger.exception("Erreur Stripe subscriptions: %s", exc)
        return jsonify({"error": f"Erreur Stripe : {str(exc)}"}), 502


@app.route("/api/admin/stripe/finance", methods=["GET"])
@require_admin
def admin_stripe_finance():
    """Lecture Stripe centralisée pour le cockpit BâtiAdmin."""
    if not stripe.api_key:
        return jsonify({
            "connection": "not_configured",
            "balance": {"available": [], "pending": []},
            "payments": [],
            "subscriptions": [],
            "invoices": [],
            "refunds": [],
            "fees": [],
            "last_sync": None,
            "errors": ["Stripe n'est pas configuré dans Agent BTP."],
        }), 503

    result = {
        "connection": "configured",
        "balance": {"available": [], "pending": []},
        "payments": [],
        "subscriptions": [],
        "invoices": [],
        "refunds": [],
        "fees": [],
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "errors": [],
    }

    def list_items(resource, **params):
        response = resource.list(limit=100, **params)
        items = []
        for item in response.auto_paging_iter():
            items.append(item)
            if len(items) >= 500:
                break
        return items

    def reference_id(value):
        return value.get("id") if hasattr(value, "get") else value

    requests = (
        ("balance", lambda: stripe.Balance.retrieve()),
        ("payments", lambda: list_items(stripe.Charge)),
        ("subscriptions", lambda: list_items(stripe.Subscription, status="all")),
        ("invoices", lambda: list_items(stripe.Invoice)),
        ("refunds", lambda: list_items(stripe.Refund)),
        ("fees", lambda: list_items(stripe.BalanceTransaction)),
    )
    successful_components = 0
    for component, fetch in requests:
        try:
            data = fetch()
            successful_components += 1
            if component == "balance":
                result["balance"] = {
                    bucket: [{
                        "amount": item.get("amount"),
                        "currency": item.get("currency"),
                    } for item in data.get(bucket, [])]
                    for bucket in ("available", "pending")
                }
            elif component == "payments":
                for charge in data:
                    billing = charge.get("billing_details") or {}
                    result["payments"].append({
                        "id": charge.get("id"),
                        "amount": charge.get("amount"),
                        "currency": charge.get("currency"),
                        "status": charge.get("status"),
                        "created": charge.get("created"),
                        "customer": charge.get("customer"),
                        "customer_email": billing.get("email"),
                        "description": charge.get("description"),
                        "fee": None,
                    })
            elif component == "subscriptions":
                for subscription in data:
                    raw_items = subscription.get("items", {}).get("data", [])
                    items = []
                    first_price = {}
                    for item in raw_items:
                        price = item.get("price") or {}
                        if not first_price:
                            first_price = price
                        items.append({
                            "id": item.get("id"),
                            "quantity": item.get("quantity"),
                            "price": {
                                "id": price.get("id"),
                                "unit_amount": price.get("unit_amount"),
                                "currency": price.get("currency"),
                                "nickname": price.get("nickname"),
                                "recurring": {
                                    "interval": (price.get("recurring") or {}).get("interval"),
                                    "interval_count": (
                                        (price.get("recurring") or {}).get("interval_count")
                                    ),
                                },
                                "product": reference_id(price.get("product")),
                            },
                        })
                    recurring = first_price.get("recurring") or {}
                    result["subscriptions"].append({
                        "id": subscription.get("id"),
                        "status": subscription.get("status"),
                        "customer": subscription.get("customer"),
                        "customer_email": None,
                        "current_period_start": subscription.get("current_period_start"),
                        "current_period_end": subscription.get("current_period_end"),
                        "cancel_at_period_end": subscription.get("cancel_at_period_end"),
                        "amount": first_price.get("unit_amount"),
                        "currency": first_price.get("currency"),
                        "interval": recurring.get("interval"),
                        "price": first_price.get("id"),
                        "plan_name": first_price.get("nickname") or reference_id(first_price.get("product")),
                        "items": {"data": items},
                    })
            elif component == "invoices":
                result["invoices"] = [{
                    "id": invoice.get("id"),
                    "amount_due": invoice.get("amount_due"),
                    "amount_paid": invoice.get("amount_paid"),
                    "currency": invoice.get("currency"),
                    "status": invoice.get("status"),
                    "created": invoice.get("created"),
                } for invoice in data]
            elif component == "refunds":
                result["refunds"] = [{
                    "id": refund.get("id"),
                    "amount": refund.get("amount"),
                    "currency": refund.get("currency"),
                    "status": refund.get("status"),
                    "created": refund.get("created"),
                    "charge": refund.get("charge"),
                    "payment_intent": refund.get("payment_intent"),
                    "reason": refund.get("reason"),
                } for refund in data]
            elif component == "fees":
                result["fees"] = [{
                    "id": transaction.get("id"),
                    "amount": transaction.get("amount"),
                    "fee": transaction.get("fee"),
                    "net": transaction.get("net"),
                    "currency": transaction.get("currency"),
                    "type": transaction.get("type"),
                    "created": transaction.get("created"),
                } for transaction in data]
        except stripe.error.StripeError as exc:
            logger.exception("Échec du composant Stripe centralisé %s.", component)
            result["errors"].append(f"{component}: {type(exc).__name__}")

    if result["errors"]:
        result["connection"] = "partial" if successful_components else "error"
    return jsonify(result)

# ============================================================
# MOT DE PASSE
# ============================================================

@app.route("/api/forgot-password", methods=["POST"])
@limiter.limit("5 per hour", key_func=_account_rate_limit_key)
def forgot_password():
    """Demande de réinitialisation du mot de passe."""
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()

    if not email:
        return jsonify({"error": "Email requis."}), 400

    generic_response = {
        "success": True,
        "message": "Si cet email existe, un lien de réinitialisation a été envoyé.",
    }

    try:
        artisan = Artisan.query.filter_by(email=email).first()
    except Exception:
        logger.exception("RESET PASSWORD — erreur recherche BDD")
        return jsonify(generic_response)

    if not artisan:
        logger.info(
            "RESET PASSWORD — aucun compte trouvé pour %s",
            email
        )
        return jsonify(generic_response)

    try:
        artisan.reset_token = generate_reset_token()
        artisan.reset_token_expiry = (
            datetime.utcnow() + timedelta(minutes=15)
        )
        db.session.commit()

        logger.info(
            "RESET PASSWORD — token enregistré pour %s",
            artisan.email
        )

    except Exception:
        db.session.rollback()
        logger.exception(
            "RESET PASSWORD — erreur sauvegarde token"
        )
        return jsonify(generic_response)

    reset_link = (
        f"{FRONTEND_URL}/reset-password.html"
        f"?token={artisan.reset_token}"
    )

    html_content = f"""
    <!DOCTYPE html>
    <html lang="fr">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1.0">
    </head>

    <body style="
        margin:0;
        padding:40px 20px;
        background:#F5F0EB;
        font-family:Arial,sans-serif;
        color:#2B2B2B;
    ">

        <div style="
            max-width:520px;
            margin:0 auto;
            background:#ffffff;
            border-radius:22px;
            padding:40px 30px;
        ">

            <h1 style="margin-top:0;">
                🔐 Réinitialisation de votre mot de passe
            </h1>

            <p>
                Vous avez demandé à réinitialiser votre mot de passe
                BâtiSwift.
            </p>

            <p>
                Cliquez sur le bouton ci-dessous pour choisir
                un nouveau mot de passe.
            </p>

            <p style="text-align:center;margin:32px 0;">
                <a href="{reset_link}"
                   style="
                       display:inline-block;
                       background:#2B2B2B;
                       color:#ffffff;
                       padding:14px 28px;
                       border-radius:50px;
                       text-decoration:none;
                       font-weight:bold;
                   ">
                    Réinitialiser mon mot de passe
                </a>
            </p>

            <p>
                ⏱️ Ce lien est valable pendant <strong>15 minutes</strong>.
            </p>

            <p style="
                font-size:13px;
                color:#8B8B8B;
            ">
                Si vous n'êtes pas à l'origine de cette demande,
                ignorez simplement cet email.
            </p>

        </div>

    </body>
    </html>
    """

    try:
        email_sent = send_brevo_email(
            artisan.email,
            "🔐 Réinitialisation de votre mot de passe – BâtiSwift",
            html_content,
        )

        logger.info(
            "RESET PASSWORD — Brevo email_sent=%s destinataire=%s",
            email_sent,
            artisan.email
        )

    except Exception:
        logger.exception(
            "RESET PASSWORD — exception pendant l'envoi Brevo"
        )
        email_sent = False

    return jsonify(generic_response)


@app.route("/api/reset-password", methods=["POST"])
@limiter.limit("5 per hour", key_func=_account_rate_limit_key)
def reset_password():
    """Réinitialise réellement le mot de passe à partir du token."""
    data = request.get_json(silent=True) or {}

    token = str(data.get("token", "")).strip()
    new_password = data.get("password", "")

    if not token or not new_password:
        return jsonify({
            "error": "Token et mot de passe requis."
        }), 400

    if not is_valid_password(new_password):
        return jsonify({
            "error": "Le mot de passe doit contenir entre 12 et 256 caractères."
        }), 400

    artisan = Artisan.query.filter_by(
        reset_token=token
    ).first()

    if not artisan:
        return jsonify({
            "error": "Token invalide ou expiré."
        }), 400

    expiry = artisan.reset_token_expiry

    if not expiry:
        return jsonify({
            "error": "Token invalide ou expiré."
        }), 400

    if expiry < datetime.utcnow():
        return jsonify({
            "error": "Le lien de réinitialisation a expiré (15 minutes)."
        }), 400

    try:
        artisan.set_password(new_password)
        artisan.reset_token = None
        artisan.reset_token_expiry = None
        db.session.commit()

    except Exception:
        db.session.rollback()
        logger.exception(
            "RESET PASSWORD — erreur modification mot de passe"
        )
        return jsonify({
            "error": "Impossible de réinitialiser le mot de passe."
        }), 500

    try:
        send_brevo_email(
            artisan.email,
            "✅ Mot de passe modifié – BâtiSwift",
            """
            <p>Votre mot de passe BâtiSwift a été modifié avec succès.</p>
            <p>
                Si vous n'êtes pas à l'origine de cette modification,
                contactez-nous immédiatement.
            </p>
            """,
        )
    except Exception:
        logger.exception(
            "RESET PASSWORD — erreur email confirmation"
        )

    return jsonify({
        "success": True,
        "message": "Votre mot de passe a été réinitialisé."
    })

# ============================================================
# NOTIFICATIONS — API ENDPOINTS
# ============================================================

@app.route("/api/artisan/notifications", methods=["GET"])
@require_artisan
def get_artisan_notifications():
    """Récupère l'historique des notifications d'un artisan."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    
    # Récupérer les notifications destinées à cet artisan
    notifications = Notification.query.filter_by(
        destinataire_type='artisan',
        destinataire_id=artisan.id
    ).order_by(Notification.created_at.desc()).all()
    
    return jsonify({
        "success": True,
        "notifications": [n.to_dict() for n in notifications],
        "total": len(notifications)
    })

@app.route("/api/artisan/notifications/<int:notification_id>", methods=["GET"])
@require_artisan
def get_artisan_notification(notification_id):
    """Récupère une notification spécifique."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    
    notification = Notification.query.filter_by(
        id=notification_id,
        destinataire_type='artisan',
        destinataire_id=artisan.id
    ).first()
    
    if not notification:
        return jsonify({"error": "Notification introuvable."}), 404
    
    return jsonify({"success": True, "notification": notification.to_dict()})

@app.route("/api/artisan/notifications/mark-read/<int:notification_id>", methods=["POST"])
@require_artisan
def mark_notification_read(notification_id):
    """Marque une notification comme lue (statut = 'read')."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    
    notification = Notification.query.filter_by(
        id=notification_id,
        destinataire_type='artisan',
        destinataire_id=artisan.id
    ).first()
    
    if not notification:
        return jsonify({"error": "Notification introuvable."}), 404
    
    if notification.statut == "sent":
        notification.statut = "read"
        notification.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
    elif notification.statut != "read":
        return jsonify({
            "error": "Seules les notifications envoyées peuvent être marquées comme lues."
        }), 409
    
    return jsonify({"success": True, "notification": notification.to_dict()})

@app.route("/api/artisan/notification-count", methods=["GET"])
@require_artisan
def get_unread_notification_count():
    """Récupère le nombre de notifications non lues."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    
    count = Notification.query.filter_by(
        destinataire_type='artisan',
        destinataire_id=artisan.id,
        statut='sent'  # Les notifications 'sent' sont considérées comme non lues
    ).count()
    
    return jsonify({"success": True, "unread_count": count})


@app.route("/api/leads/<int:lead_id>/notifications", methods=["GET"])
@require_artisan
def get_lead_notifications(lead_id):
    """Récupère l'historique des notifications pour un lead spécifique."""
    artisan = db.session.get(Artisan, request.artisan_id)
    if not artisan:
        return jsonify({"error": "Compte introuvable."}), 404
    
    lead = db.session.get(Lead, lead_id)
    if not lead:
        return jsonify({"error": "Lead introuvable."}), 404
    
    # Vérifier que l'artisan a accès à ce lead
    if lead.artisan_id != artisan.id and lead.direct_artisan_id != artisan.id:
        return jsonify({"error": "Accès refusé."}), 403
    
    # Récupérer toutes les notifications liées à ce lead
    notifications = Notification.query.filter_by(
        lead_id=lead_id,
        destinataire_type="artisan",
        destinataire_id=artisan.id,
    ).order_by(Notification.created_at.desc()).all()
    
    return jsonify({
        "success": True,
        "lead_id": lead_id,
        "notifications": [n.to_dict() for n in notifications],
        "total": len(notifications)
    })

# ============================================================
# RELANCES
# ============================================================
def check_relances():
    """Exécuté dans un contexte Flask pour que SQLAlchemy ait accès à l'application."""
    logger.info("Vérification des relances...")

    with app.app_context():
        leads = Lead.query.filter_by(statut="acheté").all()
        now = datetime.now(timezone.utc)

        # Relances clients (48h après envoi de devis)
        for lead in leads:
            if not lead.devis_envoye_at or lead.relance_client_envoyee:
                continue
            if (lead.statut_lead or "").casefold() in {
                "signe",
                "gagné",
                "terminé",
                "perdu",
            }:
                continue

            devis_date = lead.devis_envoye_at
            if devis_date.tzinfo is None:
                devis_date = devis_date.replace(tzinfo=timezone.utc)

            hours_since = (now - devis_date).total_seconds() / 3600
            if hours_since < 48:
                continue

            artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
            if not artisan or not get_effective_rights(artisan.id).get("pro_active"):
                continue
            if not lead.client_telephone:
                continue

            try:
                titre = "📧 Relance devis"
                message = (
                    f"Bonjour, concernant le devis envoyé par {artisan.nom_entreprise or artisan.nom} pour vos travaux "
                    f"({lead.type_travaux}), avez-vous des questions ou souhaitez-vous valider ? "
                    "N'hésitez pas à nous répondre."
                )
                sent = send_notification_to_client(
                    artisan,
                    "relance_client",
                    lead,
                    event_id=(
                        f"relance-client:{lead.id}:"
                        f"{lead.devis_envoye_at.isoformat()}"
                    ),
                    titre=titre,
                    message=message,
                )
                if sent:
                    lead.relance_client_envoyee = True
                    db.session.commit()
                    logger.info("Relance client 48h envoyée pour lead %s", lead.id)
            except Exception as exc:
                db.session.rollback()
                logger.exception("Erreur relance client 48h pour lead %s: %s", lead.id, exc)

        # Relances artisans (J+4 et J+7)
        for lead in leads:
            if not lead.date_creation:
                continue

            creation = lead.purchased_at or lead.date_creation
            if creation.tzinfo is None:
                creation = creation.replace(tzinfo=timezone.utc)

            days_since = (now - creation).days
            tags = lead.get_tags() or []
            if (lead.statut_lead or "").casefold() in {
                "signe",
                "gagné",
                "terminé",
                "perdu",
            }:
                continue

            if days_since >= 4 and "relance_4j" not in tags:
                artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
                if artisan:
                    sent = send_notification_to_artisan(
                        artisan,
                        'relance_artisan',
                        lead,
                        event_id=f"relance_4j_{lead.id}"
                    )
                    if sent:
                        tags.append("relance_4j")
                        lead.set_tags(tags)
                        db.session.commit()
                        logger.info("Relance J+4 envoyée pour lead %s", lead.id)

            elif days_since >= 7 and "relance_4j" in tags and "relance_7j" not in tags:
                artisan = db.session.get(Artisan, lead.artisan_id) if lead.artisan_id else None
                if artisan:
                    sent = send_notification_to_artisan(
                        artisan,
                        'relance_artisan',
                        lead,
                        event_id=f"relance_7j_{lead.id}"
                    )
                    if sent:
                        tags.append("relance_7j")
                        lead.set_tags(tags)
                        db.session.commit()
                        logger.info("Relance J+7 envoyée pour lead %s", lead.id)

# ============================================================
# PLANIFICATEUR
# ============================================================
scheduler = BackgroundScheduler(timezone="UTC")


def _run_scheduled_job_once(job_id, lock_key, func, engine_override=None):
    """Run a job only while this PostgreSQL session owns its shared lock."""
    with app.app_context():
        engine = engine_override or db.engine
        if engine.dialect.name != "postgresql":
            logger.warning(
                "Distributed scheduler lock requires PostgreSQL; job %s runs without a distributed lock.",
                job_id,
            )
            return func()

        with engine.connect() as connection:
            acquired = connection.execute(
                text("SELECT pg_try_advisory_lock(:lock_key)"),
                {"lock_key": lock_key},
            ).scalar()
            if not acquired:
                logger.info("Scheduled job %s skipped; another worker owns its lock.", job_id)
                return None
            try:
                return func()
            finally:
                try:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(:lock_key)"),
                        {"lock_key": lock_key},
                    )
                except Exception:
                    logger.warning(
                        "Failed to release PostgreSQL advisory lock for job %s",
                        job_id,
                        exc_info=True,
                    )
                    if hasattr(connection, "invalidate"):
                        connection.invalidate()
                finally:
                    try:
                        db.session.remove()
                    except Exception:
                        logger.warning(
                            "Failed to remove database session after job %s",
                            job_id,
                            exc_info=True,
                        )


def start_scheduler():
    """Démarre le scheduler une seule fois dans le processus qui le demande."""
    if scheduler.running:
        return
    scheduler.add_job(
        func=_run_relance_slot,
        trigger=CronTrigger(minute=5),
        id="relance_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        func=_run_roi_slot,
        trigger=CronTrigger(hour=0, minute=15),
        id="roi_monthly_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        func=_run_marketplace_sync_retry_slot,
        trigger=CronTrigger(minute="*/15"),
        id="marketplace_sync_retry",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info("Planificateur de relances démarré (toutes les heures) + vérification ROI mensuel (quotidienne).")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)


RUN_SCHEDULER = os.environ.get("RUN_SCHEDULER", "false").lower() == "true"
RUN_MARKETPLACE_SYNC_SCHEDULER = (
    os.environ.get("RUN_MARKETPLACE_SYNC_SCHEDULER", "false").lower() == "true"
)


def start_marketplace_sync_scheduler():
    """Démarre uniquement la reprise idempotente Marketplace→Laz (verrou PostgreSQL)."""
    if scheduler.running:
        return
    scheduler.add_job(
        func=_run_marketplace_sync_retry_slot,
        trigger=CronTrigger(minute="*/15"),
        id="marketplace_sync_retry",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info("Planificateur marketplace_sync_retry démarré (toutes les 15 min).")


# Le scheduler doit tourner dans UN SEUL processus : avec plusieurs workers gunicorn,
# activer RUN_SCHEDULER uniquement sur un service dedie (ou rester a 1 worker).
if RUN_SCHEDULER and os.environ.get("WERKZEUG_RUN_MAIN", "true") == "true":
    start_scheduler()
elif RUN_MARKETPLACE_SYNC_SCHEDULER and os.environ.get("WERKZEUG_RUN_MAIN", "true") == "true":
    start_marketplace_sync_scheduler()

# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    # En local, on attend que l'init DB soit finie avant d'accepter
    # des requêtes (plus propre pour le développement).
    _run_init_db()

    port = int(os.environ.get("PORT", "8000"))
    debug = os.environ.get("FLASK_ENV", "development") != "production"
    use_reloader = debug

    if RUN_SCHEDULER and (not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
        start_scheduler()

    logger.info("🚀 BâtiSwift API → http://localhost:%s", port)
    logger.info("📧 Brevo : %s", "activé" if BREVO_API_KEY else "non configuré")
    logger.info("📱 Infobip : %s", "activé" if INFOBIP_API_KEY else "non configuré")
    logger.info("🤖 Gemini : %s", "activé" if gemini_model else "non configuré")
    logger.info("💳 Stripe : %s", "activé" if stripe.api_key else "non configuré")
    logger.info("🌐 DeepL : %s", "activé" if DEEPL_API_KEY else "non configuré")

    try:
        app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=use_reloader)
    finally:
        stop_scheduler()
