"""Tests de l'intégration Auth0 (Agent BTP).

Couvre :
- validation des Access Tokens Auth0 (JWKS/RS256, iss, aud, exp, permissions) ;
- échange Auth0 → JWT interne sans création ni association automatique ;
- association explicite avec preuve de propriété (email_verified + session
  mot de passe) ;
- conservation de ``Artisan.id`` et du JWT interne HS256 ;
- non-régression de la connexion classique et de ``require_auth`` ;
- migration Alembic additive sur base SQLite.

Aucun appel réseau réel : le JWKS et /userinfo sont simulés.
"""
import base64
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["IS_TEST_MODE"] = "true"
os.environ["RUN_SCHEDULER"] = "false"

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import rsa

import agent
from auth0_security import Auth0TokenValidator
from database import Artisan, db

ISSUER = "https://dev-test.auth0.com/"
AUDIENCE = "https://api.batiswift.com"
AUTH0_SUB = "auth0|user-123"


def _b64url_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeAuth0Http:
    """Simule le JWKS et /userinfo du tenant Auth0 de test."""

    def __init__(self, jwks, userinfo_handler):
        self._jwks = jwks
        self._userinfo_handler = userinfo_handler

    def get(self, url, timeout=None, headers=None):
        if url.endswith("/.well-known/jwks.json"):
            return _FakeResponse(200, self._jwks)
        if url.endswith("/userinfo"):
            token = (headers or {}).get("Authorization", "")[len("Bearer "):]
            return _FakeResponse(200, self._userinfo_handler(token))
        raise AssertionError(f"URL inattendue : {url}")


