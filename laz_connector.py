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
from cryptography.fernet import Fernet

logger = logging.getLogger("batiswift.pro.laz")

# Configuration depuis les variables d'environnement
LAZ_API_URL = os.environ.get("LAZ_API_URL", "http://localhost:8000").rstrip("/")
LAZ_CLIENT_ID = os.environ.get("LAZ_CLIENT_ID", "batiswift-pro")
LAZ_CLIENT_SECRET = os.environ.get("LAZ_CLIENT_SECRET", "")
LAZ_TIMEOUT_SECONDS = int(os.environ.get("LAZ_TIMEOUT_SECONDS", "10"))


def _production_environment(env=None) -> bool:
    """Détecte un environnement de production (même marqueurs que agent.py)."""
    env = os.environ if env is None else env
    markers = (
        env.get("APP_ENV", ""),
        env.get("FLASK_ENV", ""),
        env.get("ENVIRONMENT", ""),
    )
    return any(
        marker.strip().lower() in {"production", "prod"} for marker in markers
    ) or env.get("RENDER", "").strip().lower() in {"1", "true", "yes", "on"}


# En production, l'API Laz doit être jointe en HTTPS : toute autre URL
# expose les jetons délégués en clair sur le réseau (refus de démarrage).
if _production_environment() and not LAZ_API_URL.startswith("https://"):
    raise RuntimeError(
        f"LAZ_API_URL must use HTTPS in production (got {LAZ_API_URL!r})."
    )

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
    "finance:write",
]


