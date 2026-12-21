"""
BâtiSwift — tests/test_dashboard_stats.py
Tests de l'endpoint /api/artisan/dashboard-stats (KPI isolés par artisan).
"""

import os
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_agent_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"

import agent
from database import (
    Artisan,
    Lead,
    Avis,
    Notification,
    db,
)
from entitlements import Entitlement, SubscriptionEvent


class DashboardStatsTests(unittest.TestCase):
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
            DIRECT_REQUESTS_ENABLED=True,
        )

    def setUp(self):
        with agent.app.app_context():
            Notification.query.delete()
            Avis.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.client = agent.app.test_client()

    def create_artisan(
        self,
        email="artisan@example.test",
        role="artisan",
        confirmed=True,
        ville="Paris",
        latitude=48.856612,
        longitude=2.352251,
        rayon=30,
        credit_cents=1500,
        specialite="plomberie",
    ):
        with agent.app.app_context():
            artisan = Artisan(
                nom="Artisan Test",
                email=email,
                telephone="0601020304",
                ville=ville,
                latitude=latitude,
                longitude=longitude,
                rayon=rayon,
                specialite=specialite,
                role=role,
                confirmed=confirmed,
                credit_cents=credit_cents,
            )
            artisan.set_password("secret123")
            db.session.add(artisan)
            db.session.commit()
            token = agent.create_token(artisan.id)
            return artisan.id, token

    def test_dashboard_stats_requires_auth(self):
        response = self.client.get("/api/artisan/dashboard-stats")
        self.assertEqual(response.status_code, 401)

    def test_dashboard_stats_rejects_client_role(self):
        client_id, token = self.create_artisan("client@example.test", role="client")
        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("réservée aux artisans", response.get_json()["error"])

    def test_dashboard_stats_rejects_unconfirmed_artisan(self):
        artisan_id, token = self.create_artisan("unconfirmed@example.test", confirmed=False)
        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("confirmer votre adresse email", response.get_json()["error"])

    def test_dashboard_stats_preflight_options(self):
        response = self.client.open("/api/artisan/dashboard-stats", method="OPTIONS")
        self.assertEqual(response.status_code, 204)

    def test_dashboard_stats_returns_correct_kpis(self):
        artisan_id, token = self.create_artisan(
            "paris@example.test",
            latitude=48.856612,
            longitude=2.352251,
            rayon=30,
            credit_cents=2500,
        )
        other_artisan_id, _ = self.create_artisan("other@example.test")

        with agent.app.app_context():
            lead_proche = Lead(
                client_nom="Client Proche",
                client_telephone="0611223344",
                client_ville="Boulogne-Billancourt",
                latitude=48.8396,
                longitude=2.2399,
                type_travaux="plomberie",
                description="Fuite lavabo",
                statut="disponible",
                demande_type="generale",
            )
            lead_eloigne = Lead(
                client_nom="Client Loin",
                client_telephone="0622334455",
                client_ville="Marseille",
                latitude=43.2965,
                longitude=5.3698,
                type_travaux="plomberie",
                description="Rénovation",
                statut="disponible",
                demande_type="generale",
            )
            lead_direct_me = Lead(
                client_nom="Client Direct",
                client_telephone="0633445566",
                client_ville="Lille",
                type_travaux="plomberie",
                description="Devis sur mesure",
                statut="disponible",
                demande_type="directe",
                direct_artisan_id=artisan_id,
            )
            lead_direct_other = Lead(
                client_nom="Client Autre",
                client_telephone="0644556677",
                client_ville="Paris",
                type_travaux="plomberie",
                description="Chantier",
                statut="disponible",
                demande_type="directe",
                direct_artisan_id=other_artisan_id,
            )
            lead_achete = Lead(
                client_nom="Client Achete",
                client_telephone="0655667788",
                client_ville="Paris",
                type_travaux="plomberie",
                description="Chauffe-eau",
                statut="acheté",
                artisan_id=artisan_id,
                stripe_payment_id="pi_test_123",
            )
            db.session.add_all([
                lead_proche,
                lead_eloigne,
                lead_direct_me,
                lead_direct_other,
                lead_achete,
            ])

            avis1 = Avis(artisan_id=artisan_id, client_nom="Jean", note=4, commentaire="Bien")
            avis2 = Avis(artisan_id=artisan_id, client_nom="Claire", note=5, commentaire="Super")
            avis_other = Avis(artisan_id=other_artisan_id, client_nom="Paul", note=2)
            db.session.add_all([avis1, avis2, avis_other])

            notif_unread = Notification(
                destinataire_type="artisan",
                destinataire_id=artisan_id,
                type="new_lead",
                titre="Nouveau lead",
                statut="sent",
                canal="interne",
            )
            notif_other = Notification(
                destinataire_type="artisan",
                destinataire_id=other_artisan_id,
                type="other",
                titre="Autre",
                statut="sent",
                canal="interne",
            )
            db.session.add_all([notif_unread, notif_other])
            db.session.commit()

        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()

        self.assertTrue(data["success"])
        self.assertEqual(data["leads_disponibles"], 2)
        self.assertEqual(data["leads_achetes"], 1)
        self.assertEqual(data["avis_total"], 2)
        self.assertEqual(data["note_moyenne"], 4.5)
        self.assertEqual(data["credit_cents"], 2500)
        self.assertEqual(data["balance_eur"], 25.0)
        self.assertEqual(data["unread_notifications"], 1)
        self.assertEqual(data["rayon_km"], 30)
        self.assertEqual(data["plan"], "standard")
        self.assertFalse(data["subscription_active"])
        self.assertEqual(data["stripe_account_status"], "not_created")

    def test_reserved_leads_are_not_counted_as_available(self):
        artisan_id, token = self.create_artisan("reserve@example.test")
        other_id, _ = self.create_artisan("reserve2@example.test")

        with agent.app.app_context():
            now = datetime.utcnow()
            lead_reserved_by_other = Lead(
                client_nom="Client Reserve",
                client_telephone="0600000001",
                client_ville="Paris",
                latitude=48.85,
                longitude=2.35,
                type_travaux="plomberie",
                description="Fuite",
                statut="disponible",
                demande_type="generale",
                purchase_pending_artisan_id=other_id,
                purchase_pending_request_key="rk-reserved",
                purchase_pending_expires_at=now + timedelta(minutes=10),
            )
            lead_free = Lead(
                client_nom="Client Libre",
                client_telephone="0600000002",
                client_ville="Paris",
                latitude=48.85,
                longitude=2.35,
                type_travaux="plomberie",
                description="Fuite 2",
                statut="disponible",
                demande_type="generale",
            )
            db.session.add_all([lead_reserved_by_other, lead_free])
            db.session.commit()

        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["leads_disponibles"], 1)

    def test_specialty_filters_non_geolocated_leads(self):
        artisan_id, token = self.create_artisan(
            "specialite@example.test",
            specialite="plomberie",
        )

        with agent.app.app_context():
            lead_matching = Lead(
                client_nom="Client Plomberie",
                client_telephone="0600000003",
                client_ville="Lyon",
                type_travaux="plomberie",
                description="Fuite sans géolocalisation",
                statut="disponible",
                demande_type="generale",
            )
            lead_other_trade = Lead(
                client_nom="Client Menuiserie",
                client_telephone="0600000004",
                client_ville="Lyon",
                type_travaux="menuiserie",
                description="Porte sans géolocalisation",
                statut="disponible",
                demande_type="generale",
            )
            db.session.add_all([lead_matching, lead_other_trade])
            db.session.commit()

        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["leads_disponibles"], 1)


if __name__ == "__main__":
    unittest.main()
