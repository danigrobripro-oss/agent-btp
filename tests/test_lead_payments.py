import hashlib
import hmac
import json
import os
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_payment_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = ""

import agent
from database import (
    Artisan,
    Lead,
    LeadAccessLog,
    LeadPaymentAttempt,
    Notification,
    db,
    migrate_lead_purchase_columns,
)
from entitlements import Entitlement, SubscriptionEvent


class LeadPaymentApiTests(unittest.TestCase):
    webhook_secret = "whsec_local_test_only"

    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")
        agent.app.config.update(
            TESTING=True,
            RATELIMIT_ENABLED=False,
            LEAD_PAYMENTS_ENABLED=True,
        )

    def setUp(self):
        self.client = agent.app.test_client()
        self.intent_store = {}
        with agent.app.app_context():
            LeadPaymentAttempt.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.artisan_id = self.create_artisan()
        self.other_artisan_id = self.create_artisan()

    def create_artisan(self):
        with agent.app.app_context():
            artisan = Artisan(
                nom="Artisan test",
                email=f"{uuid.uuid4()}@example.test",
                password_hash="synthetic-test-hash",
                telephone="0600000000",
                ville="Paris",
                latitude=48.8566,
                longitude=2.3522,
                rayon=100,
                role="artisan",
                confirmed=True,
                nom_entreprise="Entreprise de test",
            )
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    def create_lead(self, direct_artisan_id=None, consent=True):
        """Crée un lead de test.

        Par défaut le lead est AUTORISÉ (consentement de transmission des
        coordonnées) : c'est la condition pour qu'il soit commercialisable
        et que ses coordonnées soient transmises à l'acheteur (RGPD).
        Passer consent=False simule un lead sans autorisation de transmission.
        """
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client fictif",
                client_telephone="0611111111",
                client_ville="Paris",
                latitude=48.8566,
                longitude=2.3522,
                description="Réparation fictive pour test automatisé.",
                type_travaux="plomberie",
                urgence="normale",
                statut="disponible",
                demande_type="directe" if direct_artisan_id else "generale",
                direct_artisan_id=direct_artisan_id,
                consentement_coordonnees=consent,
            )
            db.session.add(lead)
            db.session.commit()
            return lead.id

    @staticmethod
    def headers(artisan_id):
        return {
            "Authorization": "Bearer " + agent.create_token(artisan_id),
        }

    @staticmethod
    def payment_payload(lead_id, request_key=None, **extra):
        payload = {
            "lead_id": lead_id,
            "request_key": request_key or str(uuid.uuid4()),
        }
        payload.update(extra)
        return payload

    def fake_create_intent(self, **kwargs):
        attempt_id = kwargs["metadata"]["attempt_id"]
        intent = SimpleNamespace(
            id=f"pi_test_{attempt_id}",
            client_secret=f"pi_test_secret_{attempt_id}",
            amount=kwargs["amount"],
            amount_received=0,
            currency=kwargs["currency"],
            metadata=kwargs["metadata"],
            status="requires_payment_method",
        )
        self.intent_store[intent.id] = intent
        return intent

    def fake_retrieve_intent(self, intent_id):
        return self.intent_store[intent_id]

    def create_attempt(self, lead_id, artisan_id=None, request_key=None):
        artisan_id = artisan_id or self.artisan_id
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=self.fake_create_intent,
        ):
            response = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id, request_key),
                headers=self.headers(artisan_id),
            )
        return response, request_key or response.get_json().get("request_key")

    def make_event(self, event_type, intent):
        event_intent = {
            "id": intent.id,
            "amount": intent.amount,
            "amount_received": intent.amount,
            "currency": intent.currency,
            "status": "succeeded",
            "metadata": dict(intent.metadata),
        }
        if event_type == "payment_intent.payment_failed":
            event_intent.update({
                "amount_received": 0,
                "status": "requires_payment_method",
                "last_payment_error": {"code": "card_declined"},
            })
        elif event_type == "payment_intent.canceled":
            event_intent.update({"amount_received": 0, "status": "canceled"})
        elif event_type == "payment_intent.processing":
            event_intent.update({"amount_received": 0, "status": "processing"})
        return {
            "id": "evt_test_" + str(uuid.uuid4()),
            "type": event_type,
            "data": {"object": event_intent},
        }

    def post_signed_webhook(self, event, signature_override=None):
        payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(time.time()))
        signed_payload = timestamp.encode() + b"." + payload
        signature = hmac.new(
            self.webhook_secret.encode(),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()
        header = signature_override or f"t={timestamp},v1={signature}"
        with patch.dict(
            os.environ,
            {"STRIPE_WEBHOOK_SECRET": self.webhook_secret},
        ):
            return self.client.post(
                "/api/webhook/stripe",
                data=payload,
                headers={"Stripe-Signature": header},
            )

    def test_feature_gate_rejects_checkout_by_default(self):
        lead_id = self.create_lead()
        previous = agent.app.config["LEAD_PAYMENTS_ENABLED"]
        agent.app.config["LEAD_PAYMENTS_ENABLED"] = False
        try:
            with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
                agent.stripe.PaymentIntent,
                "create",
            ) as create_intent:
                response = self.client.post(
                    "/api/create-payment-intent",
                    json=self.payment_payload(lead_id),
                    headers=self.headers(self.artisan_id),
                )
            self.assertEqual(response.status_code, 503)
            create_intent.assert_not_called()
        finally:
            agent.app.config["LEAD_PAYMENTS_ENABLED"] = previous

    def test_server_sets_fixed_price_and_rejects_frontend_amount_changes(self):
        lead_id = self.create_lead()
        payload = self.payment_payload(lead_id, amount=1, currency="usd")
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
        ) as create_intent:
            response = self.client.post(
                "/api/create-payment-intent",
                json=payload,
                headers=self.headers(self.artisan_id),
            )
        self.assertEqual(response.status_code, 400)
        create_intent.assert_not_called()

        payload = self.payment_payload(lead_id)
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=self.fake_create_intent,
        ) as create_intent:
            response = self.client.post(
                "/api/create-payment-intent",
                json=payload,
                headers=self.headers(self.artisan_id),
            )
        self.assertEqual(response.status_code, 200)
        create_intent.assert_called_once()
        self.assertEqual(create_intent.call_args.kwargs["amount"], 1000)
        self.assertEqual(create_intent.call_args.kwargs["currency"], "eur")

    def test_successful_general_purchase_unlocks_only_for_buyer(self):
        lead_id = self.create_lead()
        response, request_key = self.create_attempt(lead_id)
        self.assertEqual(response.status_code, 200)
        intent = next(iter(self.intent_store.values()))
        with agent.app.app_context():
            attempt = LeadPaymentAttempt.query.filter_by(
                request_key=request_key
            ).first()
        event = self.make_event("payment_intent.succeeded", intent)

        with patch.object(agent, "send_whatsapp"), patch.object(
            agent, "send_lead_purchased_email"
        ), patch.object(agent, "send_sms"):
            first = self.post_signed_webhook(event)
            with agent.app.app_context():
                notification_count_after_first = Notification.query.filter_by(
                    event_id=intent.id
                ).count()
            duplicate = self.post_signed_webhook(event)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(duplicate.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            current_attempt = db.session.get(LeadPaymentAttempt, attempt.id)
            self.assertEqual(lead.statut, "acheté")
            self.assertEqual(lead.artisan_id, self.artisan_id)
            self.assertEqual(lead.stripe_payment_id, intent.id)
            self.assertEqual(current_attempt.status, "succeeded")
            notification_count_after_duplicate = Notification.query.filter_by(
                event_id=intent.id
            ).count()
            self.assertGreater(notification_count_after_first, 0)
            self.assertEqual(
                notification_count_after_duplicate,
                notification_count_after_first,
            )

        owned = self.client.get(
            "/api/artisan/leads",
            headers=self.headers(self.artisan_id),
        ).get_json()
        other = self.client.get(
            "/api/artisan/leads",
            headers=self.headers(self.other_artisan_id),
        ).get_json()
        self.assertEqual([item["id"] for item in owned["purchased"]], [lead_id])
        self.assertEqual(owned["purchased"][0]["client_telephone"], "0611111111")
        self.assertEqual(other["purchased"], [])
        self.assertNotIn("client_telephone", other["available"][0] if other["available"] else {})

        status = self.client.get(
            f"/api/artisan/lead-purchases/{request_key}",
            headers=self.headers(self.artisan_id),
        )
        self.assertTrue(status.get_json()["purchased"])
        self.assertEqual(status.get_json()["status"], "succeeded")
        self.assertEqual(
            self.client.get(
                f"/api/artisan/lead-purchases/{request_key}",
                headers=self.headers(self.other_artisan_id),
            ).status_code,
            404,
        )

    def test_general_purchase_without_transmission_consent_is_refused(self):
        """RGPD : un lead « générale » sans autorisation de transmission
        n'est pas commercialisable — aucun PaymentIntent n'est créé."""
        lead_id = self.create_lead(consent=False)
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
        ) as create_intent:
            response = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id),
                headers=self.headers(self.artisan_id),
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn("commercialisable", response.get_json()["error"])
        create_intent.assert_not_called()
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertEqual(lead.statut, "disponible")
            self.assertIsNone(lead.artisan_id)

    def test_purchased_lead_without_consent_never_exposes_contact(self):
        """RGPD : même attribué/acheté (lead historique ou anomalie), un lead
        sans autorisation de transmission ne révèle jamais nom/téléphone
        à l'acheteur — et chaque refus d'accès est journalisé."""
        lead_id = self.create_lead(consent=False)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            lead.statut = "acheté"
            lead.artisan_id = self.artisan_id
            lead.stripe_payment_id = "pi_historical_no_consent"
            db.session.commit()

        owned = self.client.get(
            "/api/artisan/leads",
            headers=self.headers(self.artisan_id),
        ).get_json()
        self.assertEqual(owned["purchased"], [])
        self.assertNotIn("client_telephone", json.dumps(owned))
        self.assertNotIn("client_nom", json.dumps(owned["purchased"]))

        with agent.app.app_context():
            refusals = LeadAccessLog.query.filter_by(
                lead_id=lead_id, refuse=True
            ).all()
            self.assertTrue(refusals)
            self.assertIn(
                "consentement_transmission_absent",
                {r.motif for r in refusals},
            )

    def test_already_purchased_lead_cannot_start_another_payment(self):
        lead_id = self.create_lead()
        first, _ = self.create_attempt(lead_id)
        self.assertEqual(first.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            lead.statut = "acheté"
            lead.artisan_id = self.artisan_id
            lead.stripe_payment_id = "pi_existing_purchase"
            lead.purchase_pending_artisan_id = None
            lead.purchase_pending_request_key = None
            lead.purchase_pending_expires_at = None
            db.session.commit()

        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
        ) as create_intent:
            response = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id),
                headers=self.headers(self.other_artisan_id),
            )
        self.assertEqual(response.status_code, 409)
        create_intent.assert_not_called()

    def test_direct_lead_is_only_purchasable_by_its_target(self):
        lead_id = self.create_lead(direct_artisan_id=self.artisan_id)
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=self.fake_create_intent,
        ) as create_intent:
            denied = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id),
                headers=self.headers(self.other_artisan_id),
            )
            allowed = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id),
                headers=self.headers(self.artisan_id),
            )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(create_intent.call_count, 1)
        intent = next(iter(self.intent_store.values()))
        with patch.object(agent, "send_whatsapp"), patch.object(
            agent, "send_lead_purchased_email"
        ), patch.object(agent, "send_sms"):
            webhook = self.post_signed_webhook(
                self.make_event("payment_intent.succeeded", intent)
            )
        self.assertEqual(webhook.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertEqual(lead.statut, "acheté")
            self.assertEqual(lead.direct_artisan_id, self.artisan_id)
            self.assertEqual(lead.artisan_id, self.artisan_id)

    def test_purchase_schema_migration_is_additive_and_idempotent(self):
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                connection.execute(text(
                    "CREATE TABLE artisans (id INTEGER PRIMARY KEY)"
                ))
                connection.execute(text(
                    "CREATE TABLE leads (id INTEGER PRIMARY KEY, statut VARCHAR(20))"
                ))
                connection.execute(text(
                    "INSERT INTO leads (id, statut) VALUES (41, 'disponible')"
                ))

            migrate_lead_purchase_columns(engine)
            migrate_lead_purchase_columns(engine)

            columns = {
                column["name"] for column in inspect(engine).get_columns("leads")
            }
            self.assertTrue({
                "purchase_pending_artisan_id",
                "purchase_pending_request_key",
                "purchase_pending_expires_at",
                "purchased_at",
            }.issubset(columns))
            with engine.connect() as connection:
                existing = connection.execute(
                    text("SELECT id, statut FROM leads WHERE id = 41")
                ).one()
            self.assertEqual(tuple(existing), (41, "disponible"))
        finally:
            engine.dispose()

    def test_payment_intent_associated_with_wrong_artisan_is_refunded(self):
        lead_id = self.create_lead()
        response, _ = self.create_attempt(lead_id)
        self.assertEqual(response.status_code, 200)
        intent = next(iter(self.intent_store.values()))
        intent.metadata["artisan_id"] = str(self.other_artisan_id)
        event = self.make_event("payment_intent.succeeded", intent)

        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.Refund,
            "create",
            return_value=SimpleNamespace(id="re_test_mismatch", status="succeeded"),
        ) as refund:
            webhook = self.post_signed_webhook(event)

        self.assertEqual(webhook.status_code, 200)
        refund.assert_called_once()
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            attempt = LeadPaymentAttempt.query.filter_by(
                stripe_payment_intent_id=intent.id,
            ).one()
            self.assertEqual(lead.statut, "disponible")
            self.assertIsNone(lead.artisan_id)
            self.assertEqual(attempt.status, "refunded")

    def test_wrong_amount_or_currency_is_refunded_without_assignment(self):
        for field, value in (("amount", 500), ("currency", "usd")):
            with self.subTest(field=field):
                lead_id = self.create_lead()
                response, _ = self.create_attempt(lead_id)
                self.assertEqual(response.status_code, 200)
                intent = list(self.intent_store.values())[-1]
                setattr(intent, field, value)
                event = self.make_event("payment_intent.succeeded", intent)

                with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
                    agent.stripe.Refund,
                    "create",
                    return_value=SimpleNamespace(
                        id="re_test_" + field,
                        status="succeeded",
                    ),
                ) as refund:
                    webhook = self.post_signed_webhook(event)

                self.assertEqual(webhook.status_code, 200)
                refund.assert_called_once()
                with agent.app.app_context():
                    lead = db.session.get(Lead, lead_id)
                    self.assertEqual(lead.statut, "disponible")
                    self.assertIsNone(lead.artisan_id)

    def test_charge_refunded_completes_pending_refund_and_releases_reservation(self):
        lead_id = self.create_lead()
        response, request_key = self.create_attempt(lead_id)
        self.assertEqual(response.status_code, 200)
        intent = next(iter(self.intent_store.values()))
        with agent.app.app_context():
            attempt = LeadPaymentAttempt.query.filter_by(
                request_key=request_key,
            ).one()
            attempt.status = "refund_pending"
            db.session.commit()

        refund_event = {
            "id": "evt_test_refund_" + str(uuid.uuid4()),
            "type": "charge.refunded",
            "data": {
                "object": {
                    "id": "ch_test_refund",
                    "payment_intent": intent.id,
                    "amount_refunded": 1000,
                },
            },
        }
        response = self.post_signed_webhook(refund_event)
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            attempt = LeadPaymentAttempt.query.filter_by(
                request_key=request_key,
            ).one()
            self.assertEqual(attempt.status, "refunded")
            self.assertIsNone(lead.purchase_pending_request_key)
            self.assertEqual(lead.statut, "disponible")

    def test_real_webhook_signature_is_required(self):
        response = self.post_signed_webhook(
            {"id": "evt_invalid", "type": "payment_intent.succeeded", "data": {"object": {}}},
            signature_override="t=1,v1=invalid",
        )
        self.assertEqual(response.status_code, 400)

    def test_failed_then_canceled_payment_releases_the_reservation(self):
        lead_id = self.create_lead()
        response, request_key = self.create_attempt(lead_id)
        self.assertEqual(response.status_code, 200)
        intent = next(iter(self.intent_store.values()))

        failed = self.post_signed_webhook(
            self.make_event("payment_intent.payment_failed", intent)
        )
        self.assertEqual(failed.status_code, 200)
        with agent.app.app_context():
            attempt = LeadPaymentAttempt.query.filter_by(request_key=request_key).one()
            self.assertEqual(attempt.status, "requires_payment_method")

        canceled = self.post_signed_webhook(
            self.make_event("payment_intent.canceled", intent)
        )
        self.assertEqual(canceled.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertIsNone(lead.purchase_pending_request_key)
            self.assertEqual(lead.statut, "disponible")

    def test_same_idempotency_key_reuses_one_payment_intent(self):
        lead_id = self.create_lead()
        request_key = str(uuid.uuid4())
        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=self.fake_create_intent,
        ) as create_intent, patch.object(
            agent.stripe.PaymentIntent,
            "retrieve",
            side_effect=self.fake_retrieve_intent,
        ):
            first = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id, request_key),
                headers=self.headers(self.artisan_id),
            )
            second = self.client.post(
                "/api/create-payment-intent",
                json=self.payment_payload(lead_id, request_key),
                headers=self.headers(self.artisan_id),
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.get_json()["client_secret"],
            second.get_json()["client_secret"],
        )
        create_intent.assert_called_once()

    def test_simultaneous_artisans_cannot_reserve_the_same_lead(self):
        lead_id = self.create_lead()

        def purchase(artisan_id):
            with agent.app.test_client() as client:
                return client.post(
                    "/api/create-payment-intent",
                    json=self.payment_payload(lead_id),
                    headers=self.headers(artisan_id),
                )

        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=self.fake_create_intent,
        ) as create_intent, ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                purchase,
                [self.artisan_id, self.other_artisan_id],
            ))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        create_intent.assert_called_once()
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertIn(
                lead.purchase_pending_artisan_id,
                {self.artisan_id, self.other_artisan_id},
            )

    def test_canceling_abandoned_attempt_releases_lead_for_another_artisan(self):
        lead_id = self.create_lead()
        response, request_key = self.create_attempt(lead_id)
        self.assertEqual(response.status_code, 200)
        intent = next(iter(self.intent_store.values()))
        canceled_intent = SimpleNamespace(id=intent.id, status="canceled")

        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "retrieve",
            return_value=intent,
        ), patch.object(
            agent.stripe.PaymentIntent,
            "cancel",
            return_value=canceled_intent,
        ) as cancel:
            canceled = self.client.post(
                f"/api/artisan/lead-purchases/{request_key}/cancel",
                headers=self.headers(self.artisan_id),
            )
            other, _ = self.create_attempt(lead_id, self.other_artisan_id)

        self.assertEqual(canceled.status_code, 200)
        self.assertEqual(other.status_code, 200)
        cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
