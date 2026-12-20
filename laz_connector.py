"""Connecteur serveur-à-serveur entre BâtiSwift Pro et BâtiSwift Laz.

Gère la délégation de jetons (OAuth2-like) et les appels aux API Laz.
Pro ne stocke jamais les credentials utilisateur : il utilise des jetons
délégués courts avec scopes limités, émis par Laz.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

logger = logging.getLogger("batiswift.pro.laz")

# Configuration depuis les variables d'environnement
LAZ_API_URL = os.environ.get("LAZ_API_URL", "http://localhost:8000").rstrip("/")
LAZ_CLIENT_ID = os.environ.get("LAZ_CLIENT_ID", "batiswift-pro")
LAZ_CLIENT_SECRET = os.environ.get("LAZ_CLIENT_SECRET", "")
LAZ_TIMEOUT_SECONDS = int(os.environ.get("LAZ_TIMEOUT_SECONDS", "10"))

# Scopes disponibles
READ_SCOPES = [
    "projects:read",
    "quotes:read",
    "invoices:read",
    "purchases:read",
    "profitability:read",
    "tasks:read",
    "documents:read",
    "contacts:read",
    "finance:read",
    "dashboard:read",
]

WRITE_SCOPES = [
    "projects:write",
    "quotes:write",
    "invoices:write",
    "purchases:write",
    "tasks:write",
    "documents:write",
    "contacts:write",
]


class LazConnectorError(Exception):
    """Erreur de communication avec l'API Laz."""

    def __init__(self, message: str, status_code: int = 0, code: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass
class LazDelegatedToken:
    """Jeton délégué Laz pour un utilisateur et une entreprise."""

    access_token: str
    company_id: str
    user_id: str
    scopes: list[str]
    expires_at: datetime

    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "admin" in self.scopes


# Cache en mémoire des jetons délégués (clé: hash du token utilisateur Laz)
_token_cache: dict[str, LazDelegatedToken] = {}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def get_laz_capabilities(laz_jwt: str) -> dict[str, Any]:
    """Récupère les capacités d'intégration Pro depuis Laz."""
    try:
        response = requests.get(
            f"{LAZ_API_URL}/api/v1/integrations/pro/capabilities",
            headers={"Authorization": f"Bearer {laz_jwt}"},
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy capabilities: %s", exc)
        raise LazConnectorError(f"Laz indisponible: {exc}") from exc


def request_laz_authorization(
    laz_jwt: str,
    company_id: str,
    scopes: list[str] | None = None,
) -> dict[str, Any]:
    """Demande un code d'autorisation à Laz au nom de l'utilisateur."""
    if scopes is None:
        scopes = READ_SCOPES.copy()

    try:
        response = requests.post(
            f"{LAZ_API_URL}/api/v1/integrations/pro/authorize",
            headers={"Authorization": f"Bearer {laz_jwt}"},
            json={
                "pro_client_id": LAZ_CLIENT_ID,
                "scopes": scopes,
                "company_id": company_id,
            },
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy authorization: %s", exc)
        raise LazConnectorError(f"Autorisation Laz refusée: {exc}") from exc


def exchange_laz_code(authorization_code: str) -> dict[str, Any]:
    """Échange un code d'autorisation contre un jeton délégué."""
    if not LAZ_CLIENT_SECRET:
        raise LazConnectorError("LAZ_CLIENT_SECRET non configuré.")

    try:
        response = requests.post(
            f"{LAZ_API_URL}/api/v1/integrations/pro/token",
            json={
                "grant_type": "authorization_code",
                "code": authorization_code,
                "client_id": LAZ_CLIENT_ID,
                "client_secret": LAZ_CLIENT_SECRET,
            },
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy token exchange: %s", exc)
        raise LazConnectorError(f"Échange de jeton Laz refusé: {exc}") from exc


def get_delegated_token_from_code(authorization_code: str, company_id: str) -> LazDelegatedToken:
    """Échange un code d'autorisation (fourni par le frontend Laz) contre un jeton délégué.

    Plus sûr que de transmettre le JWT utilisateur : le code est à usage unique
    et expire en 10 minutes. Le client_secret ne transite jamais par le navigateur.
    """
    token_result = exchange_laz_code(authorization_code)
    raw_token = token_result.get("access_token")
    if not raw_token:
        raise LazConnectorError("Pas de jeton reçu de Laz.")

    expires_in = token_result.get("expires_in", 3600)
    return LazDelegatedToken(
        access_token=raw_token,
        company_id=token_result.get("company_id", company_id),
        user_id=token_result.get("user_id", ""),
        scopes=token_result.get("scopes", []),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in - 60),
    )


def get_delegated_token(laz_jwt: str, company_id: str, scopes: list[str] | None = None) -> LazDelegatedToken:
    """Obtient (ou renouvelle) un jeton délégué Laz pour l'utilisateur.

    Utilise un cache en mémoire pour éviter les.allers-retours inutiles.
    """
    cache_key = _hash(f"{laz_jwt}:{company_id}")

    cached = _token_cache.get(cache_key)
    if cached and not cached.is_expired():
        # Vérifier que les scopes demandés sont couverts
        if scopes is None or all(cached.has_scope(s) for s in scopes):
            return cached

    # Pas de jeton valide en cache : demander une nouvelle autorisation
    auth_result = request_laz_authorization(laz_jwt, company_id, scopes)
    code = auth_result.get("authorization_code")
    if not code:
        raise LazConnectorError("Pas de code d'autorisation reçu de Laz.")

    token_result = exchange_laz_code(code)
    raw_token = token_result.get("access_token")
    if not raw_token:
        raise LazConnectorError("Pas de jeton reçu de Laz.")

    expires_in = token_result.get("expires_in", 3600)
    delegated = LazDelegatedToken(
        access_token=raw_token,
        company_id=token_result.get("company_id", company_id),
        user_id=token_result.get("user_id", ""),
        scopes=token_result.get("scopes", []),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in - 60),  # marge 60s
    )
    _token_cache[cache_key] = delegated
    return delegated


def clear_token_cache(laz_jwt: str | None = None, company_id: str | None = None) -> None:
    """ Vide le cache de jetons (pour déconnexion ou révocation)."""
    if laz_jwt is None and company_id is None:
        _token_cache.clear()
        return
    if laz_jwt and company_id:
        _token_cache.pop(_hash(f"{laz_jwt}:{company_id}"), None)


# ---------------------------------------------------------------------------
# Appels aux endpoints Laz avec jeton délégué
# ---------------------------------------------------------------------------

def _laz_get(delegated: LazDelegatedToken, path: str, params: dict | None = None) -> Any:
    """Appel GET à Laz avec jeton délégué."""
    try:
        response = requests.get(
            f"{LAZ_API_URL}/api/v1{path}",
            headers={"Authorization": f"Bearer {delegated.access_token}"},
            params=params,
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        if response.status_code == 401:
            # Jeton expiré : invalider le cache
            clear_token_cache()
            raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy GET %s: %s", path, exc)
        raise LazConnectorError(f"Erreur Lazy: {exc}") from exc


def _laz_post(
    delegated: LazDelegatedToken,
    path: str,
    body: dict,
    idempotency_key: str | None = None,
) -> Any:
    """Appel POST à Laz avec jeton délégué et clé d'idempotence."""
    headers = {"Authorization": f"Bearer {delegated.access_token}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    try:
        response = requests.post(
            f"{LAZ_API_URL}/api/v1{path}",
            headers=headers,
            json=body,
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        if response.status_code == 401:
            clear_token_cache()
            raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
        if response.status_code == 409:
            # Conflit d'idempotence ou autre
            data = response.json()
            raise LazConnectorError(
                data.get("detail", {}).get("message", "Conflit."),
                status_code=409,
                code=data.get("detail", {}).get("code", "CONFLICT"),
            )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy POST %s: %s", path, exc)
        raise LazConnectorError(f"Erreur Lazy: {exc}") from exc


# ---------------------------------------------------------------------------
# Fonctions métier pour les compétences Pro
# ---------------------------------------------------------------------------

def laz_list_projects(delegated: LazDelegatedToken, status: str | None = None) -> list[dict]:
    """Liste les chantiers Laz visibles par l'utilisateur."""
    params = {"status": status} if status else None
    return _laz_get(delegated, "/projects", params)


def laz_get_project(delegated: LazDelegatedToken, project_id: str) -> dict:
    """Récupère un chantier Laz par ID."""
    return _laz_get(delegated, f"/projects/{project_id}")


def laz_get_profitability(delegated: LazDelegatedToken, project_id: str) -> dict:
    """Récupère la rentabilité d'un chantier Laz."""
    return _laz_get(delegated, f"/projects/{project_id}/profitability")


def laz_list_quotes(delegated: LazDelegatedToken, status: str | None = None, project_id: str | None = None) -> list[dict]:
    """Liste les devis Laz."""
    params = {}
    if status:
        params["status"] = status
    if project_id:
        params["project_id"] = project_id
    return _laz_get(delegated, "/quotes", params or None)


def laz_create_quote(delegated: LazDelegatedToken, quote_data: dict, idempotency_key: str) -> dict:
    """Crée un devis dans Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("quotes:write"):
        raise LazConnectorError("Scope quotes:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/quotes", quote_data, idempotency_key)


def laz_list_invoices(delegated: LazDelegatedToken, status: str | None = None) -> list[dict]:
    """Liste les factures Laz."""
    params = {"status": status} if status else None
    return _laz_get(delegated, "/invoices", params)


def laz_list_purchases(delegated: LazDelegatedToken, project_id: str | None = None) -> list[dict]:
    """Liste les achats Laz."""
    params = {"project_id": project_id} if project_id else None
    return _laz_get(delegated, "/purchases", params)


def laz_list_expenses(delegated: LazDelegatedToken) -> list[dict]:
    """Liste les dépenses Laz."""
    return _laz_get(delegated, "/expenses")


def laz_list_tasks(delegated: LazDelegatedToken, project_id: str | None = None, status: str | None = None) -> list[dict]:
    """Liste les tâches/planning Laz. Note: le router planning n'a pas de prefix."""
    params = {}
    if project_id:
        params["project_id"] = project_id
    if status:
        params["status"] = status
    return _laz_get(delegated, "/tasks", params or None)


def laz_create_task(delegated: LazDelegatedToken, task_data: dict, idempotency_key: str) -> dict:
    """Crée une tâche dans Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("tasks:write"):
        raise LazConnectorError("Scope tasks:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/tasks", task_data, idempotency_key)


def laz_create_quote(delegated: LazDelegatedToken, quote_data: dict, idempotency_key: str) -> dict:
    """Crée un devis dans Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("quotes:write"):
        raise LazConnectorError("Scope quotes:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/quotes", quote_data, idempotency_key)


def laz_create_expense(delegated: LazDelegatedToken, expense_data: dict, idempotency_key: str) -> dict:
    """Crée une dépense dans Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("purchases:write") and not delegated.has_scope("finance:write"):
        raise LazConnectorError("Scope purchases:write ou finance:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/expenses", expense_data, idempotency_key)


def laz_update_project(delegated: LazDelegatedToken, project_id: str, update_data: dict, idempotency_key: str) -> dict:
    """Modifie un chantier Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("projects:write"):
        raise LazConnectorError("Scope projects:write requis.", status_code=403, code="FORBIDDEN")
    try:
        response = requests.patch(
            f"{LAZ_API_URL}/api/v1/projects/{project_id}",
            headers={
                "Authorization": f"Bearer {delegated.access_token}",
                "Idempotency-Key": idempotency_key,
            },
            json=update_data,
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        if response.status_code == 401:
            clear_token_cache()
            raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur Lazy PATCH project %s: %s", project_id, exc)
        raise LazConnectorError(f"Erreur Lazy: {exc}") from exc


def laz_create_purchase(delegated: LazDelegatedToken, purchase_data: dict, idempotency_key: str) -> dict:
    """Crée un achat dans Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("purchases:write"):
        raise LazConnectorError("Scope purchases:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/purchases", purchase_data, idempotency_key)


def laz_list_contacts(delegated: LazDelegatedToken, search: str | None = None) -> list[dict]:
    """Liste les contacts Laz."""
    params = {"search": search} if search else None
    return _laz_get(delegated, "/contacts", params)


def laz_get_dashboard_summary(delegated: LazDelegatedToken) -> dict:
    """Récupère le résumé du dashboard Laz."""
    return _laz_get(delegated, "/dashboard/summary")


def laz_search(delegated: LazDelegatedToken, query: str) -> dict:
    """Recherche globale dans Laz."""
    return _laz_get(delegated, "/search", {"q": query})
