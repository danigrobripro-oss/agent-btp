"""Tests du durcissement sécurité agent-btp.

Couvre :
- RGPD : consentement manquant → accès aux coordonnées refusé et journalisé
  (complété par tests/test_lead_payments.py pour le parcours d'achat) ;
- Webhooks Stripe : Cas B legacy sans payment_status « paid » → pas
  d'activation du plan pro ; idempotence (même event id rejoué) ;
- JWT : claims iss/aud présents à l'émission et exigés à la validation
  (mauvais aud / iss absent / mauvais secret → 401) ;
- Jetons délégués Laz : chiffrement au repos (Fernet) — le jeton en clair
  n'apparaît jamais en base ; refus en production sans PRO_TOKEN_ENC_KEY.
"""
import json
import os
import time
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_hardening_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = ""

import jwt as pyjwt
from cryptography.fernet import Fernet

import agent
import laz_connector
from database import (
    Artisan,
    Lead,
    LeadAccessLog,
    StripeProcessedEvent,
    db,
)
from pro_models import ProPendingAction
from entitlements import Entitlement, SubscriptionEvent


class HardeningTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")
        agent.app.config.update(TESTING=True, RATELIMIT_ENABLED=False)

    def setUp(self):
        self.client = agent.app.test_client()
        with agent.app.app_context():
            StripeProcessedEvent.query.delete()
            ProPendingAction.query.delete()
            LeadAccessLog.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()

    def create_artisan(self, **kwargs):
        with agent.app.app_context():
            artisan = Artisan(
                nom=kwargs.get("nom", "Artisan test"),
                email=f"{uuid.uuid4()}@example.test",
                password_hash="synthetic-test-hash",
                telephone="0600000000",
                ville="Paris",
                role="artisan",
                confirmed=True,
                plan=kwargs.get("plan", "standard"),
                subscription_active=kwargs.get("subscription_active", False),
            )
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    def post_signed_webhook(self, event):
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_hardening_test"}), patch(
            "agent.stripe.Webhook.construct_event", return_value=event
        ):
            return self.client.post(
                "/api/webhook/stripe",
                data=b"synthetic webhook",
                headers={"Stripe-Signature": "synthetic-signature"},
            )


class TestRgpdContactAccess(HardeningTestBase):
    def test_missing_consent_blocks_contact_access_and_is_logged(self):
        """Consentement manquant → coordonnées refusées + journalisation."""
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client privé",
                client_telephone="0611222333",
                client_ville="Paris",
                description="Demande fictive de test.",
                type_travaux="plomberie",
                statut="acheté",
                artisan_id=artisan_id,
                demande_type="generale",
                consentement_coordonnees=False,
            )
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id

        response = self.client.get(
            "/api/artisan/leads",
            headers={"Authorization": "Bearer " + agent.create_token(artisan_id)},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["purchased"], [])
        self.assertNotIn("0611222333", json.dumps(payload))

        with agent.app.app_context():
            refusals = LeadAccessLog.query.filter_by(lead_id=lead_id, refuse=True).all()
            self.assertTrue(refusals)
            self.assertIn(
                "consentement_transmission_absent",
                {row.motif for row in refusals},
            )

    def test_authorized_lead_keeps_contact_access(self):
        """Lead autorisé : le parcours d'accès aux coordonnées est préservé."""
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client autorisé",
                client_telephone="0611222333",
                client_ville="Paris",
                description="Demande fictive de test.",
                type_travaux="plomberie",
                statut="acheté",
                artisan_id=artisan_id,
                demande_type="generale",
                consentement_coordonnees=True,
            )
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id

        response = self.client.get(
            "/api/artisan/leads",
            headers={"Authorization": "Bearer " + agent.create_token(artisan_id)},
        )
        payload = response.get_json()
        self.assertEqual([item["id"] for item in payload["purchased"]], [lead_id])
        self.assertEqual(payload["purchased"][0]["client_telephone"], "0611222333")


