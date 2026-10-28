"""
BâtiSwift — ai_routes.py
Blueprint dédié à l'Espace Privé BâtiSwift AI.
Gère les 5 modules IA vendus à la carte de manière indépendante.
Isolation multi-tenant stricte par artisan_id extrait du JWT validé.
"""
import os
import json
import logging
from datetime import datetime
from functools import wraps
from flask import Blueprint, request, jsonify
import stripe

from database import db, Artisan, ArtisanAISubscription
import ai_models  # noqa: F401  (enregistre les tables IA avant init_db)
from ai_module_routes import register_module_routes

logger = logging.getLogger("batiswift.ai")

ai_bp = Blueprint("ai_bp", __name__)

# ============================================================
# CONFIGURATION DES MODULES IA
# Les identifiants de prix Stripe proviennent des variables d'environnement.
# ============================================================
MODULES_CATALOG = {
    "qualification": {
        "id": "qualification",
        "name": "Qualification & Analyse Devis",
        "short_desc": "Analyse automatisée de devis, dossiers clients et détection de risques.",
        "icon": "ic-document",
        "default_price_eur": 29,
        "env_price_id": "STRIPE_PRICE_AI_QUALIFICATION",
        "features": [
            "Extraction automatique des postes de devis",
            "Analyse de conformité et détection des omissions",
            "Estimation de complexité et de délai",
        ],
    },
    "chantier": {
        "id": "chantier",
        "name": "Assistant de Chantier",
        "short_desc": "Comptes-rendus de chantier automatiques par mémos vocaux et photos.",
        "icon": "ic-mic",
        "default_price_eur": 49,
        "env_price_id": "STRIPE_PRICE_AI_CHANTIER",
        "features": [
            "Transcription de mémos vocaux de terrain",
            "Analyse visuelle des photos de chantier",
            "Génération de comptes-rendus normés pour le client",
        ],
    },
    "achats": {
        "id": "achats",
        "name": "Contrôle Coûts & Factures",
        "short_desc": "Rapprochement factures négoces, contrôle des marges et alertes dépassement.",
        "icon": "ic-cart",
        "default_price_eur": 39,
        "env_price_id": "STRIPE_PRICE_AI_ACHATS",
        "features": [
            "Extraction OCR des factures fournisseurs (Point.P, etc.)",
            "Rapprochement poste par poste avec le devis signé",
            "Alerte en temps réel sur l'érosion des marges",
        ],
    },
    "travaux_sup": {
        "id": "travaux_sup",
        "name": "Détecteur Travaux Supplémentaires",
        "short_desc": "Détection des imprévus de chantier et génération immédiate d'avenants chiffrés.",
        "icon": "ic-shield",
        "default_price_eur": 39,
        "env_price_id": "STRIPE_PRICE_AI_TRAVAUX_SUP",
        "features": [
            "Comparaison des constats de terrain avec le devis initial",
            "Formalisation automatique de l'avenant juridique",
            "Chiffrage estimatif des travaux supplémentaires",
        ],
    },
    "coordination": {
        "id": "coordination",
        "name": "Coordinateur IA & Relances",
        "short_desc": "Relances intelligentes des devis en attente et coordination des sous-traitants.",
        "icon": "ic-bell",
        "default_price_eur": 29,
        "env_price_id": "STRIPE_PRICE_AI_COORDINATION",
        "features": [
            "Relances automatisées personnalisées (email & SMS)",
            "Suivi des plannings d'intervention",
            "Alertes retards et coordination des corps d'état",
        ],
    },
}


def get_module_price_eur(module_id: str) -> int:
    """Retourne le tarif indicatif mensuel en euros pour l'affichage."""
    mod = MODULES_CATALOG.get(module_id)
    if not mod:
        return 0
    env_override = os.environ.get(f"AI_PRICE_{module_id.upper()}_EUR")
    if env_override:
        try:
            return int(env_override)
        except ValueError:
            pass
    return mod["default_price_eur"]


def get_stripe_price_id(module_id: str) -> str:
    """Récupère l'ID de prix Stripe configuré pour le module."""
    mod = MODULES_CATALOG.get(module_id)
    if not mod:
        return ""
    return os.environ.get(mod["env_price_id"], "").strip()


