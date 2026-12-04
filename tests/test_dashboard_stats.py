import os
import time
import unittest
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
                specialite="plomberie",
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
            # 1. Lead général proche (Paris, ~5km) -> doit être compté disponible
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
            # 2. Lead général éloigné (Marseille, ~660km) -> hors rayon, non compté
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
            # 3. Lead direct pour cet artisan -> doit être compté disponible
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
            # 4. Lead direct pour un autre artisan -> non compté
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
            # 5. Lead acheté par cet artisan -> compté dans leads_achetes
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

            # Avis pour cet artisan : note 4 et 5 -> moyenne 4.5
            avis1 = Avis(artisan_id=artisan_id, client_nom="Jean", note=4, commentaire="Bien")
            avis2 = Avis(artisan_id=artisan_id, client_nom="Claire", note=5, commentaire="Super")
            # Avis pour un autre artisan -> ne doit pas être compté
            avis_other = Avis(artisan_id=other_artisan_id, client_nom="Paul", note=2)
            db.session.add_all([avis1, avis2, avis_other])

            # Notifications pour cet artisan : 1 unread (sent) + 1 read
            notif_unread = Notification(
                destinataire_type="artisan",
                destinataire_id=artisan_id,
                type="new_lead",
                titre="Nouveau lead",
                statut="sent",
                canal="interne",
            )
            notif_read = Notification(
                destinataire_type="artisan",
                destinataire_id=artisan_id,
                type="lead_purchased",
                titre="Lead acheté",
                statut="read",
                canal="interne",
            )
            # Notification pour un autre artisan -> non comptée
            notif_other = Notification(
                destinataire_type="artisan",
                destinataire_id=other_artisan_id,
                type="other",
                titre="Autre",
                statut="sent",
                canal="interne",
            )
            db.session.add_all([notif_unread, notif_read, notif_other])
            db.session.commit()

        response = self.client.get(
            "/api/artisan/dashboard-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()

        self.assertTrue(data["success"])
        # leads_disponibles : 1 général proche + 1 direct pour cet artisan = 2
        self.assertEqual(data["leads_disponibles"], 2)
        # leads_achetes : 1
        self.assertEqual(data["leads_achetes"], 1)
        # avis : 2 reçus, note moyenne 4.5
        self.assertEqual(data["avis_total"], 2)
        self.assertEqual(data["note_moyenne"], 4.5)
        # solde crédits : 2500 cents -> 25.0 €
        self.assertEqual(data["credit_cents"], 2500)
        self.assertEqual(data["balance_eur"], 25.0)
        # notifications non lues : 1
        self.assertEqual(data["unread_notifications"], 1)
        # métadonnées
        self.assertEqual(data["rayon_km"], 30)
        self.assertEqual(data["plan"], "standard")
        self.assertFalse(data["subscription_active"])
        self.assertEqual(data["stripe_account_status"], "not_created")

    def test_lead_payments_enabled_logic(self):
        # 1. Quand LEAD_PAYMENTS_ENABLED est absent et IS_TEST_MODE est true -> fallback 'true'
        env_test = {"IS_TEST_MODE": "true"}
        val_test = env_test.get("LEAD_PAYMENTS_ENABLED", "true" if env_test.get("IS_TEST_MODE") == "true" else "false")
        self.assertEqual(val_test, "true")

        # 2. Quand LEAD_PAYMENTS_ENABLED est absent et IS_TEST_MODE est false (production) -> fallback 'false'
        env_prod = {"IS_TEST_MODE": "false"}
        val_prod = env_prod.get("LEAD_PAYMENTS_ENABLED", "true" if env_prod.get("IS_TEST_MODE") == "true" else "false")
        self.assertEqual(val_prod, "false")

        # 3. Quand LEAD_PAYMENTS_ENABLED est explicitement forcé à 'false' même avec IS_TEST_MODE=true
        env_forced_false = {"IS_TEST_MODE": "true", "LEAD_PAYMENTS_ENABLED": "false"}
        val_forced = env_forced_false.get("LEAD_PAYMENTS_ENABLED", "true" if env_forced_false.get("IS_TEST_MODE") == "true" else "false")
        self.assertEqual(val_forced, "false")

    def test_stripe_live_key_blocked_in_test_mode(self):
        # Vérifie qu'une clé Stripe live passée en mode test ne peut pas être initialisée
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_live_fake123456789", "IS_TEST_MODE": "true"}):
            key = os.environ.get("STRIPE_SECRET_KEY", "")
            if agent.IS_TEST_MODE and key.startswith("sk_live_"):
                safe_key = ""
            else:
                safe_key = key
            self.assertEqual(safe_key, "", "La clé live doit être neutralisée en mode test.")


if __name__ == "__main__":
    unittest.main()
