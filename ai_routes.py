"""
BâtiSwift — ai_routes.py
Blueprint dédié à l'Espace Privé BâtiSwift AI.
Gère les 5 modules IA vendus à la carte de manière indépendante.
Isolation multi-tenant stricte par artisan_id extrait du JWT validé.
"""
import os
import json
import logging
from functools import wraps
from flask import Blueprint, request, jsonify
import stripe

from database import db, Artisan, ArtisanAISubscription
from entitlements import ai_module_access, get_active_ai_modules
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
    """Vérifie que l'artisan authentifié possède un droit actif pour le module demandé.

    Décision d'accès REGISTRE-ONLY : l'entitlement `ai_module:<module_id>`
    du registre central doit être « active » et non expiré à la date
    courante. ArtisanAISubscription reste synchronisé par les webhooks
    pour les autres lecteurs, mais ne décide plus d'accès.
    Dépend de request.artisan_id (injecté par @require_artisan).
    L'accès est refusé côté serveur (403) si le droit est absent/expiré.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            artisan_id = getattr(request, "artisan_id", None)
            if not artisan_id:
                return jsonify({"error": "Authentification requise."}), 401

            # Décision d'accès : registre central uniquement.
            if not ai_module_access(artisan_id, module_id):
                return jsonify({
                    "error": f"Accès refusé : le module '{module_id}' n'est pas activé sur votre compte.",
                    "module_id": module_id,
                    "requires_subscription": True,
                }), 403

            # ArtisanAISubscription reste synchronisé pour les autres lecteurs.
            request.ai_subscription = (
                ArtisanAISubscription.query
                .filter_by(artisan_id=artisan_id, module_id=module_id, status="active")
                .first()
            )
            return f(*args, **kwargs)
        return decorated_function
    return decorator


# ============================================================
# ROUTES DU BLUEPRINT
# ============================================================

def init_ai_blueprint(require_artisan_func, services=None):
    """Initialise le Blueprint en injectant le décorateur require_artisan du backend.
    services : fonctions d'envoi existantes de agent.py {send_sms, send_whatsapp, send_email}."""
    user_rate_limit = (services or {}).get("user_rate_limit", lambda _limit: lambda f: f)

    @ai_bp.route("/modules", methods=["GET"])
    @user_rate_limit("60 per hour")
    @require_artisan_func
    def get_modules():
        """Retourne la liste des modules avec le statut d'activation pour l'artisan connecté."""
        artisan_id = request.artisan_id

        # Statut d'activation selon le registre central (droits effectifs).
        active_module_ids = set(get_active_ai_modules(artisan_id))
        # Abonnements conserves pour le détail affiché (synchronisés par webhooks).
        active_subs = {
            s.module_id: s
            for s in ArtisanAISubscription.query.filter_by(artisan_id=artisan_id).all()
        }

        result = []
        for mod_id, mod in MODULES_CATALOG.items():
            sub = active_subs.get(mod_id)
            is_active = mod_id in active_module_ids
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


    @ai_bp.route("/catalog", methods=["GET"])
    def get_public_catalog():
        """Catalogue public des modules IA (sans authentification).
        Utilisé par /tarifs.html pour afficher les prix à jour.
        Ne contient aucune donnée personnelle : uniquement le contenu
        statique du MODULES_CATALOG, avec le prix effectif (override env
        appliqué s'il existe).
        """
        modules = []
        for mod_id, mod in MODULES_CATALOG.items():
            modules.append({
                "id": mod_id,
                "name": mod["name"],
                "short_desc": mod["short_desc"],
                "icon": mod["icon"],
                "price_eur": get_module_price_eur(mod_id),
                "features": mod["features"],
            })
        return jsonify({"modules": modules})


    @ai_bp.route("/me", methods=["GET"])
    @user_rate_limit("60 per hour")
    @require_artisan_func
    def get_ai_profile():
        """Retourne l'état du profil IA de l'artisan et ses droits d'accès."""
        artisan_id = request.artisan_id
        artisan = db.session.get(Artisan, artisan_id)
        if not artisan:
            return jsonify({"error": "Artisan introuvable."}), 404

        # Modules actifs selon le registre central (droits effectifs).
        active_modules = get_active_ai_modules(artisan_id)

        return jsonify({
            "artisan_id": artisan.id,
            "nom_entreprise": artisan.nom_entreprise or artisan.nom,
            "email": artisan.email,
            "active_modules": active_modules,
            "total_active_modules": len(active_modules),
        })


    @ai_bp.route("/checkout-session", methods=["POST"])
    @user_rate_limit("10 per hour")
    @require_artisan_func
    def create_checkout_session():
        """Crée une session Stripe Checkout pour un ou plusieurs modules IA.

        Rétrocompatibilité : accepte `module_id` (string, ancien format)
        OU `module_ids` (liste, nouveau format).
        Les modules déjà actifs pour l'artisan sont automatiquement retirés
        de la sélection ; si la sélection devient vide, on renvoie une
        erreur explicite plutôt que d'ouvrir un checkout inutile.
        """
        if not stripe.api_key:
            return jsonify({"error": "Stripe n'est pas configuré."}), 503

        data = request.get_json(silent=True) or {}

        # Compatibilité rétroactive : module_id (str) OU module_ids (list)
        raw = data.get("module_ids")
        if raw is None:
            single = str(data.get("module_id", "")).strip()
            raw = [single] if single else []
        elif isinstance(raw, str):
            raw = [raw]
        elif not isinstance(raw, list):
            raw = []

        # Nettoyage : suppression des vides + dédoublonnage en conservant l'ordre
        module_ids = []
        for item in raw:
            m = str(item).strip()
            if m and m not in module_ids:
                module_ids.append(m)

        if not module_ids:
            return jsonify({"error": "Aucun module sélectionné."}), 400

        unknown = [m for m in module_ids if m not in MODULES_CATALOG]
        if unknown:
            return jsonify({
                "error": f"Module(s) inconnu(s) : {', '.join(unknown)}."
            }), 400

        artisan_id = request.artisan_id
        artisan = db.session.get(Artisan, artisan_id)
        if not artisan:
            return jsonify({"error": "Artisan introuvable."}), 404

        # Retirer les modules déjà actifs : on ne veut pas refacturer
        active_ids = {
            sub.module_id
            for sub in ArtisanAISubscription.query.filter_by(
                artisan_id=artisan_id, status="active"
            ).all()
            if sub.is_active()
        }
        skipped = [m for m in module_ids if m in active_ids]
        module_ids = [m for m in module_ids if m not in active_ids]

        if not module_ids:
            return jsonify({
                "error": "Vous êtes déjà abonné à tous les modules sélectionnés.",
                "already_active": skipped,
            }), 400

        if skipped:
            logger.info(
                "Checkout IA : modules déjà actifs ignorés %s (artisan_id=%s)",
                skipped, artisan_id,
            )

        frontend_url = os.environ.get(
            "FRONTEND_URL", "https://batiswift.com"
        ).rstrip("/")
        success_url = (
            f"{frontend_url}/app-ai/index.html?"
            f"sub_success=1&modules={','.join(module_ids)}"
        )
        cancel_url = f"{frontend_url}/app-ai/index.html?sub_canceled=1"

        # Construction des lignes Stripe.
        # - Si un Price ID est configuré (env), on l'utilise : produit Stripe
        #   durable, comptabilité propre, pas de doublons.
        # - Sinon on bascule en price_data dynamique : utile en test, mais
        #   Stripe crée un nouveau Price à chaque session (acceptable en dev).
        line_items = []
        for module_id in module_ids:
            price_id = get_stripe_price_id(module_id)
            if price_id:
                line_items.append({"price": price_id, "quantity": 1})
            else:
                price_eur = get_module_price_eur(module_id)
                mod = MODULES_CATALOG[module_id]
                line_items.append({
                    "price_data": {
                        "currency": "eur",
                        "product_data": {
                            "name": f"BâtiSwift AI — {mod['name']}",
                            "description": mod["short_desc"],
                            "metadata": {
                                "type": "ai_module",
                                "module_id": module_id,
                            },
                        },
                        "unit_amount": price_eur * 100,
                        "recurring": {"interval": "month"},
                    },
                    "quantity": 1,
                })

        metadata = {
            "type": "ai_module",
            "module_ids": json.dumps(module_ids),
            "artisan_id": str(artisan.id),
        }
        # Compat webhook legacy : si un seul module, on duplique module_id
        if len(module_ids) == 1:
            metadata["module_id"] = module_ids[0]

        session_params = {
            "payment_method_types": ["card"],
            "mode": "subscription",
            "line_items": line_items,
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": metadata,
            "subscription_data": {"metadata": metadata},
        }

        # Stripe refuse customer + customer_email simultanément.
        # On privilégie le customer existant (cohérence de facturation),
        # sinon on passe l'email pour que Stripe crée le customer.
        if artisan.stripe_customer_id:
            session_params["customer"] = artisan.stripe_customer_id
        else:
            session_params["customer_email"] = artisan.email

        try:
            checkout_session = stripe.checkout.Session.create(**session_params)
            logger.info(
                "Checkout IA créé : modules=%s artisan_id=%s session=%s",
                module_ids, artisan.id, checkout_session.id,
            )
            return jsonify({
                "checkout_url": checkout_session.url,
                "session_id": checkout_session.id,
                "module_ids": module_ids,
                "module_id": module_ids[0] if len(module_ids) == 1 else None,
                "total_eur": sum(
                    get_module_price_eur(m) for m in module_ids
                ),
                "skipped_already_active": skipped,
            })
        except Exception as exc:
            # On ne renvoie JAMAIS str(exc) au client : cela pourrait exposer
            # des détails Stripe (clé tronquée, ID produit, etc.).
            logger.exception(
                "Erreur création session Stripe Checkout modules %s: %s",
                module_ids, exc,
            )
            return jsonify({
                "error": (
                    "Erreur lors de l'initialisation du paiement Stripe. "
                    "Réessayez ou contactez le support."
                )
            }), 500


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