# ============================================================
# DÉCORATEUR DE SÉCURITÉ SERVER-SIDE : @require_ai_module
# ============================================================
def require_ai_module(module_id: str):
    """Vérifie que l'artisan authentifié possède un abonnement actif pour le module demandé.
    Dépend de request.artisan_id (injecté par @require_artisan).
    L'accès est refusé côté serveur (403) si aucun abonnement actif n'est trouvé.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            artisan_id = getattr(request, "artisan_id", None)
            if not artisan_id:
                return jsonify({"error": "Authentification requise."}), 401

            # Recherche d'un abonnement actif en base
            sub = (
                ArtisanAISubscription.query
                .filter_by(artisan_id=artisan_id, module_id=module_id, status="active")
                .first()
            )

            if not sub or not sub.is_active():
                return jsonify({
                    "error": f"Accès refusé : le module '{module_id}' n'est pas activé sur votre compte.",
                    "module_id": module_id,
                    "requires_subscription": True,
                }), 403

            request.ai_subscription = sub
            return f(*args, **kwargs)
        return decorated_function
    return decorator


# ============================================================
# ROUTES DU BLUEPRINT
# ============================================================

def init_ai_blueprint(require_artisan_func, services=None):
    """Initialise le Blueprint en injectant le décorateur require_artisan du backend.
    services : fonctions d'envoi existantes de agent.py {send_sms, send_whatsapp, send_email}."""

    @ai_bp.route("/modules", methods=["GET"])
    @require_artisan_func
    def get_modules():
        """Retourne la liste des modules avec le statut d'activation pour l'artisan connecté."""
        artisan_id = request.artisan_id

        # Récupère tous les abonnements actifs de l'artisan
        active_subs = {
            s.module_id: s
            for s in ArtisanAISubscription.query.filter_by(artisan_id=artisan_id).all()
        }

        result = []
        for mod_id, mod in MODULES_CATALOG.items():
            sub = active_subs.get(mod_id)
            is_active = sub.is_active() if sub else False
            result.append({
                "id": mod_id,
                "name": mod["name"],
                "short_desc": mod["short_desc"],
                "icon": mod["icon"],
                "price_eur": get_module_price_eur(mod_id),
                "is_active": is_active,
                "features": mod["features"],
                "subscription": sub.to_dict() if sub else None,
            })

        return jsonify({"modules": result})


    @ai_bp.route("/me", methods=["GET"])
    @require_artisan_func
    def get_ai_profile():
        """Retourne l'état du profil IA de l'artisan et ses droits d'accès."""
        artisan_id = request.artisan_id
        artisan = db.session.get(Artisan, artisan_id)
        if not artisan:
            return jsonify({"error": "Artisan introuvable."}), 404

        subs = ArtisanAISubscription.query.filter_by(artisan_id=artisan_id).all()
        active_modules = [s.module_id for s in subs if s.is_active()]

        return jsonify({
            "artisan_id": artisan.id,
            "nom_entreprise": artisan.nom_entreprise or artisan.nom,
            "email": artisan.email,
            "active_modules": active_modules,
            "total_active_modules": len(active_modules),
        })


    @ai_bp.route("/checkout-session", methods=["POST"])
    @require_artisan_func
    def create_checkout_session():
        """Crée une session Stripe Checkout pour souscrire à un module individuel."""
        data = request.get_json(silent=True) or {}
        module_id = data.get("module_id", "").strip()

        if module_id not in MODULES_CATALOG:
            return jsonify({"error": f"Module '{module_id}' inconnu."}), 400

        artisan_id = request.artisan_id
        artisan = db.session.get(Artisan, artisan_id)
        if not artisan:
            return jsonify({"error": "Artisan introuvable."}), 404

        # Vérifier si l'artisan n'a pas déjà un abonnement actif
        existing_sub = ArtisanAISubscription.query.filter_by(
            artisan_id=artisan_id, module_id=module_id, status="active"
        ).first()
        if existing_sub and existing_sub.is_active():
            return jsonify({
                "error": "Vous disposez déjà d'un abonnement actif pour ce module.",
                "already_active": True,
            }), 400

        price_id = get_stripe_price_id(module_id)
        frontend_url = os.environ.get("FRONTEND_URL", "https://batiswift.com").rstrip("/")

        success_url = f"{frontend_url}/app-ai/index.html?sub_success=1&module={module_id}"
        cancel_url = f"{frontend_url}/app-ai/index.html?sub_canceled=1&module={module_id}"

        try:
            session_params = {
                "payment_method_types": ["card"],
                "mode": "subscription",
                "customer_email": artisan.email if not artisan.stripe_customer_id else None,
                "customer": artisan.stripe_customer_id or None,
                "success_url": success_url,
                "cancel_url": cancel_url,
                "metadata": {
                    "type": "ai_module",
                    "module_id": module_id,
                    "artisan_id": str(artisan.id),
                },
                "subscription_data": {
                    "metadata": {
                        "type": "ai_module",
                        "module_id": module_id,
                        "artisan_id": str(artisan.id),
                    }
                },
            }

            if price_id:
                session_params["line_items"] = [{"price": price_id, "quantity": 1}]
            else:
                # Mode tarif dynamique si Price ID non préconfiguré dans Stripe Dashboard
                price_eur = get_module_price_eur(module_id)
                mod_name = MODULES_CATALOG[module_id]["name"]
                session_params["line_items"] = [{
                    "price_data": {
                        "currency": "eur",
                        "product_data": {
                            "name": f"BâtiSwift AI — {mod_name}",
                            "description": MODULES_CATALOG[module_id]["short_desc"],
                            "metadata": {"type": "ai_module", "module_id": module_id},
                        },
                        "unit_amount": price_eur * 100,
                        "recurring": {"interval": "month"},
                    },
                    "quantity": 1,
                }]

            checkout_session = stripe.checkout.Session.create(**session_params)
            return jsonify({
                "checkout_url": checkout_session.url,
                "session_id": checkout_session.id,
                "module_id": module_id,
            })

        except Exception as exc:
            logger.exception("Erreur création session Stripe Checkout module %s: %s", module_id, exc)
            return jsonify({"error": f"Erreur lors de l'initialisation du paiement Stripe: {str(exc)}"}), 500


    # ============================================================
    # ENDPOINTS DE VÉRIFICATION DE STATUT PAR MODULE
    # Utilisés par les interfaces de chaque module pour vérifier l'accès
    # ============================================================
    for mod_key in MODULES_CATALOG.keys():
        def make_status_view(m_key):
            @require_artisan_func
            @require_ai_module(m_key)
            def view():
                return jsonify({
                    "status": "ready",
                    "module_id": m_key,
                    "module_name": MODULES_CATALOG[m_key]["name"],
                    "access_granted": True,
                })
            return view

        ai_bp.add_url_rule(
            f"/{mod_key}/status",
            endpoint=f"module_{mod_key}_status",
            view_func=make_status_view(mod_key),
            methods=["GET"],
        )

    # Routes métier des 5 modules (analyses, chantiers, factures, avenants, relances)
    register_module_routes(ai_bp, require_artisan_func, require_ai_module, services)

    return ai_bp

