"""Validation des Access Tokens Auth0 pour Agent BTP.

Ce module valide les **Access Tokens** émis par le tenant Auth0 BâtiSwift :
signature JWKS (RS256 uniquement), issuer, audience, expiration et permissions.

Il ne valide JAMAIS un ID Token comme s'il était un Access Token : seules les
chaînes signées avec la audience de l'API (`AUTH0_API_AUDIENCE`) sont acceptées.

Aucune valeur sensible (jeton, secret, clé) n'est journalisée par ce module.
"""
from __future__ import annotations

import os
import threading
import time

import jwt
import requests

DEFAULT_AUDIENCE = "https://api.batiswift.com"
_ALLOWED_ALGORITHM = "RS256"


class Auth0Error(Exception):
    """Erreur d'authentification Auth0 (message volontairement non sensible)."""


class Auth0NotConfiguredError(Auth0Error):
    """Le tenant Auth0 n'est pas configuré sur cette instance."""


class Auth0TokenError(Auth0Error):
    """Access Token Auth0 absent, invalide ou expiré."""


class Auth0UserinfoError(Auth0Error):
    """Impossible de récupérer les claims utilisateur depuis Auth0."""


class Auth0TokenValidator:
    """Validateur d'Access Tokens Auth0 avec cache JWKS thread-safe.

    Les clés JWKS sont mises en cache quelques minutes ; un ``kid`` inconnu
    force un rechargement une seule fois pour suivre la rotation des clés.
    """

    def __init__(
        self,
        *,
        domain: str,
        issuer: str | None = None,
        audience: str = DEFAULT_AUDIENCE,
        jwks_url: str | None = None,
        userinfo_url: str | None = None,
        jwks_ttl_seconds: float = 600,
        http_timeout: float = 10,
        http_client=None,
    ) -> None:
        domain = (domain or "").strip().strip("/")
        if not domain:
            raise Auth0NotConfiguredError("AUTH0_DOMAIN est requis.")
        self.domain = domain
        self.issuer = ((issuer or f"https://{domain}/").rstrip("/") + "/")
        self.audience = audience
        self.jwks_url = jwks_url or f"https://{domain}/.well-known/jwks.json"
        self.userinfo_url = userinfo_url or f"https://{domain}/userinfo"
        self._ttl = jwks_ttl_seconds
        self._timeout = http_timeout
        # Injectable pour les tests (aucun appel réseau réel).
        self._http = http_client or requests
        self._keys: dict[str, object] = {}
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, environ=None) -> "Auth0TokenValidator":
        env = os.environ if environ is None else environ
        domain = env.get("AUTH0_DOMAIN", "").strip()
        if not domain:
            raise Auth0NotConfiguredError("AUTH0_DOMAIN n'est pas configuré.")
        return cls(
            domain=domain,
            issuer=env.get("AUTH0_ISSUER") or None,
            audience=env.get("AUTH0_API_AUDIENCE") or DEFAULT_AUDIENCE,
            jwks_url=env.get("AUTH0_JWKS_URL") or None,
            userinfo_url=env.get("AUTH0_USERINFO_URL") or None,
        )

    # ─── JWKS ────────────────────────────────────────────────────────
    def _refresh_keys(self, token: str) -> None:
        try:
            response = self._http.get(self.jwks_url, timeout=self._timeout)
            response.raise_for_status()
            key_set = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise Auth0TokenError("Clés de signature Auth0 indisponibles.") from exc
        keys: dict[str, object] = {}
        for key_data in key_set.get("keys", []):
            try:
                key = jwt.PyJWK(key_data)
            except jwt.PyJWTError:
                continue
            if key.key_id:
                keys[key.key_id] = key.key
        with self._lock:
            self._keys = keys
            self._fetched_at = time.time()
        # Si le kid n'a toujours pas de clé après rechargement, l'erreur
        # de signature sera levée par jwt.decode de façon générique.
        _ = token  # le rechargement est déclenché par la présence d'un kid inconnu

    def _signing_key(self, token: str):
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise Auth0TokenError("Access Token illisible.") from exc
        if header.get("alg") != _ALLOWED_ALGORITHM:
            raise Auth0TokenError("Algorithme Auth0 non autorisé.")
        kid = header.get("kid")
        now = time.time()
        with self._lock:
            cached = self._keys.get(kid) if kid else None
            fresh = now - self._fetched_at < self._ttl
        if cached is not None and fresh:
            return cached
        self._refresh_keys(token)
        with self._lock:
            key = self._keys.get(kid) if kid else None
        if key is None:
            raise Auth0TokenError("Clé de signature Auth0 inconnue.")
        return key

    # ─── Validation de l'Access Token ────────────────────────────────
    def decode_access_token(self, token: str) -> dict:
        """Valide un Access Token Auth0 et retourne ses claims.

        Vérifie : signature RS256 via JWKS, ``iss``, ``aud``, ``exp`` et la
        présence de ``sub``. Lève ``Auth0TokenError`` en cas d'échec.
        Ne jurnalise jamais le jeton.
        """
        if not token or not isinstance(token, str):
            raise Auth0TokenError("Access Token manquant.")
        key = self._signing_key(token)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[_ALLOWED_ALGORITHM],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise Auth0TokenError("Access Token expiré.") from exc
        except jwt.InvalidTokenError as exc:
            raise Auth0TokenError("Access Token Auth0 invalide.") from exc
        if not claims.get("sub"):
            raise Auth0TokenError("Access Token sans sujet.")
        return claims

    def permissions_of(self, claims: dict) -> set:
        """Permissions Auth0 portées par l'Access Token (claim ``permissions``)."""
        permissions = claims.get("permissions")
        if not isinstance(permissions, list):
            return set()
        return {str(p) for p in permissions if isinstance(p, str)}

    # ─── UserInfo (association de compte) ────────────────────────────
    def fetch_userinfo(self, access_token: str, *, expected_sub: str) -> dict:
        """Récupère ``email`` / ``email_verified`` depuis le endpoint Auth0.

        Le endpoint ``/userinfo`` d'Auth0 est appelé avec l'Access Token en
        Bearer : Auth0 garantit que les claims retournés correspondent à ce
        jeton. On vérifie aussi que ``sub`` correspond au jeton validé.
        """
        try:
            response = self._http.get(
                self.userinfo_url,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise Auth0UserinfoError("UserInfo Auth0 injoignable.") from exc
        if response.status_code != 200:
            raise Auth0UserinfoError("UserInfo Auth0 refusé.")
        try:
            claims = response.json()
        except ValueError as exc:
            raise Auth0UserinfoError("UserInfo Auth0 illisible.") from exc
        if claims.get("sub") != expected_sub:
            raise Auth0UserinfoError("Sujet UserInfo incompatible avec le jeton.")
        return claims
