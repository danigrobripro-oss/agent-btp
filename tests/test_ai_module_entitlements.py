"""Raccordement des droits IA au registre central + endpoint interne laz_company_id.

Couvre :
- la garde des routes IA via le registre (entitlement ai_module:<name>
  actif et non expiré à la date courante, décision registre-only, 403 sinon) ;
- l'écriture miroir de l'entitlement ai_module:<name> par les webhooks
  Stripe (checkout, résiliation, mise à jour, échec/succès de paiement) ;
- la non-régression : un ArtisanAISubscription actif historique est derivé
  en entitlement à la première lecture ;
- l'endpoint interne /api/internal/v1/entitlements accepté via laz_company_id
  (résolution de l'artisan par la table LazConnection, 404 sinon, jamais
  de jeton exposé).
"""

import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_ai_entitlements_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_ai_entitlements_mock"
os.environ["AI_PROVIDER"] = "gemini"

import agent
from database import Artisan, ArtisanAISubscription, StripeProcessedEvent, db
from pro_models import LazConnection
from entitlements import (
    Entitlement,
    SubscriptionEvent,
    ai_module_access,
    get_active_ai_modules,
    upsert_ai_module_entitlement,
    upsert_pro_entitlement,
)


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AiModuleEntitlementTests(unittest.TestCase):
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
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            StripeProcessedEvent.query.delete()
            ArtisanAISubscription.query.delete()
            LazConnection.query.delete()
            Artisan.query.delete()
            db.session.commit()

    # ─── Helpers ──────────────────────────────────────────────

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
                rayon=30,
                role="artisan",
                confirmed=True,
            )
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    @staticmethod
    def headers(artisan_id):
        return {"Authorization": "Bearer " + agent.create_token(artisan_id)}

    def add_ai_entitlement(self, artisan_id, module_id, status="active",
                           period_start=None, period_end=None):
        with agent.app.app_context():
            entitlement = Entitlement(
                artisan_id=artisan_id,
                right=f"ai_module:{module_id}",
                status=status,
                plan_source=module_id,
                current_period_start=period_start,
                current_period_end=period_end,
            )
            db.session.add(entitlement)
            db.session.commit()
            return entitlement.id

    def add_ai_subscription(self, artisan_id, module_id, status="active",
                            date_fin=None):
        with agent.app.app_context():
            sub = ArtisanAISubscription(
                artisan_id=artisan_id,
                module_id=module_id,
                status=status,
                stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
                date_debut=_utcnow() - timedelta(days=1),
                date_fin=date_fin,
            )
            db.session.add(sub)
            db.session.commit()
            return sub.id

    def post_stripe_webhook(self, event):
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test"}), patch(
            "agent.stripe.Webhook.construct_event", return_value=event
        ):
            return self.client.post(
                "/api/webhook/stripe",
                data=b"synthetic webhook",
                headers={"Stripe-Signature": "synthetic-signature"},
            )

    def checkout_completed_event(self, artisan_id, module_ids, event_id=None):
        return {
            "id": event_id or f"evt_{uuid.uuid4().hex}",
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": f"cs_{uuid.uuid4().hex}",
                "mode": "subscription",
                "metadata": {
                    "type": "ai_module",
                    "module_ids": json.dumps(module_ids),
                    "artisan_id": str(artisan_id),
                },
                "subscription": f"sub_{uuid.uuid4().hex}",
                "customer": f"cus_{uuid.uuid4().hex}",
                "payment_status": "paid",
            }},
        }

    def module_status(self, artisan_id, module_id):
        return self.client.get(
            f"/api/ai/{module_id}/status", headers=self.headers(artisan_id)
        )

    # ─── a) Garde des routes IA via le registre ───────────────

    def test_guard_refuses_without_entitlement_403(self):
        artisan_id = self.create_artisan()
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json["requires_subscription"])

    def test_guard_allows_active_unexpired_entitlement(self):
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_ai_entitlement(
            artisan_id, "qualification",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["access_granted"])

    def test_guard_refuses_expired_entitlement_403(self):
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_ai_entitlement(
            artisan_id, "qualification",
            period_start=now - timedelta(days=60),
            period_end=now - timedelta(days=1),  # expiré
        )
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)

    def test_guard_refuses_canceled_entitlement_403(self):
        artisan_id = self.create_artisan()
        self.add_ai_entitlement(artisan_id, "qualification", status="canceled")
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)

    def test_guard_refuses_past_due_entitlement_403(self):
        artisan_id = self.create_artisan()
        self.add_ai_entitlement(artisan_id, "qualification", status="past_due")
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)

    def test_guard_is_scoped_to_the_requested_module(self):
        """Un droit actif sur un autre module ne donne pas accès."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_ai_entitlement(
            artisan_id, "chantier",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)
        response = self.module_status(artisan_id, "chantier")
        self.assertEqual(response.status_code, 200)

    def test_guard_requires_authentication_401(self):
        response = self.client.get("/api/ai/qualification/status")
        self.assertEqual(response.status_code, 401)

    # ─── b) Non-régression : dérivation à la lecture ──────────

    def test_legacy_ai_subscription_derived_at_first_read(self):
        """Un ArtisanAISubscription actif historique (sans entitlement)
        donne accès après dérivation du droit dans le registre."""
        artisan_id = self.create_artisan()
        self.add_ai_subscription(artisan_id, "qualification")

        # Avant toute lecture : aucun entitlement.
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )

        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 200)

        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="ai_module:qualification"
            ).one()
            self.assertEqual(entitlement.status, "active")
            events = SubscriptionEvent.query.filter_by(
                artisan_id=artisan_id, event_type="entitlement_derived"
            ).all()
            self.assertEqual(len(events), 1)
            self.assertEqual(
                events[0].details()["source"], "artisan_ai_subscriptions"
            )

    def test_legacy_ai_subscription_expired_date_fin_derives_nothing(self):
        """Un ArtisanAISubscription dont date_fin est passée ne donne aucun droit."""
        artisan_id = self.create_artisan()
        self.add_ai_subscription(
            artisan_id, "qualification", date_fin=_utcnow() - timedelta(days=1)
        )
        response = self.module_status(artisan_id, "qualification")
        self.assertEqual(response.status_code, 403)
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )

    # ─── c) Webhooks Stripe → écriture de l'entitlement ───────

    def test_checkout_webhook_activates_ai_module_entitlement(self):
        """checkout.session.completed ai_module active À LA FOIS
        ArtisanAISubscription et l'entitlement ai_module:<name>."""
        artisan_id = self.create_artisan()
        event = self.checkout_completed_event(artisan_id, ["qualification", "chantier"])
        response = self.post_stripe_webhook(event)
        self.assertEqual(response.status_code, 200)

        with agent.app.app_context():
            for module_id in ("qualification", "chantier"):
                entitlement = Entitlement.query.filter_by(
                    artisan_id=artisan_id, right=f"ai_module:{module_id}"
                ).one()
                self.assertEqual(entitlement.status, "active")
                sub = ArtisanAISubscription.query.filter_by(
                    artisan_id=artisan_id, module_id=module_id
                ).one()
                self.assertEqual(sub.status, "active")
                self.assertEqual(
                    SubscriptionEvent.query.filter_by(
                        artisan_id=artisan_id,
                        event_type="ai_module_started",
                        plan_code=module_id,
                    ).count(),
                    1,
                )

        # La garde registre autorise les deux modules.
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 200)
        self.assertEqual(self.module_status(artisan_id, "chantier").status_code, 200)
        # Un module non souscrit reste refusé.
        self.assertEqual(self.module_status(artisan_id, "achats").status_code, 403)

    def test_checkout_webhook_without_paid_does_not_activate(self):
        """Une session terminée sans paiement confirmé n'active rien."""
        artisan_id = self.create_artisan()
        event = self.checkout_completed_event(artisan_id, ["qualification"])
        event["data"]["object"]["payment_status"] = "unpaid"
        response = self.post_stripe_webhook(event)
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )
            self.assertEqual(
                ArtisanAISubscription.query.filter_by(artisan_id=artisan_id).count(), 0
            )
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 403)

    def test_subscription_deleted_revokes_ai_module_entitlement(self):
        """customer.subscription.deleted annule l'entitlement et refuse l'accès."""
        artisan_id = self.create_artisan()
        checkout = self.checkout_completed_event(artisan_id, ["qualification"])
        sub_id = checkout["data"]["object"]["subscription"]
        self.assertEqual(self.post_stripe_webhook(checkout).status_code, 200)
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 200)

        deleted = self.post_stripe_webhook({
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "customer.subscription.deleted",
            "data": {"object": {"id": sub_id}},
        })
        self.assertEqual(deleted.status_code, 200)

        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="ai_module:qualification"
            ).one()
            self.assertEqual(entitlement.status, "canceled")
            sub = ArtisanAISubscription.query.filter_by(
                artisan_id=artisan_id, module_id="qualification"
            ).one()
            self.assertEqual(sub.status, "canceled")
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 403)

    def test_subscription_updated_syncs_entitlement_status_and_periods(self):
        """customer.subscription.updated synchronise statut et périodes."""
        artisan_id = self.create_artisan()
        checkout = self.checkout_completed_event(artisan_id, ["qualification"])
        sub_id = checkout["data"]["object"]["subscription"]
        self.assertEqual(self.post_stripe_webhook(checkout).status_code, 200)

        # Timestamps Stripe : précision à la seconde, calculés en UTC aware
        # (un datetime naive .timestamp() suppose l'heure locale).
        now = _utcnow().replace(microsecond=0)
        period_start_ts = int(
            (now - timedelta(days=1)).replace(tzinfo=timezone.utc).timestamp()
        )
        period_end_ts = int(
            (now + timedelta(days=29)).replace(tzinfo=timezone.utc).timestamp()
        )
        updated = self.post_stripe_webhook({
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "customer.subscription.updated",
            "data": {"object": {
                "id": sub_id,
                "status": "past_due",
                "current_period_start": period_start_ts,
                "current_period_end": period_end_ts,
            }},
        })
        self.assertEqual(updated.status_code, 200)
        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="ai_module:qualification"
            ).one()
            self.assertEqual(entitlement.status, "past_due")
            self.assertEqual(
                entitlement.current_period_end,
                now + timedelta(days=29),
            )
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 403)

        # Retour à active : l'accès est rétabli.
        reactivated = self.post_stripe_webhook({
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": sub_id, "status": "active"}},
        })
        self.assertEqual(reactivated.status_code, 200)
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 200)

    def test_invoice_payment_failed_then_succeeded(self):
        """invoice.payment_failed refuse l'accès ; payment_succeeded le rétablit."""
        artisan_id = self.create_artisan()
        checkout = self.checkout_completed_event(artisan_id, ["qualification"])
        sub_id = checkout["data"]["object"]["subscription"]
        self.assertEqual(self.post_stripe_webhook(checkout).status_code, 200)

        failed = self.post_stripe_webhook({
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "invoice.payment_failed",
            "data": {"object": {"subscription": sub_id}},
        })
        self.assertEqual(failed.status_code, 200)
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 403)
        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="ai_module:qualification"
            ).one()
            self.assertEqual(entitlement.status, "past_due")

        succeeded = self.post_stripe_webhook({
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "invoice.payment_succeeded",
            "data": {"object": {"subscription": sub_id}},
        })
        self.assertEqual(succeeded.status_code, 200)
        self.assertEqual(self.module_status(artisan_id, "qualification").status_code, 200)

    # ─── Fonctions du registre ────────────────────────────────

    def test_upsert_ai_module_entitlement_uniqueness_and_reactivation(self):
        """Unicité logique + réabonnement après résiliation."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        with agent.app.app_context():
            upsert_ai_module_entitlement(
                artisan_id, "qualification", status="active",
                period_start=now, period_end=now + timedelta(days=30), commit=True,
            )
            upsert_ai_module_entitlement(
                artisan_id, "qualification", status="canceled",
                period_end=now - timedelta(days=1), commit=True,
            )
            self.assertFalse(ai_module_access(artisan_id, "qualification"))
            # Réabonnement sans période connue : l'ancienne date_fin passée
            # est effacée, l'accès est rétabli.
            upsert_ai_module_entitlement(
                artisan_id, "qualification", status="active", commit=True,
            )
            self.assertTrue(ai_module_access(artisan_id, "qualification"))
            entitlements = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="ai_module:qualification"
            ).all()
            self.assertEqual(len(entitlements), 1)
            self.assertIsNone(entitlements[0].current_period_end)
            self.assertEqual(
                get_active_ai_modules(artisan_id), ["qualification"]
            )

    # ─── d) Endpoint interne : laz_company_id ─────────────────

    def add_laz_connection(self, artisan_id, laz_company_id):
        with agent.app.app_context():
            connection = LazConnection(
                artisan_id=artisan_id,
                laz_company_id=laz_company_id,
                delegated_token="encrypted-token-synthetic",
                expires_at=_utcnow() + timedelta(hours=1),
            )
            db.session.add(connection)
            db.session.commit()
            return connection.id

    def test_internal_endpoint_resolves_laz_company_id(self):
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_ai_entitlement(
            artisan_id, "qualification",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        with agent.app.app_context():
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_equipe",
                period_start=now - timedelta(days=1),
                period_end=now + timedelta(days=30), commit=True,
            )
        self.add_laz_connection(artisan_id, "cmp_laz_test")

        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                "/api/internal/v1/entitlements?laz_company_id=cmp_laz_test",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json
        self.assertEqual(payload["artisan_id"], artisan_id)
        self.assertTrue(payload["pro_active"])
        self.assertTrue(payload["laz_active"])  # Pro inclut Laz
        self.assertEqual(payload["plan"], "pro_equipe")
        self.assertEqual(payload["max_users"], 10)
        self.assertEqual(payload["ai_modules"], ["qualification"])
        # Aucun jeton Lazy exposé.
        for key in payload:
            self.assertNotIn("token", key.lower())

    def test_internal_endpoint_unknown_laz_company_id_404(self):
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                "/api/internal/v1/entitlements?laz_company_id=cmp_inconnu",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(response.status_code, 404)

    def test_internal_endpoint_laz_company_id_wrong_key_401(self):
        artisan_id = self.create_artisan()
        self.add_laz_connection(artisan_id, "cmp_laz_test")
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                "/api/internal/v1/entitlements?laz_company_id=cmp_laz_test",
                headers={"X-Ecosystem-Key": "wrong"},
            )
            self.assertEqual(response.status_code, 401)
            response = self.client.get(
                "/api/internal/v1/entitlements?laz_company_id=cmp_laz_test"
            )
            self.assertEqual(response.status_code, 401)

    def test_internal_endpoint_still_accepts_artisan_id(self):
        """Non-régression : le paramètre artisan_id fonctionne comme avant."""
        artisan_id = self.create_artisan()
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                f"/api/internal/v1/entitlements?artisan_id={artisan_id}",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["artisan_id"], artisan_id)
            self.assertEqual(response.json["ai_modules"], [])
            # Aucun paramètre : 400.
            response = self.client.get(
                "/api/internal/v1/entitlements",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(response.status_code, 400)


    def test_guard_refuses_any_non_active_status_403(self):
        """Parcours b (fail-closed) : tout statut different de « active »
        refuse (403) — unpaid, suspended, incomplete, trialing... Les
        webhooks mappent les statuts Stripe vers active/past_due/unpaid/
        canceled (aucun statut « suspendu » n'existe dans le registre),
        mais la garde n'accepte que le statut exact « active »."""
        for status in ("unpaid", "suspended", "incomplete", "trialing"):
            artisan_id = self.create_artisan()
            self.add_ai_entitlement(artisan_id, "qualification", status=status)
            response = self.module_status(artisan_id, "qualification")
            self.assertEqual(response.status_code, 403, status)
            with agent.app.app_context():
                self.assertFalse(ai_module_access(artisan_id, "qualification"))
                self.assertEqual(get_active_ai_modules(artisan_id), [])

    def test_internal_endpoint_excludes_non_active_ai_modules(self):
        """Parcours e (coherence) : l'API interne exclut des ai_modules les
        entitlements IA non actifs (past_due, unpaid, canceled) et expirés,
        comme compute_effective_rights et has_ai_module_right."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_ai_entitlement(
            artisan_id, "qualification", status="past_due",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        self.add_ai_entitlement(
            artisan_id, "chantier", status="unpaid",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        self.add_ai_entitlement(
            artisan_id, "achats", status="active",
            period_start=now - timedelta(days=60),
            period_end=now - timedelta(days=1),  # expiré
        )
        self.add_ai_entitlement(
            artisan_id, "coordination", status="active",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                f"/api/internal/v1/entitlements?artisan_id={artisan_id}",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["ai_modules"], ["coordination"])
        with agent.app.app_context():
            self.assertEqual(get_active_ai_modules(artisan_id), ["coordination"])


if __name__ == "__main__":
    unittest.main()
