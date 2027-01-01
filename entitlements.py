"""Registre central des abonnements et des droits (source de vérité unique).

Ce module porte :
- le catalogue des offres (PlanDefinition) ;
- les droits effectifs des artisans (Entitlement) et leur traçabilité
  (SubscriptionEvent) ;
- les fonctions pures de calcul (report des jours Laz, limite de membres) ;
- l'API interne ecosysteme et le catalogue public des plans.

Les tables historiques (Artisan.plan/subscription_active, ProSubscription)
demeurent des sources d'evenements Stripe, mais AUCUNE decision de droits ne
les consulte plus directement : le registre est l'unique source de verite.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from flask import jsonify, request

from database import Artisan, ArtisanAISubscription, db
from pro_models import LazConnection, ProSubscription


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ============================================================
# CATALOGUE DES OFFRES (donnees pures, configurables par env)
# ============================================================

# Variables d'environnement portant les price IDs Stripe par offre.
_PLAN_PRICE_ENV_VARS = {
    "laz_solo": "STRIPE_PRICE_LAZ_SOLO",
    "laz_equipe": "STRIPE_PRICE_LAZ_EQUIPE",
    "pro_independant": "STRIPE_PRICE_PRO_INDEPENDANT",
    "pro_equipe": "STRIPE_PRICE_PRO_EQUIPE",
}
# Retained only to identify existing legacy subscriptions; never used for new sales.
LEGACY_PRICE_ENV_VAR = "STRIPE_PRICE_BATISWIFT_PRO"
_BILLING_ENABLED_ENV_VAR = "BILLING_CHECKOUT_ENABLED"


def _billing_checkout_enabled():
    return os.environ.get(_BILLING_ENABLED_ENV_VAR, "").strip().lower() == "true"


def _configured_price_id(plan_code):
    env_var = _PLAN_PRICE_ENV_VARS.get(plan_code)
    if not env_var:
        return None
    value = os.environ.get(env_var, "").strip()
    if not re.fullmatch(r"price_[A-Za-z0-9]+", value):
        return None
    return value


def _plan_is_for_sale(plan_code, price_cents):
    return bool(
        _billing_checkout_enabled()
        and price_cents is not None
        and _configured_price_id(plan_code)
    )


def _configured_price_cents(env_var):
    try:
        amount = int(os.environ.get(env_var, "").strip())
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def catalogue_definitions():
    """Catalogue pur des offres. Relit la configuration env a chaque appel.

    Les offres Laz restent sans montant par défaut. Elles ne deviennent
    commercialisables qu'avec un montant mensuel positif validé, leur Price ID
    spécifique et l'activation explicite du checkout.
    """
    try:
        laz_equipe_max_users = int(os.environ.get("LAZ_EQUIPE_MAX_USERS", "") or 0)
    except (TypeError, ValueError):
        laz_equipe_max_users = 0
    if laz_equipe_max_users <= 0:
        laz_equipe_max_users = 5
    laz_solo_price_cents = _configured_price_cents("LAZ_SOLO_PRICE_CENTS")
    laz_equipe_price_cents = _configured_price_cents("LAZ_EQUIPE_PRICE_CENTS")
    return [
        {
            "code": "marketplace",
            "name": "Marketplace",
            "description": (
                "Acces marketplace seul : gratuite ou achat de leads a l'unite."
            ),
            "price_cents": None,
            "currency": "eur",
            "interval": None,
            "max_users": None,
            "includes_laz": False,
            "includes_pro": False,
            "active_for_sale": False,
        },
        {
            "code": "laz_solo",
            "name": "Laz Solo",
            "description": "Offre Laz Solo. Tarif mensuel à confirmer.",
            "price_cents": laz_solo_price_cents,
            "currency": "eur",
            "interval": "month",
            "max_users": 1,
            "includes_laz": True,
            "includes_pro": False,
            "active_for_sale": _plan_is_for_sale(
                "laz_solo", laz_solo_price_cents
            ),
        },
        {
            "code": "laz_equipe",
            "name": "Laz Equipe",
            "description": "Offre Laz Équipe. Tarif mensuel à confirmer.",
            "price_cents": laz_equipe_price_cents,
            "currency": "eur",
            "interval": "month",
            "max_users": laz_equipe_max_users,
            "includes_laz": True,
            "includes_pro": False,
            "active_for_sale": _plan_is_for_sale(
                "laz_equipe", laz_equipe_price_cents
            ),
        },
        {
            "code": "pro_independant",
            "name": "Pro Independant",
            "description": (
                "Agent IA Pro + Laz, 1 utilisateur."
            ),
            "price_cents": 1999,
            "currency": "eur",
            "interval": "month",
            "max_users": 1,
            "includes_laz": True,
            "includes_pro": True,
            "active_for_sale": _plan_is_for_sale("pro_independant", 1999),
        },
        {
            "code": "pro_equipe",
            "name": "Pro Equipe",
            "description": (
                "Agent IA Pro + Laz, jusqu'a 10 utilisateurs (proprietaire compris)."
            ),
            "price_cents": 4999,
            "currency": "eur",
            "interval": "month",
            "max_users": 10,
            "includes_laz": True,
            "includes_pro": True,
            "active_for_sale": _plan_is_for_sale("pro_equipe", 4999),
        },
    ]


def catalogue_by_code():
    return {definition["code"]: definition for definition in catalogue_definitions()}


# ============================================================
# MODELES
# ============================================================


class PlanDefinition(db.Model):
    """Definition d'une offre du catalogue (source pour les pages tarifs)."""

    __tablename__ = "plan_definitions"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)
    # Prix en centimes HT ; les montants Laz ne sont définis qu'après validation.
    price_cents = db.Column(db.Integer, nullable=True)
    currency = db.Column(db.String(3), nullable=False, default="eur")
    interval = db.Column(db.String(20), nullable=True)  # "month" pour les abonnements
    max_users = db.Column(db.Integer, nullable=True)
    includes_laz = db.Column(db.Boolean, nullable=False, default=False)
    includes_pro = db.Column(db.Boolean, nullable=False, default=False)
    active_for_sale = db.Column(db.Boolean, nullable=False, default=False)
    # Price ID Stripe mémorisé pour audit ; les nouvelles ventes utilisent
    # uniquement la variable spécifique à chaque offre.
    stripe_price_id = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def to_catalogue_dict(self):
        """Internal catalog representation, including the unadvertised amount."""
        return {
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "price_cents": self.price_cents,
            "currency": self.currency,
            "interval": self.interval,
            "max_users": self.max_users,
            "includes_laz": self.includes_laz,
            "includes_pro": self.includes_pro,
            "active_for_sale": self.active_for_sale,
        }

    def to_public_dict(self):
        """Representation publique : aucun ID ni prix non approuvé n'est exposé."""
        data = self.to_catalogue_dict()
        if not self.active_for_sale:
            data["price_cents"] = None
        return data