class LazConnectorError(Exception):
    """Erreur de communication avec l'API Laz."""

    def __init__(self, message: str, status_code: int = 0, code: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _laz_http_error(response: requests.Response) -> LazConnectorError:
    """Convertit une réponse HTTP Laz en erreur structurée sans perdre son statut."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    detail = payload.get("detail", payload) if isinstance(payload, dict) else {}
    if not isinstance(detail, dict):
        detail = {}
    upstream_code = detail.get("code")
    message = detail.get("message")
    status_code = response.status_code

    if status_code == 401:
        if upstream_code in {"EXPIRED_TOKEN", "TOKEN_EXPIRED"}:
            code = "EXPIRED_TOKEN"
        elif upstream_code in {"EXPIRED_REFRESH", "INVALID_REFRESH", "INVALID_CLIENT"}:
            code = upstream_code
        else:
            code = "TOKEN_REJECTED"
    elif status_code in {408, 425, 429} or status_code >= 500:
        code = "TEMPORARY_UNAVAILABLE"
    else:
        code = upstream_code if isinstance(upstream_code, str) and upstream_code else "HTTP_ERROR"

    if not isinstance(message, str) or not message.strip():
        message = f"Erreur HTTP Laz ({status_code})."
    return LazConnectorError(message, status_code=status_code, code=code)


def _laz_transport_error(operation: str, path: str, exc: requests.RequestException) -> LazConnectorError:
    logger.warning("Erreur transport Laz %s %s: %s", operation, path, type(exc).__name__)
    return LazConnectorError(
        f"Laz temporairement indisponible pendant {operation} ({type(exc).__name__}).",
        status_code=503,
        code="TEMPORARY_UNAVAILABLE",
    )


# ---------------------------------------------------------------------------
# Chiffrement au repos des jetons délégués (ProPendingAction.delegated_token)
# ---------------------------------------------------------------------------
# La clé PRO_TOKEN_ENC_KEY est une clé Fernet (32 octets urlsafe base64,
# soit la sortie de Fernet.generate_key()). En production son absence
# REFUSE le chiffrement/déchiffrement (et donc la route concernée) ;
# en développement, une clé éphémère est générée avec un avertissement
# (les jetons chiffrés ne seraient pas lisibles après un redémarrage).
# Générer une clé : python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

_EPHEMERAL_TOKEN_FERNET: Fernet | None = None


def _token_fernet() -> Fernet:
    """Renvoie le Fernet de chiffrement des jetons délégués (clé lue à chaque appel)."""
    global _EPHEMERAL_TOKEN_FERNET
    raw_key = os.environ.get("PRO_TOKEN_ENC_KEY", "").strip()
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception as exc:
            raise LazConnectorError(
                f"PRO_TOKEN_ENC_KEY invalide (clé Fernet attendue) : {exc}",
                code="BAD_TOKEN_ENC_KEY",
            ) from exc
    if _production_environment():
        raise LazConnectorError(
            "PRO_TOKEN_ENC_KEY absente en production : chiffrement des jetons "
            "délégués impossible (refus de la route concernée).",
            code="TOKEN_ENC_KEY_MISSING",
        )
    if _EPHEMERAL_TOKEN_FERNET is None:
        _EPHEMERAL_TOKEN_FERNET = Fernet(Fernet.generate_key())
        logger.warning(
            "PRO_TOKEN_ENC_KEY absente : clé éphémère générée pour le "
            "chiffrement des jetons délégués (DÉVELOPPEMENT uniquement — "
            "les jetons chiffrés ne seront pas lisibles après redémarrage)."
        )
    return _EPHEMERAL_TOKEN_FERNET


def token_encryption_available() -> bool:
    """True si le chiffrement des jetons délégués est utilisable."""
    try:
        _token_fernet()
        return True
    except LazConnectorError:
        return False


def encrypt_delegated_token(plaintext: str) -> str:
    """Chiffre un jeton délégué Laz avant stockage en base (Fernet)."""
    return _token_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_delegated_token(ciphertext: str) -> str:
    """Déchiffre un jeton délégué Laz stocké en base.

    Lève LazConnectorError si la clé est absente/invalide ou si le
    ciphertext ne correspond pas (ancien jeton en clair, clé changée).
    """
    try:
        return _token_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except LazConnectorError:
        raise
    except Exception as exc:
        raise LazConnectorError(
            f"Jeton délégué illisible (clé absente ou changée) : {exc}",
            code="TOKEN_DECRYPT_FAILED",
        ) from exc


@dataclass
class LazDelegatedToken:
    """Jeton délégué Laz pour un utilisateur et une entreprise."""

    access_token: str
    company_id: str
    user_id: str
    scopes: list[str]
    expires_at: datetime
    refresh_token: str | None = None
    refresh_expires_at: datetime | None = None

    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "admin" in self.scopes


# Cache en mémoire des jetons délégués : SUPPRIMÉ (lot D).
# L'unique flow actif est l'échange de code d'autorisation à usage unique
# (get_delegated_token_from_code) ; aucun jeton n'est mis en cache côté Pro.
# L'ancienne variante get_delegated_token (cache keyé sur le JWT utilisateur
# Laz) était du code mort : le JWT ne transite jamais par Pro dans le flow
# sécurisé authorization_code, et la fonction n'avait aucun appelant.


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
    return _delegated_from_token_payload(token_result, company_id)


def _delegated_from_token_payload(token_result: dict[str, Any], company_id: str) -> LazDelegatedToken:
    raw_token = token_result.get("access_token")
    if not raw_token:
        raise LazConnectorError("Pas de jeton reçu de Laz.")
    returned_company_id = token_result.get("company_id")
    if returned_company_id and returned_company_id != company_id:
        raise LazConnectorError(
            "L'entreprise du jeton Laz ne correspond pas à la demande.",
            status_code=403,
            code="COMPANY_MISMATCH",
        )
    expires_in = int(token_result.get("expires_in", 3600))
    raw_refresh = token_result.get("refresh_token")
    refresh_expires_in = token_result.get("refresh_expires_in")
    refresh_expires_at = None
    if isinstance(raw_refresh, str) and raw_refresh.strip():
        ttl = int(refresh_expires_in) if isinstance(refresh_expires_in, (int, float)) else 30 * 86400
        refresh_expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(ttl - 60, 0))
    else:
        raw_refresh = None
    return LazDelegatedToken(
        access_token=raw_token,
        company_id=returned_company_id or company_id,
        user_id=token_result.get("user_id", ""),
        scopes=token_result.get("scopes", []),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=max(expires_in - 60, 0)),
        refresh_token=raw_refresh,
        refresh_expires_at=refresh_expires_at,
    )


def refresh_laz_token(refresh_token: str, company_id: str) -> LazDelegatedToken:
    """Renouvelle un jeton délégué Laz via l'endpoint /token (grant_type=refresh_token).

    Conserve le secret client côté serveur et exige une rotation stricte côté Laz.
    Lève LazConnectorError (jamais de prolongation locale) en cas de refus.
    """
    if not LAZ_CLIENT_SECRET:
        raise LazConnectorError("LAZ_CLIENT_SECRET non configuré.", code="NOT_CONFIGURED")
    if not refresh_token or not refresh_token.strip():
        raise LazConnectorError("Refresh token Laz absent.", status_code=401, code="EXPIRED_TOKEN")
    try:
        response = requests.post(
            f"{LAZ_API_URL}/api/v1/integrations/pro/token",
            json={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.strip(),
                "client_id": LAZ_CLIENT_ID,
                "client_secret": LAZ_CLIENT_SECRET,
            },
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            raise _laz_http_error(response)
        payload = response.json()
    except LazConnectorError:
        raise
    except requests.RequestException as exc:
        raise _laz_transport_error("refresh", "/integrations/pro/token", exc) from exc
    return _delegated_from_token_payload(payload, company_id)


# ---------------------------------------------------------------------------
# Appels aux endpoints Laz avec jeton délégué
# ---------------------------------------------------------------------------

def _laz_get(delegated: LazDelegatedToken, path: str, params: dict | None = None) -> Any:
    """Appel GET à Laz avec jeton délégué."""
    if delegated.is_expired():
        raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
    try:
        response = requests.get(
            f"{LAZ_API_URL}/api/v1{path}",
            headers={"Authorization": f"Bearer {delegated.access_token}"},
            params=params,
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            raise _laz_http_error(response)
        return response.json()
    except requests.RequestException as exc:
        raise _laz_transport_error("GET", path, exc) from exc


def _laz_post(
    delegated: LazDelegatedToken,
    path: str,
    body: dict,
    idempotency_key: str | None = None,
) -> Any:
    """Appel POST à Laz avec jeton délégué et clé d'idempotence."""
    if delegated.is_expired():
        raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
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
        if response.status_code == 409:
            raise _laz_http_error(response)
        if response.status_code >= 400:
            raise _laz_http_error(response)
        return response.json()
    except requests.RequestException as exc:
        raise _laz_transport_error("POST", path, exc) from exc


# ---------------------------------------------------------------------------
# Fonctions métier pour les compétences Pro
# ---------------------------------------------------------------------------

def laz_list_projects(delegated: LazDelegatedToken, status: str | None = None) -> list[dict]:
    """Liste les chantiers Laz visibles par l'utilisateur."""
    params = {"status": status} if status else None
    return _laz_get(delegated, "/projects", params)


def laz_create_project(delegated: LazDelegatedToken, project_data: dict, idempotency_key: str) -> dict:
    """Crée un chantier Laz après confirmation explicite de l'utilisateur."""
    if not delegated.has_scope("projects:write"):
        raise LazConnectorError("Scope projects:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/projects", project_data, idempotency_key)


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


def laz_create_invoice(delegated: LazDelegatedToken, invoice_data: dict, idempotency_key: str) -> dict:
    """Crée une facture Laz en brouillon après confirmation explicite."""
    if not delegated.has_scope("invoices:write"):
        raise LazConnectorError("Scope invoices:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/invoices", invoice_data, idempotency_key)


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


def laz_create_expense(delegated: LazDelegatedToken, expense_data: dict, idempotency_key: str) -> dict:
    """Crée une dépense dans Laz (nécessite validation utilisateur).

    Correction lot E (audit connecteur) : Laz exige finance:write sur
    POST /expenses. Aligné : le scope requis est finance:write uniquement.
    """
    if not delegated.has_scope("finance:write"):
        raise LazConnectorError("Scope finance:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/expenses", expense_data, idempotency_key)


def laz_update_project(delegated: LazDelegatedToken, project_id: str, update_data: dict, idempotency_key: str) -> dict:
    """Modifie un chantier Laz (nécessite validation utilisateur)."""
    if not delegated.has_scope("projects:write"):
        raise LazConnectorError("Scope projects:write requis.", status_code=403, code="FORBIDDEN")
    if delegated.is_expired():
        raise LazConnectorError("Jeton Laz expiré.", status_code=401, code="EXPIRED_TOKEN")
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


def laz_create_contact(delegated: LazDelegatedToken, contact_data: dict, idempotency_key: str) -> dict:
    """Crée un contact dans Laz (synchro Marketplace→Laz, lot E).

    Nécessite le scope contacts:write. L'idempotence est garantie par
    Idempotency-Key côté Laz (middleware) et par leMarketplaceLeadLink
    (dé-dup lead↔contact).
    """
    if not delegated.has_scope("contacts:write"):
        raise LazConnectorError("Scope contacts:write requis.", status_code=403, code="FORBIDDEN")
    return _laz_post(delegated, "/contacts", contact_data, idempotency_key)


def laz_list_documents(
    delegated: LazDelegatedToken,
    entity_type: str | None = None,
    entity_id: str | None = None,
) -> list[dict]:
    """Liste les métadonnées de documents depuis l'API Laz existante (GET /api/v1/documents).

    Ne copie aucun fichier binaire : le stockage documentaire reste unique côté Laz.
    """
    params = {}
    if entity_type:
        params["entity_type"] = entity_type
    if entity_id:
        params["entity_id"] = entity_id
    return _laz_get(delegated, "/documents", params or None)


def revoke_laz_delegated_token(delegated: LazDelegatedToken) -> dict:
    """Révoque un jeton via le contrôle serveur Laz, sans JWT utilisateur.

    Seul le hash du jeton transite. L'endpoint serveur Laz authentifie Pro avec
    son client_secret et refuse toute réautorisation depuis un jeton délégué.
    """
    if not LAZ_CLIENT_SECRET:
        raise LazConnectorError("LAZ_CLIENT_SECRET non configuré.", code="NOT_CONFIGURED")
    token_hash = hashlib.sha256(delegated.access_token.encode("utf-8")).hexdigest()
    try:
        response = requests.post(
            f"{LAZ_API_URL}/api/v1/integrations/pro/server/revoke",
            json={
                "client_id": LAZ_CLIENT_ID,
                "client_secret": LAZ_CLIENT_SECRET,
                "token_hash": token_hash,
            },
            timeout=LAZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error("Erreur révocation jeton Laz: %s", exc)
        raise LazConnectorError(f"Révocation Laz refusée: {exc}") from exc