class Auth0IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")
        agent.app.config.update(TESTING=True, RATELIMIT_ENABLED=False)

        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = cls.private_key.public_key().public_numbers()
        cls.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "kid": "test-key-1",
                    "alg": "RS256",
                    "n": _b64url_uint(numbers.n),
                    "e": _b64url_uint(numbers.e),
                }
            ]
        }
        cls.userinfo = {
            "sub": AUTH0_SUB,
            "email": "artisan@example.com",
            "email_verified": True,
        }
        cls.fake_http = _FakeAuth0Http(cls.jwks, lambda token: dict(cls.userinfo))
        cls.validator = Auth0TokenValidator(
            domain="dev-test.auth0.com", http_client=cls.fake_http
        )
        agent.app.extensions["auth0_token_validator"] = cls.validator

    def setUp(self):
        with agent.app.app_context():
            Artisan.query.delete()
            db.session.commit()
        self.client = agent.app.test_client()

    # ─── Fabriques de jetons ─────────────────────────────────────────
    def _access_token(self, **overrides):
        now = datetime.now(timezone.utc)
        payload = {
            "sub": AUTH0_SUB,
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": now,
            "exp": now + timedelta(hours=1),
            "permissions": ["pro:access", "marketplace:access"],
        }
        payload.update(overrides)
        return jwt.encode(
            payload, self.private_key, algorithm="RS256", headers={"kid": "test-key-1"}
        )

    def _create_artisan(self, email="artisan@example.com", confirmed=True):
        with agent.app.app_context():
            artisan = Artisan(
                nom="Artisan Test",
                email=email,
                telephone="0600000000",
                ville="Paris",
                role="artisan",
                confirmed=confirmed,
            )
            artisan.set_password("mot-de-passe-test-123")
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    def _internal_token(self, artisan_id):
        with agent.app.app_context():
            return agent.create_token(artisan_id)

    # ─── Validation des Access Tokens ────────────────────────────────
    def test_validate_valid_access_token(self):
        claims = self.validator.decode_access_token(self._access_token())
        self.assertEqual(claims["sub"], AUTH0_SUB)
        self.assertEqual(claims["iss"], ISSUER)
        self.assertEqual(
            self.validator.permissions_of(claims), {"pro:access", "marketplace:access"}
        )

    def test_reject_wrong_issuer(self):
        with self.assertRaises(Exception):
            self.validator.decode_access_token(self._access_token(iss="https://evil.example.com/"))

    def test_reject_wrong_audience(self):
        with self.assertRaises(Exception):
            self.validator.decode_access_token(self._access_token(aud="https://autre-api.example.com"))

    def test_reject_expired_token(self):
        now = datetime.now(timezone.utc)
        with self.assertRaises(Exception):
            self.validator.decode_access_token(
                self._access_token(iat=now - timedelta(hours=2), exp=now - timedelta(hours=1))
            )

    def test_reject_hs256_token(self):
        forged = jwt.encode(
            {"sub": AUTH0_SUB, "iss": ISSUER, "aud": AUDIENCE,
             "iat": datetime.now(timezone.utc),
             "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
            "secret", algorithm="HS256",
        )
        with self.assertRaises(Exception):
            self.validator.decode_access_token(forged)

    def test_reject_token_signed_by_unknown_key(self):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(timezone.utc)
        token = jwt.encode(
            {"sub": AUTH0_SUB, "iss": ISSUER, "aud": AUDIENCE,
             "iat": now, "exp": now + timedelta(hours=1)},
            other_key, algorithm="RS256", headers={"kid": "test-key-1"},
        )
        with self.assertRaises(Exception):
            self.validator.decode_access_token(token)

    # ─── Échange Auth0 → JWT interne ─────────────────────────────────
    def test_exchange_without_link_returns_409_and_creates_nothing(self):
        with agent.app.app_context():
            before = Artisan.query.count()
        response = self.client.post(
            "/api/auth/exchange", json={"access_token": self._access_token()}
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "AUTH0_ASSOCIATION_REQUIRED")
        with agent.app.app_context():
            self.assertEqual(Artisan.query.count(), before)

    def test_exchange_with_invalid_token_returns_401(self):
        response = self.client.post(
            "/api/auth/exchange", json={"access_token": "jeton-faux"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["code"], "AUTH0_TOKEN_INVALID")

    def test_exchange_after_link_returns_internal_jwt_with_same_artisan_id(self):
        artisan_id = self._create_artisan()
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.auth0_issuer = ISSUER
            artisan.auth0_sub = AUTH0_SUB
            db.session.commit()

        response = self.client.post(
            "/api/auth/exchange", json={"access_token": self._access_token()}
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["artisan"]["id"], artisan_id)
        # Le decodeur compatible accepte les nouveaux jetons iss/aud et les
        # anciens jetons HS256 portant une expiration valide.
        payload = agent.decode_agent_token(data["token"])
        self.assertEqual(int(payload["sub"]), artisan_id)

    def test_exchange_unconfirmed_account_is_forbidden(self):
        artisan_id = self._create_artisan(confirmed=False)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.auth0_issuer = ISSUER
            artisan.auth0_sub = AUTH0_SUB
            db.session.commit()
        response = self.client.post(
            "/api/auth/exchange", json={"access_token": self._access_token()}
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.get_json()["need_confirmation"])

    # ─── Association avec preuve de propriété ────────────────────────
    def test_link_with_verified_matching_email_succeeds(self):
        artisan_id = self._create_artisan()
        token = self._internal_token(artisan_id)
        response = self.client.post(
            "/api/auth/link",
            json={"access_token": self._access_token()},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertEqual(artisan.auth0_issuer, ISSUER)
            self.assertEqual(artisan.auth0_sub, AUTH0_SUB)
            self.assertEqual(artisan.id, artisan_id)

    def test_link_rejects_email_mismatch(self):
        artisan_id = self._create_artisan(email="artisan@example.com")
        self.userinfo["email"] = "autre@example.com"
        try:
            token = self._internal_token(artisan_id)
            response = self.client.post(
                "/api/auth/link",
                json={"access_token": self._access_token()},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json()["code"], "AUTH0_EMAIL_MISMATCH")
            with agent.app.app_context():
                self.assertIsNone(db.session.get(Artisan, artisan_id).auth0_sub)
        finally:
            self.userinfo["email"] = "artisan@example.com"

    def test_link_rejects_unverified_email(self):
        artisan_id = self._create_artisan()
        self.userinfo["email_verified"] = False
        try:
            token = self._internal_token(artisan_id)
            response = self.client.post(
                "/api/auth/link",
                json={"access_token": self._access_token()},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(response.status_code, 403)
            with agent.app.app_context():
                self.assertIsNone(db.session.get(Artisan, artisan_id).auth0_sub)
        finally:
            self.userinfo["email_verified"] = True

    def test_link_requires_internal_session_not_auth0_token(self):
        artisan_id = self._create_artisan()
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.auth0_issuer = ISSUER
            artisan.auth0_sub = AUTH0_SUB
            db.session.commit()
        # Un Access Token Auth0 ne peut pas servir de session pour une liaison.
        response = self.client.post(
            "/api/auth/link",
            json={"access_token": self._access_token()},
            headers={"Authorization": f"Bearer {self._access_token()}"},
        )
        self.assertEqual(response.status_code, 403)

    def test_link_without_session_returns_401(self):
        response = self.client.post(
            "/api/auth/link", json={"access_token": self._access_token()}
        )
        self.assertEqual(response.status_code, 401)

    def test_identity_cannot_be_linked_to_two_accounts(self):
        first_id = self._create_artisan(email="artisan@example.com")
        second_id = self._create_artisan(email="second@example.com")
        token = self._internal_token(first_id)
        response = self.client.post(
            "/api/auth/link",
            json={"access_token": self._access_token()},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        # Le second compte, avec un email différent, ne peut pas réutiliser la même identité.
        self.userinfo["email"] = "second@example.com"
        try:
            second_token = self._internal_token(second_id)
            response = self.client.post(
                "/api/auth/link",
                json={"access_token": self._access_token()},
                headers={"Authorization": f"Bearer {second_token}"},
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.get_json()["code"], "AUTH0_IDENTITY_ALREADY_LINKED")
        finally:
            self.userinfo["email"] = "artisan@example.com"

    # ─── Non-régression : connexion classique et require_auth ────────
    def test_classic_login_still_works(self):
        self._create_artisan()
        response = self.client.post(
            "/api/artisan/login",
            json={"email": "artisan@example.com", "password": "mot-de-passe-test-123"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("token", response.get_json())

    def test_me_with_internal_jwt(self):
        artisan_id = self._create_artisan()
        response = self.client.get(
            "/api/me", headers={"Authorization": f"Bearer {self._internal_token(artisan_id)}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["artisan"]["id"], artisan_id)

    def test_legacy_internal_jwt_with_expiration_is_accepted(self):
        artisan_id = self._create_artisan()
        now = datetime.now(timezone.utc)
        legacy_token = jwt.encode(
            {"sub": str(artisan_id), "iat": now, "exp": now + timedelta(hours=1)},
            agent.JWT_SECRET,
            algorithm="HS256",
        )
        response = self.client.get(
            "/api/me", headers={"Authorization": f"Bearer {legacy_token}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["artisan"]["id"], artisan_id)

    def test_me_with_linked_auth0_access_token(self):
        artisan_id = self._create_artisan()
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.auth0_issuer = ISSUER
            artisan.auth0_sub = AUTH0_SUB
            db.session.commit()
        response = self.client.get(
            "/api/me", headers={"Authorization": f"Bearer {self._access_token()}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["artisan"]["id"], artisan_id)

    def test_me_with_unlinked_auth0_access_token_returns_401(self):
        response = self.client.get(
            "/api/me", headers={"Authorization": f"Bearer {self._access_token()}"}
        )
        self.assertEqual(response.status_code, 401)

    def test_invalid_token_still_rejected(self):
        response = self.client.get(
            "/api/me", headers={"Authorization": "Bearer jeton-invalide"}
        )
        self.assertEqual(response.status_code, 401)

    # ─── Permissions par route ───────────────────────────────────────
    def test_require_auth0_permission(self):
        artisan_id = self._create_artisan()
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.auth0_issuer = ISSUER
            artisan.auth0_sub = AUTH0_SUB
            db.session.commit()

        @agent.require_auth0_permission("pro:access")
        def _protected():
            return {"ok": True}

        # Permission présente : la route protégée s'exécute.
        with agent.app.test_request_context(
            "/api/test-auth0-permission",
            headers={"Authorization": f"Bearer {self._access_token()}"},
        ):
            self.assertEqual(_protected(), {"ok": True})

        # Permission absente : 403.
        with agent.app.test_request_context(
            "/api/test-auth0-permission",
            headers={
                "Authorization": f"Bearer {self._access_token(permissions=['laz:access'])}"
            },
        ):
            response, status = _protected()
            self.assertEqual(status, 403)


class Auth0ConfigTests(unittest.TestCase):
    """Configuration du validateur avec les valeurs exactes du tenant Auth0."""

    def test_from_env_with_batiswift_tenant(self):
        from auth0_security import Auth0TokenValidator

        validator = Auth0TokenValidator.from_env({
            "AUTH0_DOMAIN": "dev-zh1dj2euowm8g574.eu.auth0.com",
            "AUTH0_ISSUER": "https://dev-zh1dj2euowm8g574.eu.auth0.com/",
            "AUTH0_API_AUDIENCE": "https://api.batiswift.com",
        })
        self.assertEqual(validator.issuer, "https://dev-zh1dj2euowm8g574.eu.auth0.com/")
        self.assertEqual(validator.audience, "https://api.batiswift.com")
        self.assertEqual(
            validator.jwks_url,
            "https://dev-zh1dj2euowm8g574.eu.auth0.com/.well-known/jwks.json",
        )
        self.assertEqual(
            validator.userinfo_url,
            "https://dev-zh1dj2euowm8g574.eu.auth0.com/userinfo",
        )

    def test_from_env_defaults_issuer_and_audience(self):
        from auth0_security import Auth0TokenValidator

        validator = Auth0TokenValidator.from_env({
            "AUTH0_DOMAIN": "dev-zh1dj2euowm8g574.eu.auth0.com",
        })
        self.assertEqual(validator.issuer, "https://dev-zh1dj2euowm8g574.eu.auth0.com/")
        self.assertEqual(validator.audience, "https://api.batiswift.com")

    def test_from_env_without_domain_is_refused(self):
        from auth0_security import Auth0NotConfiguredError, Auth0TokenValidator

        with self.assertRaises(Auth0NotConfiguredError):
            Auth0TokenValidator.from_env({})


class Auth0MigrationTests(unittest.TestCase):
    """La migration additive fonctionne sur une base SQLite existante."""

    def test_upgrade_adds_auth0_columns_and_uniqueness(self):
        from pathlib import Path

        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text

        repo_root = Path(__file__).resolve().parents[1]
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            # Schéma antérieur à la migration : table artisans sans colonnes Auth0.
            connection.execute(text(
                "CREATE TABLE artisans ("
                "id INTEGER PRIMARY KEY, nom VARCHAR(100), email VARCHAR(150), "
                "password_hash VARCHAR(256), telephone VARCHAR(20), ville VARCHAR(100))"
            ))
            connection.execute(text(
                "INSERT INTO artisans (nom, email, password_hash, telephone, ville) "
                "VALUES ('A', 'a@example.com', 'h', '0', 'Paris')"
            ))
            config = Config(str(repo_root / "alembic.ini"))
            config.attributes["connection"] = connection
            # N'applique que la nouvelle revision sur ce schéma minimal en
            # stampant la tête précédente.
            command.stamp(config, "3a9d8e6c1f42")
            command.upgrade(config, "8f3a2b1c9d04")

            columns = {
                row[1] for row in connection.execute(text("PRAGMA table_info(artisans)"))
            }
            self.assertIn("auth0_issuer", columns)
            self.assertIn("auth0_sub", columns)
            # Les données existantes sont conservées et non liées.
            row = connection.execute(text(
                "SELECT auth0_issuer, auth0_sub FROM artisans WHERE email = 'a@example.com'"
            )).one()
            self.assertEqual(tuple(row), (None, None))
            # Unicité du couple (issuer, sub) : le second insert doit échouer.
            connection.execute(text(
                "INSERT INTO artisans (nom, email, password_hash, telephone, ville, "
                "auth0_issuer, auth0_sub) VALUES "
                "('B', 'b@example.com', 'h', '0', 'Paris', :iss, :sub)"
            ), {"iss": ISSUER, "sub": AUTH0_SUB})
            with self.assertRaises(Exception):
                connection.execute(text(
                    "INSERT INTO artisans (nom, email, password_hash, telephone, ville, "
                    "auth0_issuer, auth0_sub) VALUES "
                    "('C', 'c@example.com', 'h', '0', 'Paris', :iss, :sub)"
                ), {"iss": ISSUER, "sub": AUTH0_SUB})
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
