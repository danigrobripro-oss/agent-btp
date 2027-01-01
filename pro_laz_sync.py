"""Synchronisation en LECTURE des modules IA Pro depuis l'API Laz (chantier 3).

Réutilise la LazConnection persistante (jeton délégué chiffré Fernet), les
scopes Laz et les connecteurs de laz_connector. AUCUNE ÉCRITURE n'est
effectuée ici : les écritures Laz restent portées exclusivement par
ProPendingAction et la confirmation humaine
(/api/pro/v1/actions/<id>/confirm), sans double gestion métier.

Carte des modules :
- devis / qualification      -> quotes (scope quotes:read)
- chantier / projects        -> projects (scope projects:read)
- achats                     -> purchases, expenses, invoices
- travaux supplémentaires     -> quotes (devis Laz)
- coordination               -> tasks, contacts
- dashboard / profitability  -> dashboard/summary + projects/<id>/profitability
- documents                  -> métadonnées uniquement (scope documents:read,
  GET /api/v1/documents, aucun fichier binaire copié côté Pro).

Mapping centimes/unités : Laz transporte les montants en unités EUR
(ex. "125.50") ; Pro stocke des centimes (int). Chaque champ monétaire
conserve sa valeur d'origine (unité Laz) et reçoit un variant
`<champ>_cents` en centimes. Les quantités (qty) restent en unités Laz.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from ai_utils import to_cents
from database import db
from laz_connector import (
    LazConnectorError,
    LazDelegatedToken,
    decrypt_delegated_token,
    encrypt_delegated_token,
    laz_get_dashboard_summary,
    laz_get_profitability,
    laz_list_contacts,
    laz_list_documents,
    laz_list_expenses,
    laz_list_invoices,
    laz_list_projects,
    laz_list_purchases,
    laz_list_quotes,
    laz_list_tasks,
    refresh_laz_token,
)
from pro_models import LazConnection

logger = logging.getLogger("batiswift.pro.laz_sync")

# ---------------------------------------------------------------------------
# Mapping centimes / unités
# ---------------------------------------------------------------------------

# Champs monétaires Laz transportés en unités EUR.
_MONEY_KEYS = frozenset({
    "amount",
    "total",
    "total_ht",
    "total_ttc",
    "unit_price",
    "montant",
    "montant_ht",
    "montant_ttc",
    # Rentabilité (GET /projects/<id>/profitability)
    "revenue",
    "costs",
    "margin",
    "profit",
})


def _is_money_key(key: str) -> bool:
    return key in _MONEY_KEYS or key.endswith(("_ht", "_ttc"))


def normalize_laz_item(item, fields=None):
    """Projette un objet Laz sur les champs du module Pro.

    - `fields` : champs à conserver (None = tous les champs de l'objet) ;
    - les champs monétaires gardent leur unité Laz d'origine et reçoivent
      un variant `<champ>_cents` en centimes (int) via to_cents ;
    - les quantités (qty) et les autres unités restent inchangées.
    """
    if not isinstance(item, dict):
        return {"value": item}
    source = item if fields is None else {
        field: item[field] for field in fields if field in item
    }
    mapped = {}
    for key, value in source.items():
        mapped[key] = value
        if _is_money_key(key):
            cents = to_cents(value)
            if cents is not None:
                mapped[f"{key}_cents"] = cents
    return mapped


_QUOTE_LINE_FIELDS = ("line_type", "description", "qty", "unit", "unit_price")


def _normalize_lines(lines):
    if not isinstance(lines, list):
        return lines
    return [normalize_laz_item(line, _QUOTE_LINE_FIELDS) for line in lines]


def _map_project(item):
    return normalize_laz_item(item, (
        "id", "name", "status", "project_type", "address", "client_id",
        "start_date", "end_date", "progress",
    ))


def _map_quote(item):
    mapped = normalize_laz_item(item, (
        "id", "reference", "object", "status", "project_id", "client_id",
        "valid_until", "notes", "total_ht", "total_ttc",
    ))
    if isinstance(item, dict) and "lines" in item:
        mapped["lines"] = _normalize_lines(item["lines"])
    return mapped


def _map_invoice(item):
    mapped = normalize_laz_item(item, (
        "id", "reference", "object", "status", "project_id", "quote_id",
        "invoice_type", "issued_at", "due_date", "total_ht", "total_ttc",
    ))
    if isinstance(item, dict) and "lines" in item:
        mapped["lines"] = _normalize_lines(item["lines"])
    return mapped


def _map_purchase(item):
    return normalize_laz_item(item, (
        "id", "reference", "description", "supplier_id", "project_id",
        "qty", "unit", "amount", "status", "purchase_date",
    ))


def _map_expense(item):
    return normalize_laz_item(item, (
        "id", "project_id", "supplier_id", "category", "label",
        "amount", "expense_date", "note",
    ))


def _map_task(item):
    return normalize_laz_item(item, (
        "id", "project_id", "assignee_id", "title", "task_date",
        "task_type", "priority", "status", "notes",
    ))


def _map_contact(item):
    return normalize_laz_item(item, (
        "id", "name", "company_name", "contact_type", "email", "phone",
        "address",
    ))


def _map_document(item):
    """Métadonnées documentaires Laz (aucun binaire copié côté Pro)."""
    return normalize_laz_item(item, (
        "id", "name", "doc_type", "source", "mime_type", "size_bytes",
        "external_url", "links", "created_at", "updated_at",
    ))


def _map_passthrough(item):
    """Dashboard / rentabilité : tous les champs scalaires, montants en cents."""
    return normalize_laz_item(item)


_MAPPERS = {
    "project": _map_project,
    "quote": _map_quote,
    "invoice": _map_invoice,
    "purchase": _map_purchase,
    "expense": _map_expense,
    "task": _map_task,
    "contact": _map_contact,
    "document": _map_document,
    "dashboard": _map_passthrough,
    "profitability": _map_passthrough,
}

# ---------------------------------------------------------------------------
# Carte modules Pro -> lectures Laz (scopes requis)
# ---------------------------------------------------------------------------

# Chaque read : (nom, scope requis, fonction connecteur, clé de mapping).
LAZ_SYNC_MODULES = {
    "devis": {
        "label": "Devis & qualification",
        "reads": (
            ("quotes", "quotes:read", laz_list_quotes, "quote"),
        ),
    },
    "chantier": {
        "label": "Chantiers / projets Laz",
        "reads": (
            ("projects", "projects:read", laz_list_projects, "project"),
        ),
    },
    "achats": {
        "label": "Achats, dépenses & factures",
        "reads": (
            ("purchases", "purchases:read", laz_list_purchases, "purchase"),
            ("expenses", "finance:read", laz_list_expenses, "expense"),
            ("invoices", "invoices:read", laz_list_invoices, "invoice"),
        ),
    },
    "travaux_sup": {
        "label": "Travaux supplémentaires (devis Laz)",
        "reads": (
            ("quotes", "quotes:read", laz_list_quotes, "quote"),
        ),
    },
    "coordination": {
        "label": "Coordination : tâches & contacts",
        "reads": (
            ("tasks", "tasks:read", laz_list_tasks, "task"),
            ("contacts", "contacts:read", laz_list_contacts, "contact"),
        ),
    },
    "dashboard": {
        "label": "Dashboard & rentabilité",
        "reads": (
            ("dashboard", "dashboard:read", laz_get_dashboard_summary, "dashboard"),
        ),
        # Rentabilité par chantier : nécessite projects:read (liste des
        # chantiers) ET profitability:read (GET /projects/<id>/profitability).
        "profitability": {
            "scope": "profitability:read",
            "projects_scope": "projects:read",
            "max_projects": 5,
        },
    },
    "documents": {
        "label": "Documents professionnels",
        "reads": (
            ("documents", "documents:read", laz_list_documents, "document"),
        ),
    },
}

# Conservé vide pour compatibilité d'import : /api/v1/documents existe côté Laz.
LAZ_SYNC_UNAVAILABLE = {}

_CONNECTION_ERROR_MESSAGES = {
    "NO_CONNECTION": (
        "Aucune connexion Laz trouvée. Connecte d'abord un compte Laz."
    ),
    "COMPANY_REQUIRED": (
        "Plusieurs entreprises Laz sont connectées : précise laz_company_id."
    ),
    "TOKEN_EXPIRED": (
        "Jeton Laz expiré : reconnecte ton compte Laz."
    ),
    "TOKEN_UNREADABLE": (
        "Jeton Laz illisible (clé de chiffrement absente ou changée) : "
        "reconnexion Laz requise."
    ),
    "TOKEN_REJECTED": (
        "Laz a refusé le jeton de renouvellement : reconnecte ton compte Laz."
    ),
    "TOKEN_REFRESH_UNAVAILABLE": (
        "Laz est temporairement indisponible pendant le renouvellement du jeton. Réessaie."
    ),
}


# ---------------------------------------------------------------------------
# Connexion Laz persistante (LazConnection) -> jeton délégué
# ---------------------------------------------------------------------------

def resolve_or_refresh_laz_connection(connection):
    """Retourne un LazDelegatedToken valide pour ``connection``, en rafraîchissant si besoin.

    Ne prolonge JAMAIS localement un jeton : si le jeton d'accès est expiré,
    appelle l'endpoint Laz /token (grant_type=refresh_token). Les refus
    d'authentification et indisponibilités temporaires restent distincts.
    """
    if not connection.is_token_expired():
        try:
            access_token = decrypt_delegated_token(connection.delegated_token)
        except LazConnectorError:
            logger.error(
                "Jeton Laz illisible artisan=%s : reconnexion requise.",
                connection.artisan_id,
            )
            return None, "TOKEN_UNREADABLE"
        return LazDelegatedToken(
            access_token=access_token,
            company_id=connection.laz_company_id,
            user_id="",
            scopes=connection.scopes(),
            expires_at=connection.expires_at.replace(tzinfo=timezone.utc),
        ), None

    if not connection.has_valid_refresh_token():
        return None, "TOKEN_EXPIRED"

    try:
        raw_refresh = decrypt_delegated_token(connection.refresh_token)
    except LazConnectorError:
        logger.error(
            "Refresh token Laz illisible artisan=%s : reconnexion requise.",
            connection.artisan_id,
        )
        return None, "TOKEN_UNREADABLE"

    try:
        refreshed = refresh_laz_token(raw_refresh, connection.laz_company_id)
    except LazConnectorError as exc:
        logger.warning(
            "Rafraîchissement jeton Laz refusé artisan=%s company=%s: %s",
            connection.artisan_id,
            connection.laz_company_id,
            exc,
        )
        if exc.code in {"EXPIRED_TOKEN", "EXPIRED_REFRESH", "INVALID_REFRESH"}:
            connection.refresh_token = None
            connection.refresh_expires_at = None
            connection.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
            if exc.code == "INVALID_REFRESH":
                return None, "TOKEN_REJECTED"
            return None, "TOKEN_EXPIRED"
        if exc.code == "TOKEN_REJECTED" or exc.status_code in {401, 403}:
            return None, "TOKEN_REJECTED"
        return None, "TOKEN_REFRESH_UNAVAILABLE"

    connection.delegated_token = encrypt_delegated_token(refreshed.access_token)
    connection.delegated_scopes_json = json.dumps(refreshed.scopes)
    connection.expires_at = refreshed.expires_at.replace(tzinfo=timezone.utc).replace(tzinfo=None)
    if refreshed.refresh_token and refreshed.refresh_expires_at is not None:
        connection.refresh_token = encrypt_delegated_token(refreshed.refresh_token)
        connection.refresh_expires_at = refreshed.refresh_expires_at.replace(tzinfo=timezone.utc).replace(tzinfo=None)
    else:
        connection.refresh_token = None
        connection.refresh_expires_at = None
    connection.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return refreshed, None


def _load_delegated_connection(artisan_id, laz_company_id=None):
    """Charge une LazConnection et reconstruit son jeton délégué.

    Si plusieurs entreprises sont connectées, ``laz_company_id`` est obligatoire
    pour éviter de choisir arbitrairement la mauvaise entreprise.
    Retourne (connection, delegated, error_code) ; error_code est None en cas de succès.
    """
    query = LazConnection.query.filter_by(artisan_id=artisan_id)
    has_company_filter = isinstance(laz_company_id, str) and bool(laz_company_id.strip())
    if has_company_filter:
        query = query.filter_by(laz_company_id=laz_company_id.strip())
    connections = query.order_by(LazConnection.updated_at.desc()).all()
    if not connections:
        return None, None, "NO_CONNECTION"
    if len(connections) > 1 and not has_company_filter:
        return None, None, "COMPANY_REQUIRED"
    connection = connections[0]
    delegated, error_code = resolve_or_refresh_laz_connection(connection)
    if error_code is not None:
        return connection, None, error_code
    return connection, delegated, None


def _error_result(module_key, label, code, connection=None):
    return {
        "ok": False,
        "module": module_key,
        "label": label,
        "connection": connection.to_dict() if connection is not None else None,
        "error": {"code": code, "message": _CONNECTION_ERROR_MESSAGES[code]},
    }


# ---------------------------------------------------------------------------
# Synchronisation en lecture d'un module
# ---------------------------------------------------------------------------

def run_laz_module_sync(artisan_id, module_key, laz_company_id=None):
    """Synchronise en LECTURE un module Pro depuis l'API Laz.

    Retourne toujours un dict structuré (jamais d'exception métier) :
    - ok=True  : data {read: {count, items}}, warnings (scopes absents,
      erreurs Laz partielles) ;
    - ok=False : error {code, message} (module inconnu, module
      indisponible, connexion absente/expirée/illisible).

    AUCUNE écriture Laz n'est effectuée (réservations : ProPendingAction).
    """
    if module_key in LAZ_SYNC_UNAVAILABLE:
        module = LAZ_SYNC_UNAVAILABLE[module_key]
        return {
            "ok": False,
            "module": module_key,
            "label": module["label"],
            "available": False,
            "reason": module["reason"],
            "error": {"code": "MODULE_NOT_AVAILABLE", "message": module["reason"]},
        }
    module = LAZ_SYNC_MODULES.get(module_key)
    if module is None:
        return {
            "ok": False,
            "module": module_key,
            "error": {
                "code": "UNKNOWN_MODULE",
                "message": f"Module de synchronisation inconnu : {module_key}.",
            },
        }

    connection, delegated, error_code = _load_delegated_connection(
        artisan_id, laz_company_id
    )
    if error_code is not None:
        return _error_result(
            module_key, module["label"], error_code, connection
        )

    data = {}
    warnings = []

    def _read_failed(exc, read_name, scope, project_id=None):
        """Erreur Laz pendant une lecture : expiration fatale ou warning."""
        if exc.code == "EXPIRED_TOKEN":
            return _error_result(
                module_key, module["label"], "TOKEN_EXPIRED", connection
            )
        warning = {"read": read_name, "scope": scope, "reason": str(exc)}
        if project_id is not None:
            warning["project_id"] = project_id
        warnings.append(warning)
        return None

    for name, scope, func, mapper_key in module["reads"]:
        if not delegated.has_scope(scope):
            warnings.append({
                "read": name,
                "scope": scope,
                "reason": f"Scope {scope} absent du jeton délégué.",
            })
            continue
        try:
            items = func(delegated)
        except LazConnectorError as exc:
            failed = _read_failed(exc, name, scope)
            if failed is not None:
                return failed
            continue
        mapper = _MAPPERS[mapper_key]
        if isinstance(items, list):
            mapped_items = [mapper(item) for item in items]
        else:
            mapped_items = [mapper(items)]
        data[name] = {"count": len(mapped_items), "items": mapped_items}

    profitability = module.get("profitability")
    if profitability is not None:
        needed = (profitability["projects_scope"], profitability["scope"])
        if not all(delegated.has_scope(scope) for scope in needed):
            warnings.append({
                "read": "profitability",
                "scope": profitability["scope"],
                "reason": (
                    f"Scopes {needed[0]} + {needed[1]} requis pour la "
                    "rentabilité par chantier."
                ),
            })
        else:
            try:
                projects = laz_list_projects(delegated)
            except LazConnectorError as exc:
                failed = _read_failed(exc, "profitability", needed[0])
                if failed is not None:
                    return failed
                projects = []
            per_project = []
            for project in projects[: profitability["max_projects"]]:
                project_id = project.get("id") if isinstance(project, dict) else None
                if not project_id:
                    continue
                try:
                    prof = laz_get_profitability(delegated, project_id)
                except LazConnectorError as exc:
                    failed = _read_failed(exc, "profitability", needed[1], project_id)
                    if failed is not None:
                        return failed
                    continue
                mapped = normalize_laz_item(prof)
                mapped["project_id"] = project_id
                per_project.append(mapped)
            data["profitability"] = {
                "count": len(per_project),
                "items": per_project,
            }

    return {
        "ok": True,
        "module": module_key,
        "label": module["label"],
        "available": True,
        "connection": {
            "company_id": connection.laz_company_id,
            "scopes": delegated.scopes,
            "token_expired": False,
            "expires_at": connection.expires_at.isoformat(),
        },
        "data": data,
        "warnings": warnings,
        # Lecture seule garantie : les écritures Laz passent par
        # ProPendingAction + confirmation humaine.
        "read_only": True,
        "writes_via": (
            "ProPendingAction + confirmation "
            "(/api/pro/v1/actions/<id>/confirm)"
        ),
    }


def laz_sync_modules_status(artisan_id):
    """Liste des modules Pro synchronisables depuis Laz (lecture seule).

    Signale aussi les modules indisponibles (documents : pas d'API Laz
    documents) avec leur raison, et les scopes accordés par la connexion
    Laz active la plus récente.
    """
    connections = (
        LazConnection.query.filter_by(artisan_id=artisan_id)
        .order_by(LazConnection.updated_at.desc())
        .all()
    )
    active = next(
        (c for c in connections if not c.is_token_expired()),
        connections[0] if connections else None,
    )
    scopes = set(active.scopes()) if active is not None else set()

    def granted(scope):
        return scope in scopes or "admin" in scopes

    modules = []
    for key, module in LAZ_SYNC_MODULES.items():
        reads = [
            {"name": name, "scope": scope, "granted": granted(scope)}
            for name, scope, _func, _mapper in module["reads"]
        ]
        profitability = module.get("profitability")
        if profitability is not None:
            reads.append({
                "name": "profitability",
                "scope": profitability["scope"],
                "granted": granted(profitability["scope"])
                and granted(profitability["projects_scope"]),
            })
        modules.append({
            "key": key,
            "label": module["label"],
            "available": True,
            "reads": reads,
        })
    for key, module in LAZ_SYNC_UNAVAILABLE.items():
        modules.append({
            "key": key,
            "label": module["label"],
            "available": False,
            "reason": module["reason"],
            "reads": [],
        })
    return {
        "connected": active is not None and not active.is_token_expired(),
        "connections": [c.to_dict() for c in connections],
        "modules": modules,
        "read_only": True,
        "writes_via": (
            "ProPendingAction + confirmation "
            "(/api/pro/v1/actions/<id>/confirm)"
        ),
    }