class TestStripeWebhookHardening(HardeningTestBase):
    def _legacy_checkout_event(self, artisan_id, payment_status, event_id):
        return {
            "id": event_id,
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": f"cs_legacy_{uuid.uuid4().hex}",
                    "mode": "subscription",
                    "metadata": {"artisan_id": str(artisan_id)},
                    "subscription": f"sub_legacy_{uuid.uuid4().hex}",
                    "customer": f"cus_{uuid.uuid4().hex}",
                    "payment_status": payment_status,
                }
            },
        }

    def test_legacy_cas_b_without_paid_does_not_activate_pro_plan(self):
        """Session checkout de type inconnu (legacy) : payment_status absent/non
        « paid » → aucune activation, aucun droit cree."""
        artisan_id = self.create_artisan()
        for payment_status in ("unpaid", None):
            event = self._legacy_checkout_event(
                artisan_id, payment_status, f"evt_casb_{uuid.uuid4().hex}"
            )
            if payment_status is None:
                del event["data"]["object"]["payment_status"]
            with patch.object(agent, "send_whatsapp"), patch.object(agent, "send_sms"):
                response = self.post_signed_webhook(event)
            self.assertEqual(response.status_code, 200)
            with agent.app.app_context():
                artisan = db.session.get(Artisan, artisan_id)
                self.assertNotEqual(artisan.plan, "pro")
                self.assertFalse(artisan.subscription_active)

    def test_unknown_checkout_session_never_activates_pro_plan(self):
        """Une session checkout sans type reconnu (offre legacy retiree du
        catalogue) ne cree aucun droit, meme avec payment_status « paid » :
        ni champs legacy, ni entitlement dans le registre central."""
        artisan_id = self.create_artisan()
        event = self._legacy_checkout_event(
            artisan_id, "paid", f"evt_casb_paid_{uuid.uuid4().hex}"
        )
        with patch.object(agent, "send_whatsapp"), patch.object(agent, "send_sms"):
            response = self.post_signed_webhook(event)
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertNotEqual(artisan.plan, "pro")
            self.assertFalse(artisan.subscription_active)
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )

    def test_webhook_event_id_replay_is_refused_as_duplicate(self):
        """Idempotence : le même event id rejoué n'est pas re-traité."""
        event = {
            "id": f"evt_idem_{uuid.uuid4().hex}",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": f"sub_unknown_{uuid.uuid4().hex}", "status": "active"}},
        }
        first = self.post_signed_webhook(event)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("duplicate", first.get_json())

        second = self.post_signed_webhook(event)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.get_json().get("duplicate"))

        with agent.app.app_context():
            count = StripeProcessedEvent.query.filter_by(event_id=event["id"]).count()
            self.assertEqual(count, 1)

        # Un nouvel event id est, lui, traité normalement.
        other = dict(event, id=f"evt_idem_{uuid.uuid4().hex}")
        third = self.post_signed_webhook(other)
        self.assertEqual(third.status_code, 200)
        self.assertNotIn("duplicate", third.get_json())