class Entitlement(db.Model):
    """Droit effectif d'un artisan dans le registre central.

    right : "laz" | "pro" | "ai_module:<name>".
    plan_source : code d'offre du catalogue ou source d'evenement.
    deferred_until : date a partir de laquelle le droit Laz reporté redevient
    accessible (report des jours Laz non utilises pendant un abonnement Pro).
    """

    __tablename__ = "entitlements"
    __table_args__ = (
        db.Index("idx_entitlement_artisan_right", "artisan_id", "right"),
        db.Index("idx_entitlement_artisan_status", "artisan_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    right = db.Column(db.String(50), nullable=False)
    plan_source = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="active")
    current_period_start = db.Column(db.DateTime, nullable=True)
    current_period_end = db.Column(db.DateTime, nullable=True)
    deferred_until = db.Column(db.DateTime, nullable=True)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    stripe_subscription_id = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )


class SubscriptionEvent(db.Model):
    """Trace d'un evenement sur les abonnements/droits (audit du registre)."""

    __tablename__ = "subscription_events"
    __table_args__ = (
        db.Index("idx_subscription_event_artisan_created", "artisan_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    artisan_id = db.Column(
        db.Integer,
        db.ForeignKey("artisans.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type = db.Column(db.String(50), nullable=False)
    plan_code = db.Column(db.String(50), nullable=True)
    stripe_event_id = db.Column(db.String(255), nullable=True)
    details_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    def details(self):
        try:
            parsed = json.loads(self.details_json or "{}")
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}


# ============================================================
# FONCTIONS PURES (testables sans base de donnees)
# ============================================================


def compute_deferred_laz_days(laz_period_end, pro_start):
    """Jours Laz payes restants au demarrage de l'abonnement Pro.

    Fonction pure. Exemple obligatoire : 15 jours Laz restants + 30 jours Pro
    → le droit Laz reprend 15 jours apres la fin de la periode Pro
    (deferred_until = pro_period_end + 15 jours). Aucun remboursement ni
    prorata : les jours payes non consommes sont simplement reportes.
    """
    if laz_period_end is None or pro_start is None:
        return 0
    delta = laz_period_end - pro_start
    if delta.total_seconds() <= 0:
        return 0
    return max(0, delta.days)


def compute_deferred_until(laz_period_end, pro_period_start, pro_period_end):
    """Date de reprise du droit Laz (Fonction pure) ou None si rien a reporter."""
    days = compute_deferred_laz_days(laz_period_end, pro_period_start)
    if days <= 0 or pro_period_end is None:
        return None
    return pro_period_end + timedelta(days=days)


def _ent_get(entitlement, key, default=None):
    if isinstance(entitlement, dict):
        return entitlement.get(key, default)
    return getattr(entitlement, key, default)


def _entitlement_expired(entitlement, now):
    period_end = _ent_get(entitlement, "current_period_end")
    return period_end is not None and period_end <= now


# Prefixe des droits modules IA dans le registre : "ai_module:<module_id>".
AI_MODULE_RIGHT_PREFIX = "ai_module:"


def ai_module_right(module_id):
    """Droit registre d'un module IA : "ai_module:<module_id>"."""
    return f"{AI_MODULE_RIGHT_PREFIX}{module_id}"


def has_ai_module_right(entitlements, module_id, now=None):
    """Fonction pure : le droit ai_module:<module_id> est actif et non expire.

    Un droit module IA est accessible si son entitlement a le statut
    « active » ET que current_period_end n'est pas atteint a la date
    courante (un period_end None signifie « periode non bornee »).
    """
    now = now or _utcnow()
    right = ai_module_right(module_id)
    for entitlement in entitlements or []:
        if _ent_get(entitlement, "right") != right:
            continue
        if _ent_get(entitlement, "status") != "active":
            continue
        if _entitlement_expired(entitlement, now):
            continue
        return True
    return False


def can_add_member(entitlements, current_members, now=None, catalogue=None):
    """Limite de membres : respect du max_users de l'offre active.

    Fonction pure. Pro Equipe plafonne a 10 utilisateurs (proprietaire
    compris), Pro Independant a 1. current_members compte le proprietaire.
    Retourne True si un membre supplementaire peut etre ajoute.
    """
    now = now or _utcnow()
    catalogue = catalogue or catalogue_by_code()
    max_users = None
    for entitlement in entitlements or []:
        if _ent_get(entitlement, "status") != "active":
            continue
        if _entitlement_expired(entitlement, now):
            continue
        plan_code = _ent_get(entitlement, "plan_source")
        definition = catalogue.get(plan_code) or {}
        plan_max = definition.get("max_users")
        if plan_max:
            max_users = max(max_users or 0, plan_max)
    if max_users is None:
        return False
    return current_members < max_users


# ============================================================
# CATALOGUE : seed + resolution des price IDs Stripe
# ============================================================


def seed_plan_catalogue():
    """Insertion/mise a jour idempotente du catalogue des offres."""
    for definition in catalogue_definitions():
        plan = PlanDefinition.query.filter_by(code=definition["code"]).first()
        if plan is None:
            plan = PlanDefinition(code=definition["code"])
            db.session.add(plan)
        for key, value in definition.items():
            if key != "code":
                setattr(plan, key, value)
        env_var = _PLAN_PRICE_ENV_VARS.get(definition["code"])
        if env_var:
            value = os.environ.get(env_var, "").strip()
            if value:
                plan.stripe_price_id = value
    db.session.commit()


def ensure_catalogue_seeded():
    """Synchronise idempotemment le catalogue avec sa configuration courante.

    Le catalogue en base (PlanDefinition, source de la page tarifs publique
    /api/public/v1/plans) est resynchronise des qu'il diverge du catalogue
    pur (catalogue_definitions, configurable par env) : l'API publique des
    offres et l'API interne des droits (max_users via compute_effective_
    rights, can_add_member) restent ainsi coherentes entre elles. La
    resynchronisation à chaque lecture permet aux changements de configuration
    de disponibilité d'être pris en compte sans redémarrage. L'upsert ne
    supprime aucune donnée.
    """
    pure = {
        definition["code"]: definition for definition in catalogue_definitions()
    }
    stored = {
        plan.code: plan.to_catalogue_dict() for plan in PlanDefinition.query.all()
    }
    if stored != pure:
        seed_plan_catalogue()


def resolve_stripe_price_id(plan_code):
    """Resolve only a plan-specific, syntactically valid environment Price ID.

    Legacy or database values remain stored for audit/history, but are never
    enough to expose or launch a new offer.
    """
    return _configured_price_id(plan_code)


def plan_code_for_price_id(price_id, fallback=None):
    """Map a configured Stripe Price ID to its central plan code."""
    if not price_id:
        return None
    for plan_code in _PLAN_PRICE_ENV_VARS:
        if _configured_price_id(plan_code) == price_id:
            return plan_code
    legacy = os.environ.get(LEGACY_PRICE_ENV_VAR, "").strip()
    if legacy and legacy == price_id:
        return fallback or "pro_independant"
    return None


# ============================================================
# REGISTRE : evenements, derivation, droits effectifs, ecriture unique
# ============================================================


def record_subscription_event(
    artisan_id, event_type, plan_code=None, stripe_event_id=None, details=None
):
    """Trace un evenement du registre (traçabilité SubscriptionEvent)."""
    event = SubscriptionEvent(
        artisan_id=artisan_id,
        event_type=event_type,
        plan_code=plan_code,
        stripe_event_id=stripe_event_id,
        details_json=json.dumps(details or {}, ensure_ascii=False, default=str),
    )
    db.session.add(event)
    return event


def derive_missing_pro_entitlement(artisan_id):
    """Derive a missing entitlement from an active legacy subscription.

    Laz-only subscriptions must remain Laz entitlements; only the combined Pro
    plans create a Pro entitlement. Legacy Artisan.plan fields grant no rights.
    """
    subscription = (
        ProSubscription.query.filter_by(artisan_id=artisan_id, status="active")
        .order_by(ProSubscription.updated_at.desc())
        .first()
    )
    if subscription is None:
        return Entitlement.query.filter_by(
            artisan_id=artisan_id, right="pro"
        ).first()
    plan_code = subscription.plan_code or "pro_independant"
    right = "laz" if plan_code in {"laz_solo", "laz_equipe"} else "pro"
    existing = Entitlement.query.filter_by(
        artisan_id=artisan_id, right=right
    ).first()
    if existing is not None:
        return existing
    entitlement = Entitlement(
        artisan_id=artisan_id,
        right=right,
        plan_source=plan_code,
        status="active",
        current_period_start=subscription.current_period_start,
        current_period_end=subscription.current_period_end,
        cancel_at_period_end=subscription.cancel_at_period_end,
        stripe_subscription_id=subscription.stripe_subscription_id,
    )
    db.session.add(entitlement)
    record_subscription_event(
        artisan_id,
        "entitlement_derived",
        plan_code=entitlement.plan_source,
        details={
            "source": "pro_agent_subscriptions",
            "subscription_id": subscription.id,
        },
    )
    db.session.commit()
    return entitlement


def derive_missing_ai_module_entitlements(artisan_id):
    """Migration des droits IA a la lecture, sans suppression de donnees.

    Si un ArtisanAISubscription actif existe (ancien systeme de vente a la
    carte des modules) mais qu'aucun entitlement ai_module:<name> n'a encore
    ete ecrit, derive l'entitlement depuis cet evenement — meme principe que
    derive_missing_pro_entitlement pour le droit Pro. Les tables historiques
    ne sont pas la source de verite : le registre central (Entitlement) est
    l'unique reference des acces modules IA. Permet aux utilisateurs avec un
    module actif de continuer d'y accessor (non-regression).
    """
    existing_rights = {
        row.right
        for row in Entitlement.query.filter_by(artisan_id=artisan_id).all()
    }
    derived = False
    for sub in ArtisanAISubscription.query.filter_by(
        artisan_id=artisan_id, status="active"
    ).all():
        right = ai_module_right(sub.module_id)
        if right in existing_rights or not sub.is_active():
            continue
        entitlement = Entitlement(
            artisan_id=artisan_id,
            right=right,
            plan_source=sub.module_id,
            status="active",
            current_period_start=sub.date_debut,
            current_period_end=sub.date_fin,
            stripe_subscription_id=sub.stripe_subscription_id,
        )
        db.session.add(entitlement)
        existing_rights.add(right)
        derived = True
        record_subscription_event(
            artisan_id,
            "entitlement_derived",
            plan_code=sub.module_id,
            details={
                "source": "artisan_ai_subscriptions",
                "subscription_id": sub.id,
                "module_id": sub.module_id,
                "right": right,
            },
        )
    if derived:
        db.session.commit()
    return derived


def compute_effective_rights(entitlements, now=None, catalogue=None):
    """Droits effectifs a partir des entitlements (fonction pure).

    Un droit Pro est actif si AU MOINS UN entitlement Pro a le statut
    « active » et n'est pas expire a la date courante (semantique « any »,
    alignee sur has_ai_module_right pour les modules IA) : un second
    entitlement valide ne peut pas etre masque par un premier expire, et le
    resultat ne depend pas de l'ordre de la liste. Pro inclut Laz :
    laz_active est vrai tant que le droit Pro est actif, meme sans
    entitlement Laz autonome. Un droit Laz autonome valide, ou un
    deferred_until futur porte par N'IMPORTE QUEL entitlement Laz (meme non
    actif, ou un second entitlement), maintient laz_active apres
    l'expiration du droit Pro : les jours Laz payes non consommes ne sont
    jamais perdus.
    """
    now = now or _utcnow()
    catalogue = catalogue or catalogue_by_code()
    # Affichage : premier entitlement Pro au statut « active ».
    pro_entitlement = None
    # Decision d'acces : premier entitlement actif ET non expire de chaque
    # droit (semantique « any »).
    pro_valid = None
    laz_valid = None
    # Report Laz : deferred_until le plus lointain, tous entitlements Laz
    # confondus (le report paye reste honore meme sur un entitlement non
    # actif).
    deferred_until = None
    deferred_plan_source = None
    for entitlement in entitlements or []:
        right = _ent_get(entitlement, "right")
        if right == "laz":
            deferred = _ent_get(entitlement, "deferred_until")
            if deferred is not None and (
                deferred_until is None or deferred > deferred_until
            ):
                deferred_until = deferred
                deferred_plan_source = _ent_get(entitlement, "plan_source")
        if _ent_get(entitlement, "status") != "active":
            continue
        if right == "pro":
            if pro_entitlement is None:
                pro_entitlement = entitlement
            if pro_valid is None and not _entitlement_expired(entitlement, now):
                pro_valid = entitlement
        elif right == "laz":
            if laz_valid is None and not _entitlement_expired(entitlement, now):
                laz_valid = entitlement

    pro_active = pro_valid is not None
    laz_period_valid = laz_valid is not None
    laz_deferred_valid = deferred_until is not None and deferred_until > now
    laz_active = pro_active or laz_period_valid or laz_deferred_valid

    plan_code = None
    if pro_active:
        plan_code = _ent_get(pro_valid, "plan_source")
    elif laz_period_valid:
        plan_code = _ent_get(laz_valid, "plan_source")
    elif laz_deferred_valid:
        plan_code = deferred_plan_source
    definition = catalogue.get(plan_code) or {}

    # Periode et resiliation affichees depuis l'entitlement Pro qui decide
    # (celui qui valide le droit s'il est actif, sinon le premier actif).
    period_source = pro_valid if pro_active else pro_entitlement
    current_period_end = (
        _ent_get(period_source, "current_period_end") if period_source else None
    )
    ai_modules = sorted(
        str(_ent_get(entitlement, "right"))[len(AI_MODULE_RIGHT_PREFIX):]
        for entitlement in entitlements or []
        if str(_ent_get(entitlement, "right") or "").startswith(
            AI_MODULE_RIGHT_PREFIX
        )
        and _ent_get(entitlement, "status") == "active"
        and not _entitlement_expired(entitlement, now)
    )
    return {
        "pro_active": pro_active,
        "laz_active": laz_active,
        "laz_deferred_until": deferred_until.isoformat() if deferred_until else None,
        "plan": plan_code,
        "max_users": definition.get("max_users"),
        "current_period_end": (
            current_period_end.isoformat() if current_period_end else None
        ),
        "cancel_at_period_end": bool(
            _ent_get(period_source, "cancel_at_period_end", False)
        )
        if period_source
        else False,
        "ai_modules": ai_modules,
    }


def get_effective_rights(artisan_id, now=None, derive=True):
    """Droits effectifs d'un artisan : l'unique source de verite des decisions.

    A la premiere lecture, derive l'entitlement Pro si un ProSubscription
    actif existe mais qu'aucun entitlement n'a encore ete ecrit, et les
    entitlements ai_module:<name> si des ArtisanAISubscription actifs
    existent sans entitlement correspondant.
    """
    now = now or _utcnow()
    if derive:
        derive_missing_pro_entitlement(artisan_id)
        derive_missing_ai_module_entitlements(artisan_id)
    entitlements = Entitlement.query.filter_by(artisan_id=artisan_id).all()
    return compute_effective_rights(entitlements, now=now)


def upsert_pro_entitlement(
    artisan_id,
    *,
    status,
    plan_code=None,
    period_start=None,
    period_end=None,
    stripe_subscription_id=None,
    cancel_at_period_end=False,
    stripe_event_id=None,
    commit=False,
    now=None,
):
    """Unique ecriture des droits Pro dans le registre.

    Unicite logique : met a jour l'entitlement Pro existant au lieu d'en
    creer un second actif pour le meme artisan (double entitlement pro actif
    impossible, double facturation bloquee au checkout). Tous les appels
    (webhooks Stripe, checkout legacy) passent par cette fonction.

    Quand un abonnement Pro demarre pour un artisan ayant un Laz payant
    actif, applique le report des jours Laz non utilises :
    deferred_until = pro_period_end + jours_restants (trace dans
    SubscriptionEvent). Aucun remboursement ni prorata.
    """
    now = now or _utcnow()
    ensure_catalogue_seeded()
    entitlement = (
        Entitlement.query.filter_by(artisan_id=artisan_id, right="pro")
        .order_by(Entitlement.id)
        .first()
    )
    is_new = entitlement is None
    if is_new:
        entitlement = Entitlement(artisan_id=artisan_id, right="pro")
        db.session.add(entitlement)
    entitlement.plan_source = (
        plan_code or entitlement.plan_source or "pro_independant"
    )
    entitlement.status = status
    if period_start is not None:
        entitlement.current_period_start = period_start
    if period_end is not None:
        entitlement.current_period_end = period_end
    if stripe_subscription_id:
        entitlement.stripe_subscription_id = stripe_subscription_id
    entitlement.cancel_at_period_end = bool(cancel_at_period_end)

    # Unicite logique defensives : au plus un entitlement Pro actif.
    if status == "active":
        for other in Entitlement.query.filter_by(
            artisan_id=artisan_id, right="pro", status="active"
        ).all():
            if other.id != entitlement.id:
                other.status = "canceled"
                record_subscription_event(
                    artisan_id,
                    "pro_deduplicated",
                    plan_code=other.plan_source,
                    details={"kept_entitlement_id": entitlement.id},
                )

    if is_new:
        event_type = "pro_started"
    elif status == "canceled":
        event_type = "pro_canceled"
    else:
        event_type = "pro_updated"
    details = {
        "status": status,
        "plan": entitlement.plan_source,
    }
    if period_end is not None:
        details["current_period_end"] = period_end.isoformat()

    # ─── Report des jours Laz non utilises ─────────────────────
    if status == "active" and period_end is not None:
        laz = Entitlement.query.filter_by(
            artisan_id=artisan_id, right="laz", status="active"
        ).first()
        if laz is not None:
            # Les jours deja reportes sont preserves : on part du max entre
            # la fin de periode Laz et le report existant.
            effective_end = laz.current_period_end
            if laz.deferred_until and (
                effective_end is None or laz.deferred_until > effective_end
            ):
                effective_end = laz.deferred_until
            start = period_start or now
            days = compute_deferred_laz_days(effective_end, start)
            if days > 0:
                new_deferred = period_end + timedelta(days=days)
                if laz.deferred_until != new_deferred:
                    laz.deferred_until = new_deferred
                    record_subscription_event(
                        artisan_id,
                        "laz_deferred",
                        plan_code=laz.plan_source,
                        details={
                            "remaining_days": days,
                            "deferred_until": new_deferred.isoformat(),
                            "pro_period_end": period_end.isoformat(),
                        },
                    )
                    details["laz_deferred_until"] = new_deferred.isoformat()

    record_subscription_event(
        artisan_id,
        event_type,
        plan_code=entitlement.plan_source,
        stripe_event_id=stripe_event_id,
        details=details,
    )
    if commit:
        db.session.commit()
    return entitlement


def upsert_laz_entitlement(
    artisan_id,
    *,
    status,
    plan_code=None,
    period_start=None,
    period_end=None,
    stripe_subscription_id=None,
    cancel_at_period_end=False,
    stripe_event_id=None,
    commit=False,
):
    """Unique write for a standalone Laz subscription in the central registry."""
    entitlement = (
        Entitlement.query.filter_by(artisan_id=artisan_id, right="laz")
        .order_by(Entitlement.id)
        .first()
    )
    is_new = entitlement is None
    if is_new:
        entitlement = Entitlement(artisan_id=artisan_id, right="laz")
        db.session.add(entitlement)
    entitlement.plan_source = plan_code or entitlement.plan_source or "laz_solo"
    entitlement.status = status
    if period_start is not None:
        entitlement.current_period_start = period_start
    if period_end is not None:
        entitlement.current_period_end = period_end
    elif status == "active":
        entitlement.current_period_end = None
    if stripe_subscription_id:
        entitlement.stripe_subscription_id = stripe_subscription_id
    entitlement.cancel_at_period_end = bool(cancel_at_period_end)

    if status == "active":
        for other in Entitlement.query.filter_by(
            artisan_id=artisan_id, right="laz", status="active"
        ).all():
            if other.id != entitlement.id:
                other.status = "canceled"
                record_subscription_event(
                    artisan_id,
                    "laz_deduplicated",
                    plan_code=other.plan_source,
                    details={"kept_entitlement_id": entitlement.id},
                )

    event_type = "laz_started" if is_new else (
        "laz_canceled" if status == "canceled" else "laz_updated"
    )
    details = {"status": status, "plan": entitlement.plan_source}
    if period_end is not None:
        details["current_period_end"] = period_end.isoformat()
    record_subscription_event(
        artisan_id,
        event_type,
        plan_code=entitlement.plan_source,
        stripe_event_id=stripe_event_id,
        details=details,
    )
    if commit:
        db.session.commit()
    return entitlement


def upsert_ai_module_entitlement(
    artisan_id,
    module_id,
    *,
    status,
    period_start=None,
    period_end=None,
    stripe_subscription_id=None,
    cancel_at_period_end=False,
    stripe_event_id=None,
    commit=False,
    now=None,
):
    """Unique ecriture des droits ai_module:<name> dans le registre.

    Miroir de upsert_pro_entitlement pour les modules IA vendus a la carte.
    Unicite logique : met a jour l'entitlement du module existant au lieu
    d'en creer un second actif. Tous les appels (webhooks Stripe) passent
    par cette fonction, avec traçabilite SubscriptionEvent.

    Quand le statut repasse a « active » sans periode connue (rea
    aboonnement apres resiliation), l'ancienne date de fin passee est
    effacee pour ne pas bloquer l'acces : le registre suit la meme regle
    que ArtisanAISubscription.date_fin.
    """
    now = now or _utcnow()
    right = ai_module_right(module_id)
    entitlement = (
        Entitlement.query.filter_by(artisan_id=artisan_id, right=right)
        .order_by(Entitlement.id)
        .first()
    )
    is_new = entitlement is None
    if is_new:
        entitlement = Entitlement(artisan_id=artisan_id, right=right)
        db.session.add(entitlement)
    entitlement.plan_source = module_id
    entitlement.status = status
    if period_start is not None:
        entitlement.current_period_start = period_start
    if period_end is not None:
        entitlement.current_period_end = period_end
    elif status == "active":
        # Réabonnement : une ancienne date_fin passee ne doit plus bloquer.
        entitlement.current_period_end = None
    if stripe_subscription_id:
        entitlement.stripe_subscription_id = stripe_subscription_id
    entitlement.cancel_at_period_end = bool(cancel_at_period_end)

    if is_new:
        event_type = "ai_module_started"
    elif status == "canceled":
        event_type = "ai_module_canceled"
    else:
        event_type = "ai_module_updated"
    details = {"status": status, "module_id": module_id, "right": right}
    if period_end is not None:
        details["current_period_end"] = period_end.isoformat()

    record_subscription_event(
        artisan_id,
        event_type,
        plan_code=module_id,
        stripe_event_id=stripe_event_id,
        details=details,
    )
    if commit:
        db.session.commit()
    return entitlement


def ai_module_access(artisan_id, module_id, now=None, derive=True):
    """Decision d'acces REGISTRE-ONLY pour un module IA.

    Le droit doit exister dans le registre (Entitlement
    ai_module:<module_id>) avec le statut « active » et ne pas etre
    expire a la date courante. ArtisanAISubscription n'est consulte
    qu'a la derivation des droits historiques a la premiere lecture ;
    il ne decide plus d'acces. Refus clair (403 cote route) si le droit
    est absent, non actif ou expire.
    """
    now = now or _utcnow()
    if derive:
        derive_missing_ai_module_entitlements(artisan_id)
    entitlements = Entitlement.query.filter_by(
        artisan_id=artisan_id, right=ai_module_right(module_id)
    ).all()
    return has_ai_module_right(entitlements, module_id, now=now)


def get_active_ai_modules(artisan_id, now=None, derive=True):
    """Modules IA actifs d'un artisan selon le registre (noms tries)."""
    now = now or _utcnow()
    if derive:
        derive_missing_ai_module_entitlements(artisan_id)
    modules = []
    for entitlement in Entitlement.query.filter_by(artisan_id=artisan_id).all():
        right = str(_ent_get(entitlement, "right") or "")
        if not right.startswith(AI_MODULE_RIGHT_PREFIX):
            continue
        if _ent_get(entitlement, "status") != "active":
            continue
        if _entitlement_expired(entitlement, now):
            continue
        modules.append(right[len(AI_MODULE_RIGHT_PREFIX):])
    return sorted(modules)


# ============================================================
# API : catalogue public + endpoint interne ecosysteme
# ============================================================


def register_entitlement_routes(app, user_rate_limit=None):
    """Enregistre le catalogue public des plans et l'API interne ecosysteme."""
    user_rate_limit = user_rate_limit or (lambda _limit: lambda view: view)

    @app.get("/api/public/v1/plans")
    @user_rate_limit("60 per hour")
    def public_plan_catalogue():
        """Catalogue public des offres pour les pages tarifs.

        Les offres Laz remontent avec price_cents null et active_for_sale
        false : leur prix n'est pas fixe, aucun prix n'est invente.
        """
        ensure_catalogue_seeded()
        plans = PlanDefinition.query.order_by(PlanDefinition.id).all()
        return jsonify({"plans": [plan.to_public_dict() for plan in plans]})

    @app.get("/api/internal/v1/entitlements")
    def internal_entitlements():
        """Droits effectifs d'un artisan, reserve au serveur ecosysteme.

        Protection par en-tete X-Ecosystem-Key compare a ECOSYSTEM_API_KEY
        (secrets.compare_digest) : 401 si absente/incorrecte, 503 si la cle
        n'est pas configuree (fail-closed, notamment en production).

        L'artisan est désigné par `artisan_id`, par `laz_company_id` via la
        connexion déléguée existante, ou par le couple Auth0 vérifié
        `auth0_issuer`/`auth0_sub`. Aucun jeton Lazy n'est exposé.
        """
        expected = os.environ.get("ECOSYSTEM_API_KEY", "").strip()
        if not expected:
            return jsonify({"error": "Cle ecosysteme non configuree."}), 503
        provided = request.headers.get("X-Ecosystem-Key", "")
        if not provided or not secrets.compare_digest(provided, expected):
            return jsonify({"error": "Cle ecosysteme invalide."}), 401
        raw_artisan_id = (request.args.get("artisan_id") or "").strip()
        raw_laz_company_id = (request.args.get("laz_company_id") or "").strip()
        raw_auth0_issuer = (request.args.get("auth0_issuer") or "").strip()
        raw_auth0_sub = (request.args.get("auth0_sub") or "").strip()
        identity_requested = bool(raw_auth0_issuer or raw_auth0_sub)
        if identity_requested and not (raw_auth0_issuer and raw_auth0_sub):
            return jsonify({
                "error": "auth0_issuer et auth0_sub doivent être fournis ensemble."
            }), 400
        selector_count = sum(
            bool(value)
            for value in (raw_artisan_id, raw_laz_company_id, identity_requested)
        )
        if selector_count != 1:
            return jsonify({
                "error": (
                    "Fournissez un seul sélecteur : artisan_id, laz_company_id "
                    "ou identité Auth0."
                )
            }), 400

        if raw_artisan_id:
            if not raw_artisan_id.isdigit():
                return jsonify({"error": "artisan_id entier requis."}), 400
            artisan_id = int(raw_artisan_id)
            if db.session.get(Artisan, artisan_id) is None:
                return jsonify({"error": "Artisan introuvable."}), 404
        elif raw_laz_company_id:
            connection = LazConnection.query.filter_by(
                laz_company_id=raw_laz_company_id
            ).first()
            if connection is None:
                return jsonify({"error": "Connexion Lazy introuvable."}), 404
            artisan_id = connection.artisan_id
        elif identity_requested:
            artisan = Artisan.query.filter_by(
                auth0_issuer=raw_auth0_issuer,
                auth0_sub=raw_auth0_sub,
            ).first()
            if artisan is None:
                return jsonify({"error": "Identité BâtiSwift introuvable."}), 404
            artisan_id = artisan.id
        else:
            return jsonify(
                {
                    "error": (
                        "artisan_id, laz_company_id ou identité Auth0 requis."
                    )
                }
            ), 400
        rights = get_effective_rights(artisan_id)
        from company_ecosystem_routes import _team_grants_for_artisan
        from team_entitlements import resolve_combined_rights

        combined = resolve_combined_rights(
            rights, _team_grants_for_artisan(artisan_id)
        )
        return jsonify({"artisan_id": artisan_id, **combined})
