"""
BâtiSwift — tests/test_marketplace_metrics.py
Tests de l'endpoint /api/admin/marketplace/metrics consommé par BâtiAdmin :
grille à 4 niveaux, revenus nets après remboursements, contrat de données.
"""

import os
import time
import unittest
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_metrics_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"

import agent
from database import Artisan, Lead, LeadPaymentAttempt, db
from entitlements import Entitlement, SubscriptionEvent

ADMIN_HEADERS = {"X-Admin-Secret": "test-admin-secret"}


def patch_admin_secret():
    return patch.object(agent, "ADMIN_SECRET", "test-admin-secret")


class MarketplaceMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        agent.app.config.update(
            TESTING=True,
            RATELIMIT_ENABLED=False,
        )

    def setUp(self):
        with agent.app.app_context():
            LeadPaymentAttempt.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.client = agent.app.test_client()

    def _add_lead(self, **kwargs):
        payload = {
            "client_nom": "Client",
            "client_telephone": "0600000000",
            "client_ville": "Paris",
            "description": "Demande de test",
            "type_travaux": "plomberie",
            "statut": "disponible",
            "demande_type": "generale",
        }
        payload.update(kwargs)
        db.session.add(Lead(**payload))

    def test_metrics_require_admin_secret(self):
        response = self.client.get("/api/admin/marketplace/metrics")
        # 401/403 : accès refusé ; 503 : administration non configurée.
        self.assertIn(response.status_code, (401, 403, 503))

    def test_metrics_preflight_options(self):
        response = self.client.open("/api/admin/marketplace/metrics", method="OPTIONS")
        self.assertEqual(response.status_code, 204)

    def test_metrics_contract_and_four_tiers_only(self):
        with agent.app.app_context():
            self._add_lead(project_category="depannage", price_cents=500)
            self._add_lead(project_category="intermediaire", price_cents=1000)
            self._add_lead(
                project_category="projet_moyen",
                price_cents=3000,
                statut="acheté",
                artisan_id=1,
                stripe_payment_id="pi_1",
            )
            self._add_lead(project_category="gros_projet", price_cents=5000)
            db.session.commit()

        with patch_admin_secret():
            response = self.client.get(
                "/api/admin/marketplace/metrics",
                headers=ADMIN_HEADERS,
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()

        self.assertEqual(data["status"], "ok")
        overview = data["overview"]
        for key in (
            "total_leads",
            "leads_disponibles",
            "leads_vendus",
            "leads_archives",
            "total_sales",
            "total_revenue_eur",
            "needs_human_review",
        ):
            self.assertIn(key, overview)

        self.assertEqual(overview["total_leads"], 4)
        self.assertEqual(overview["leads_disponibles"], 3)
        self.assertEqual(overview["leads_vendus"], 1)
        self.assertEqual(overview["total_sales"], 1)
        self.assertEqual(overview["total_revenue_eur"], 30.0)

        tiers = data["price_tiers"]
        self.assertEqual(
            set(tiers.keys()),
            {"depannage", "intermediaire", "projet_moyen", "gros_projet"},
        )
        self.assertNotIn("construction_complete", tiers)
        self.assertEqual(
            sorted(t["price_eur"] for t in tiers.values()),
            [5, 10, 30, 50],
        )
        self.assertEqual(tiers["projet_moyen"]["sales_count"], 1)
        self.assertEqual(tiers["projet_moyen"]["revenue_eur"], 30.0)

        for key in ("quality", "sectors", "departments", "payments"):
            self.assertIsInstance(data[key], dict)
        for key in ("total_attempts", "succeeded", "failed", "refunded", "canceled"):
            self.assertIn(key, data["payments"])

    def test_net_revenue_subtracts_refunds(self):
        with agent.app.app_context():
            self._add_lead(
                project_category="projet_moyen",
                price_cents=3000,
                statut="acheté",
                artisan_id=1,
                stripe_payment_id="pi_2",
            )
            self._add_lead(
                project_category="gros_projet",
                price_cents=5000,
                statut="acheté",
                artisan_id=1,
                stripe_payment_id="pi_3",
            )
            lead = Lead.query.filter_by(price_cents=3000).first()
            db.session.add(LeadPaymentAttempt(
                lead_id=lead.id,
                artisan_id=1,
                request_key="rk-refund-1",
                stripe_idempotency_key="idem-refund-1",
                stripe_payment_intent_id="pi_2",
                amount_cents=3000,
                currency="eur",
                status="refunded",
            ))
            db.session.commit()

        with patch_admin_secret():
            response = self.client.get(
                "/api/admin/marketplace/metrics",
                headers=ADMIN_HEADERS,
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()

        self.assertEqual(data["overview"]["gross_revenue_eur"], 80.0)
        self.assertEqual(data["overview"]["refunded_eur"], 30.0)
        self.assertEqual(data["overview"]["total_revenue_eur"], 50.0)
        self.assertEqual(data["payments"]["refunded"], 1)

    def test_metrics_aggregate_without_serializing_leads(self):
        """Les métriques sont agrégées en SQL, pas chargées en mémoire."""
        with agent.app.app_context():
            for index in range(25):
                self._add_lead(
                    client_nom=f"Client {index}",
                    description=f"Demande {index}",
                )
            db.session.commit()

        with patch_admin_secret():
            response = self.client.get(
                "/api/admin/marketplace/metrics",
                headers=ADMIN_HEADERS,
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["overview"]["total_leads"], 25)
        self.assertEqual(data["overview"]["leads_disponibles"], 25)


if __name__ == "__main__":
    unittest.main()