class TestGeneralRequestConsent(HardeningTestBase):
    """Flux /api/client/request (lead « générale ») : enregistrement et
    versionnement du consentement de transmission des coordonnées."""

    def _post_request(self, payload):
        qualification = {
            "qualification_complete": True,
            "localisation": "Paris",
            "type_travaux": "plomberie",
            "urgence": "normale",
            "description_qualifiee": "Réparation fictive de test.",
        }
        ai_text = "Voici votre demande.\nDATA: " + json.dumps(qualification)
        with patch.object(agent, "selected_provider_names", return_value=["fake"]), patch.object(
            agent, "run_text", return_value=ai_text
        ), patch.object(agent, "geocode_ville", return_value=(48.8566, 2.3522)), patch.object(
            agent, "notify_artisans"
        ):
            return self.client.post("/api/client/request", json=payload)

    def test_consent_recorded_and_versioned_when_transmission_authorized(self):
        response = self._post_request({
            "description": "Je veux réparer une fuite d'eau à Paris.",
            "nom": "Camille Test",
            "telephone": "0611223344",
            "consentement_coordonnees": True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["lead_created"])
        self.assertTrue(response.get_json()["contact_transmission_authorized"])
        self.assertEqual(
            response.get_json()["consentement_version"], "general-request-v1"
        )
        with agent.app.app_context():
            lead = Lead.query.order_by(Lead.id.desc()).first()
            self.assertEqual(lead.client_nom, "Camille Test")
            self.assertEqual(lead.client_telephone, "0611223344")
            self.assertTrue(lead.consentement_coordonnees)
            self.assertIsNotNone(lead.consentement_at)
            self.assertEqual(lead.consentement_version, "general-request-v1")
            historique = lead.get_historique()
            self.assertIn(
                "consentement_transmission_accorde",
                {entry.get("type") for entry in historique},
            )

    def test_contact_not_stored_and_lead_anonymized_without_consent(self):
        response = self._post_request({
            "description": "Je veux réparer une fuite d'eau à Paris.",
            "nom": "Camille Test",
            "telephone": "0611223344",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["lead_created"])
        self.assertFalse(response.get_json()["contact_transmission_authorized"])
        with agent.app.app_context():
            lead = Lead.query.order_by(Lead.id.desc()).first()
            # Coordonnées NON stockées : lead anonymisé.
            self.assertEqual(lead.client_nom, "Anonyme")
            self.assertEqual(lead.client_telephone, "")
            self.assertFalse(lead.consentement_coordonnees)
            historique = lead.get_historique()
            self.assertIn(
                "coordonnees_non_stockees_consentement_absent",
                {entry.get("type") for entry in historique},
            )

    def test_explicit_refusal_is_recorded_as_evidence(self):
        response = self._post_request({
            "description": "Je veux réparer une fuite d'eau à Paris.",
            "nom": "Camille Test",
            "telephone": "0611223344",
            "consentement_coordonnees": False,
        })
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            lead = Lead.query.order_by(Lead.id.desc()).first()
            self.assertEqual(lead.client_nom, "Anonyme")
            self.assertFalse(lead.consentement_coordonnees)
            # Preuve du refus : date + version du texte présenté.
            self.assertIsNotNone(lead.consentement_at)
            self.assertEqual(lead.consentement_version, "general-request-v1")
            historique = lead.get_historique()
            self.assertIn(
                "consentement_transmission_refuse",
                {entry.get("type") for entry in historique},
            )


class TestJwtIssuerAudience(HardeningTestBase):
    def test_create_token_carries_iss_and_aud_claims(self):
        token = agent.create_token(123)
        payload = pyjwt.decode(
            token,
            agent.JWT_SECRET,
            algorithms=["HS256"],
            issuer=agent.JWT_ISSUER,
            audience=agent.JWT_AUDIENCE,
        )
        self.assertEqual(payload["iss"], agent.JWT_ISSUER)
        self.assertEqual(payload["aud"], agent.JWT_AUDIENCE)
        self.assertEqual(payload["sub"], "123")
        self.assertEqual(agent.JWT_ISSUER, "agent-btp")
        self.assertEqual(agent.JWT_AUDIENCE, "batiswift-ecosystem")

    def _auth_get_me(self, token):
        return self.client.get(
            "/api/me", headers={"Authorization": "Bearer " + token}
        )

    def test_valid_token_is_accepted(self):
        artisan_id = self.create_artisan()
        response = self._auth_get_me(agent.create_token(artisan_id))
        self.assertEqual(response.status_code, 200)

    def test_wrong_audience_token_is_refused(self):
        now_payload = {
            "sub": "1",
            "iss": agent.JWT_ISSUER,
            "aud": "another-service",
        }
        token = pyjwt.encode(now_payload, agent.JWT_SECRET, algorithm="HS256")
        self.assertEqual(self._auth_get_me(token).status_code, 401)

    def test_token_without_iss_aud_is_refused(self):
        token = pyjwt.encode({"sub": "1"}, agent.JWT_SECRET, algorithm="HS256")
        self.assertEqual(self._auth_get_me(token).status_code, 401)

    def test_wrong_issuer_token_is_refused(self):
        token = pyjwt.encode(
            {"sub": "1", "iss": "laz", "aud": agent.JWT_AUDIENCE},
            agent.JWT_SECRET,
            algorithm="HS256",
        )
        self.assertEqual(self._auth_get_me(token).status_code, 401)

    def test_token_signed_with_another_secret_is_refused(self):
        token = pyjwt.encode(
            {"sub": "1", "iss": agent.JWT_ISSUER, "aud": agent.JWT_AUDIENCE},
            "autre-secret-32-caracteres-minimum!!",
            algorithm="HS256",
        )
        self.assertEqual(self._auth_get_me(token).status_code, 401)


class TestDelegatedTokenEncryption(HardeningTestBase):
    def test_token_is_encrypted_at_rest_not_stored_in_clear(self):
        """Le jeton délégué chiffré : le clair n'apparaît jamais en base."""
        key = Fernet.generate_key().decode()
        plaintext = "laz-delegated-token-secret"
        with patch.dict(os.environ, {"PRO_TOKEN_ENC_KEY": key}):
            ciphertext = laz_connector.encrypt_delegated_token(plaintext)
            self.assertNotEqual(ciphertext, plaintext)
            self.assertNotIn(plaintext, ciphertext)
            self.assertEqual(
                laz_connector.decrypt_delegated_token(ciphertext), plaintext
            )

            artisan_id = self.create_artisan()
            with agent.app.app_context():
                pending = ProPendingAction(
                    artisan_id=artisan_id,
                    laz_company_id="company-1",
                    delegated_token=ciphertext,
                    action_type="create_task",
                    expires_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
                db.session.add(pending)
                db.session.commit()
                pending_id = pending.id

            with agent.app.app_context():
                stored = db.session.get(ProPendingAction, pending_id).delegated_token
                self.assertNotEqual(stored, plaintext)
                self.assertNotIn(plaintext, stored)
                self.assertEqual(
                    laz_connector.decrypt_delegated_token(stored), plaintext
                )

    def test_production_without_enc_key_refuses_encryption(self):
        """En production, PRO_TOKEN_ENC_KEY absente → refus (route 503)."""
        with patch.dict(
            os.environ, {"FLASK_ENV": "production", "PRO_TOKEN_ENC_KEY": ""}
        ):
            self.assertFalse(laz_connector.token_encryption_available())
            with self.assertRaises(laz_connector.LazConnectorError):
                laz_connector.encrypt_delegated_token("secret")

    def test_invalid_enc_key_is_refused(self):
        with patch.dict(os.environ, {"PRO_TOKEN_ENC_KEY": "cle-invalide"}):
            with self.assertRaises(laz_connector.LazConnectorError):
                laz_connector.encrypt_delegated_token("secret")


if __name__ == "__main__":
    unittest.main()
