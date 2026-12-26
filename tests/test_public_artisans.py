import os
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError


os.environ["DATABASE_URL"] = "sqlite://"
os.environ["IS_TEST_MODE"] = "true"

import agent
from database import (
    Artisan,
    Lead,
    LeadPaymentAttempt,
    db,
    migrate_direct_request_columns,
    migrate_public_profile_column,
)
from entitlements import Entitlement, SubscriptionEvent


class PublicArtisanApiTests(unittest.TestCase):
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
            LEAD_PAYMENTS_ENABLED=True,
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
        self._request_ip_counter = 0

    def test_password_policy_and_production_signing_key_validation(self):
        self.assertFalse(agent.is_valid_password("shortpass1"))
        self.assertTrue(agent.is_valid_password("correct horse"))
        self.assertFalse(agent.is_valid_password("            "))
        self.assertFalse(agent.is_valid_password("x" * 257))

        development = {"FLASK_ENV": "development"}
        self.assertTrue(agent.validate_production_config(development))

        weak = {
            "APP_ENV": "production",
            "SECRET_KEY": "short",
            "JWT_SECRET": "another-short-value",
        }
        with self.assertRaises(RuntimeError):
            agent.validate_production_config(weak)

        same = {
            "APP_ENV": "production",
            "SECRET_KEY": "s" * 40,
            "JWT_SECRET": "s" * 40,
        }
        with self.assertRaises(RuntimeError):
            agent.validate_production_config(same)

        valid = {
            "APP_ENV": "production",
            "SECRET_KEY": "s" * 40,
            "JWT_SECRET": "j" * 40,
            "JWT_EXPIRATION_HOURS": "720",
            "ADMIN_SECRET": "a" * 40,
            "DATABASE_URL": "postgresql://user:password@host:5432/dbname",
        }
        self.assertTrue(agent.validate_production_config(valid))

    def test_registration_enforces_stronger_password_without_external_calls(self):
        payload = {
            "nom": "Client Test",
            "email": "password-policy@example.test",
            "password": "shortpass1",
            "telephone": "0600000000",
            "ville": "Paris",
            "role": "client",
        }
        with patch.object(agent, "geocode_ville", return_value=(None, None)), patch.object(
            agent, "send_confirmation_email", return_value=True
        ):
            rejected = self.client.post("/api/artisan/register", json=payload)
            self.assertEqual(rejected.status_code, 400)
            payload["password"] = "correct horse"
            accepted = self.client.post("/api/artisan/register", json=payload)

        self.assertEqual(accepted.status_code, 201)

    def create_artisan(
        self,
        email,
        role="artisan",
        confirmed=True,
        profil_public=True,
        latitude=48.856612,
        longitude=2.352251,
    ):
        with agent.app.app_context():
            artisan = Artisan(
                nom="Test account",
                email=email,
                password_hash="test-hash",
                telephone="+33123456789",
                ville="Paris",
                latitude=latitude,
                longitude=longitude,
                specialite="Plomberie; Peinture",
                role=role,
                confirmed=confirmed,
                profil_public=profil_public,
                nom_entreprise="Entreprise Test",
                adresse="12 rue privée",
                siret="12345678901234",
                stripe_customer_id="private-stripe-id",
            )
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    def test_map_only_returns_public_confirmed_artisans_and_allowlisted_fields(self):
        public = self.create_artisan("public@example.test")
        self.create_artisan("private@example.test", profil_public=False)
        self.create_artisan("unconfirmed@example.test", confirmed=False)
        self.create_artisan("client@example.test", role="client")

        response = self.client.get(
            "/api/artisans/public/map?lat=48.8566&lon=2.3522&rayon=50"
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["total"], 1)
        profile = data["artisans"][0]
        self.assertEqual(profile["id"], public)
        self.assertEqual(
            set(profile),
            {"id", "nom_entreprise", "specialites", "ville", "latitude", "longitude"},
        )
        self.assertEqual(profile["latitude"], 48.86)
        self.assertEqual(profile["longitude"], 2.35)
        self.assertNotIn("email", profile)
        self.assertNotIn("telephone", profile)
        self.assertNotIn("adresse", profile)
        self.assertNotIn("siret", profile)
        self.assertNotIn("stripe_customer_id", profile)

        filtered = self.client.get(
            "/api/artisans/public/map?lat=48.8566&lon=2.3522&rayon=50"
            "&specialite=plomberie"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.get_json()["total"], 1)

    def test_profile_detail_hides_private_and_unconfirmed_artisans(self):
        private = self.create_artisan("private@example.test", profil_public=False)
        unconfirmed = self.create_artisan(
            "unconfirmed@example.test",
            confirmed=False,
        )
        public = self.create_artisan("public@example.test")

        self.assertEqual(
            self.client.get(f"/api/artisans/public/{private}").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/artisans/public/{unconfirmed}").status_code,
            404,
        )
        response = self.client.get(f"/api/artisans/public/{public}")
        self.assertEqual(response.status_code, 200)
        profile = response.get_json()["artisan"]
        self.assertEqual(
            set(profile),
            {"id", "nom_entreprise", "specialites", "ville"},
        )
        self.assertNotIn("telephone", profile)
        self.assertNotIn("adresse", profile)
        self.assertNotIn("stripe_customer_id", profile)

    def test_artisan_can_toggle_only_its_own_publication_flag_as_a_boolean(self):
        artisan = self.create_artisan(
            "owner@example.test",
            profil_public=False,
        )
        other_artisan = self.create_artisan(
            "other@example.test",
            profil_public=False,
        )
        headers = {"Authorization": "Bearer " + agent.create_token(artisan)}

        unauthenticated = self.client.put(
            "/api/artisan/settings",
            json={"profil_public": True},
        )
        self.assertEqual(unauthenticated.status_code, 401)

        response = self.client.put(
            "/api/artisan/settings",
            json={"profil_public": True},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            self.assertTrue(db.session.get(Artisan, artisan).profil_public)

        invalid = self.client.put(
            "/api/artisan/settings",
            json={"profil_public": "true"},
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 400)

        disabled = self.client.put(
            "/api/artisan/settings",
            json={"profil_public": False},
            headers=headers,
        )
        self.assertEqual(disabled.status_code, 200)
        other_headers = {
            "Authorization": "Bearer " + agent.create_token(other_artisan)
        }
        cross_account = self.client.put(
            "/api/artisan/settings",
            json={"profil_public": True, "artisan_id": artisan},
            headers=other_headers,
        )
        self.assertEqual(cross_account.status_code, 200)
        with agent.app.app_context():
            self.assertFalse(db.session.get(Artisan, artisan).profil_public)
            self.assertTrue(db.session.get(Artisan, other_artisan).profil_public)
        self.assertEqual(
            self.client.get(f"/api/artisans/public/{artisan}").status_code,
            404,
        )

    def test_map_rejects_invalid_coordinates_and_radius(self):
        response = self.client.get(
            "/api/artisans/public/map?lat=NaN&lon=2.35&rayon=50"
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.get(
            "/api/artisans/public/map?lat=48.86&lon=2.35&rayon=501"
        )
        self.assertEqual(response.status_code, 400)

    def direct_request_payload(self, submission_key=None):
        return {
            "client_nom": "Camille Test",
            "client_telephone": "06 12 34 56 78",
            "client_ville": "Paris",
            "description": "Remplacer un robinet qui fuit dans la cuisine.",
            "type_travaux": "plomberie",
            "urgence": "normale",
            "consentement_coordonnees": True,
            "submission_key": submission_key or str(uuid.uuid4()),
        }

    def post_direct_request(
        self,
        artisan_id,
        payload=None,
        headers=None,
        coordinates=(48.8566, 2.3522),
    ):
        self._request_ip_counter += 1
        remote_addr = f"198.51.100.{self._request_ip_counter}"
        with patch("agent.geocode_ville", return_value=coordinates):
            return self.client.post(
                f"/api/artisans/public/{artisan_id}/requests",
                json=payload or self.direct_request_payload(),
                headers=headers or {},
                environ_overrides={"REMOTE_ADDR": remote_addr},
            )

    def test_direct_request_is_targeted_unpurchased_and_private_from_other_artisans(self):
        target_id = self.create_artisan("target@example.test")
        other_id = self.create_artisan("other@example.test")
        payload = self.direct_request_payload()
        payload["client_ville"] = "Lyon"
        response = self.post_direct_request(
            target_id,
            payload,
            coordinates=(45.764, 4.8357),
        )

        self.assertEqual(response.status_code, 201)
        lead_id = response.get_json()["lead_id"]
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertEqual(lead.demande_type, "directe")
            self.assertEqual(lead.direct_artisan_id, target_id)
            self.assertIsNone(lead.artisan_id)
            self.assertEqual(lead.statut, "disponible")
            self.assertTrue(lead.consentement_coordonnees)
            self.assertIsNotNone(lead.consentement_at)
            self.assertEqual(lead.consentement_version, "direct-request-v1")
            self.assertEqual(
                lead.get_historique()[0]["type"],
                "demande_directe_creee",
            )
            preview = lead.to_dict()
            self.assertNotIn("client_nom", preview)
            self.assertNotIn("client_telephone", preview)
            self.assertNotIn("consentement_version", preview)

        self.assertEqual(self.client.get("/api/leads/available").get_json()["total"], 0)
        self.assertEqual(self.client.get("/api/leads/map").get_json()["total"], 0)
        self.assertEqual(self.client.get("/api/map/stats").get_json()["total_leads"], 0)
        self.assertEqual(self.client.get("/api/stats").get_json()["leads_total"], 0)
        target_headers = {
            "Authorization": "Bearer " + agent.create_token(target_id)
        }
        other_headers = {
            "Authorization": "Bearer " + agent.create_token(other_id)
        }
        target_leads = self.client.get(
            "/api/artisan/leads",
            headers=target_headers,
        ).get_json()["available"]
        other_leads = self.client.get(
            "/api/artisan/leads",
            headers=other_headers,
        ).get_json()["available"]
        self.assertEqual([item["id"] for item in target_leads], [lead_id])
        self.assertEqual(other_leads, [])
        self.assertEqual(target_leads[0]["demande_type"], "directe")
        self.assertNotIn("client_nom", target_leads[0])
        self.assertNotIn("client_telephone", target_leads[0])

    def test_direct_request_requires_consent_and_public_confirmed_target(self):
        private_id = self.create_artisan(
            "private-target@example.test",
            profil_public=False,
        )
        unconfirmed_id = self.create_artisan(
            "unconfirmed-target@example.test",
            confirmed=False,
        )
        payload = self.direct_request_payload()

        self.assertEqual(
            self.post_direct_request(private_id, payload).status_code,
            404,
        )
        self.assertEqual(
            self.post_direct_request(unconfirmed_id, payload).status_code,
            404,
        )
        self.assertEqual(
            self.post_direct_request(999999, payload).status_code,
            404,
        )

        public_id = self.create_artisan("public-target@example.test")
        payload["consentement_coordonnees"] = False
        response = self.post_direct_request(public_id, payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("consentement", response.get_json()["error"].lower())

    def test_direct_request_validation_identity_and_idempotency(self):
        target_id = self.create_artisan("target@example.test")
        client_id = self.create_artisan(
            "client@example.test",
            role="client",
        )
        payload = self.direct_request_payload()
        client_headers = {
            "Authorization": "Bearer " + agent.create_token(client_id)
        }

        invalid = dict(payload, type_travaux="inconnu")
        self.assertEqual(
            self.post_direct_request(target_id, invalid).status_code,
            400,
        )
        self.assertEqual(
            self.post_direct_request(
                target_id,
                payload,
                {"Authorization": "Bearer invalid-token"},
            ).status_code,
            401,
        )

        first = self.post_direct_request(target_id, payload, client_headers)
        self.assertEqual(first.status_code, 201)
        lead_id = first.get_json()["lead_id"]
        replay = self.post_direct_request(target_id, payload, client_headers)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.get_json()["duplicate"])
        self.assertEqual(replay.get_json()["lead_id"], lead_id)

        changed_payload = dict(payload, description="Autre demande de travaux pour ce même artisan.")
        changed = self.post_direct_request(target_id, changed_payload, client_headers)
        self.assertEqual(changed.status_code, 409)
        own_leads = self.client.get(
            "/api/client/leads",
            headers=client_headers,
        ).get_json()["leads"]
        self.assertEqual(len(own_leads), 1)
        self.assertEqual(own_leads[0]["demande_type"], "directe")
        self.assertNotIn("client_telephone", own_leads[0])
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertEqual(lead.client_id, client_id)
            self.assertEqual(Lead.query.count(), 1)

    def test_existing_general_leads_keep_the_default_marketplace_path(self):
        artisan_id = self.create_artisan("artisan@example.test")
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client Test",
                client_telephone="06 00 00 00 00",
                client_ville="Paris",
                description="Réparer une fuite d'eau.",
                type_travaux="plomberie",
                statut="disponible",
            )
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id
            self.assertEqual(lead.demande_type, "generale")

        available = self.client.get("/api/leads/available").get_json()["leads"]
        self.assertEqual([item["id"] for item in available], [lead_id])
        artisan_leads = self.client.get(
            "/api/artisan/leads",
            headers={"Authorization": "Bearer " + agent.create_token(artisan_id)},
        ).get_json()["available"]
        self.assertEqual([item["id"] for item in artisan_leads], [lead_id])
        self.assertEqual(artisan_leads[0]["demande_type"], "generale")

    def test_unpurchased_lead_apis_return_only_allowlisted_preview_fields(self):
        artisan_id = self.create_artisan("preview-artisan@example.test")
        client_id = self.create_artisan("preview-client@example.test", role="client")
        with agent.app.app_context():
            lead = Lead(
                client_id=client_id,
                client_nom="Private Client",
                client_telephone="0612345678",
                client_ville="Private City",
                description="Contact me at private@example.test, address 12 rue Test.",
                type_travaux="plomberie",
                statut="disponible",
                latitude=48.85,
                longitude=2.35,
                photos='["client-address-photo.jpg"]',
                tags='["private note"]',
                surface_estimee="87 m2",
                budget_estime=25000,
            )
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id

        expected_fields = {
            "id", "type_travaux", "demande_type", "urgence", "statut", "date_creation",
            # Tarification dynamique : le prix serveur est public, aucune
            # donnée personnelle n'est exposée dans le preview.
            "sector", "project_category", "price_cents", "price_eur",
            "quality_score", "quality_level", "needs_human_review",
        }
        public = self.client.get("/api/leads/available").get_json()["leads"][0]
        artisan_response = self.client.get(
            "/api/artisan/leads",
            headers={"Authorization": "Bearer " + agent.create_token(artisan_id)},
        ).get_json()
        private_preview = artisan_response["available"][0]
        self.assertEqual(public["id"], lead_id)
        self.assertEqual(set(public), expected_fields)
        self.assertEqual(set(private_preview), expected_fields | {"distance_km"})
        self.assertEqual(public["price_eur"], 10)
        self.assertEqual(public["price_cents"], 1000)
        for field in (
            "client_id", "client_ville", "client_nom", "client_telephone",
            "description", "photos", "tags", "surface_estimee", "budget_estime",
        ):
            self.assertNotIn(field, public)
            self.assertNotIn(field, private_preview)

        own = self.client.get(
            "/api/client/leads",
            headers={"Authorization": "Bearer " + agent.create_token(client_id)},
        )
        self.assertEqual(own.status_code, 200)
        self.assertEqual(
            own.get_json()["leads"][0]["description"],
            "Contact me at private@example.test, address 12 rue Test.",
        )
        self.assertNotIn("client_id", own.get_json()["leads"][0])
        wrong_role = self.client.get(
            "/api/client/leads",
            headers={"Authorization": "Bearer " + agent.create_token(artisan_id)},
        )
        self.assertEqual(wrong_role.status_code, 403)

    def test_direct_request_feature_gate_and_targeted_purchase_authorization(self):
        target_id = self.create_artisan("target@example.test")
        other_id = self.create_artisan("other@example.test")
        payload = self.direct_request_payload()
        previous = agent.app.config["DIRECT_REQUESTS_ENABLED"]
        try:
            agent.app.config["DIRECT_REQUESTS_ENABLED"] = False
            disabled = self.post_direct_request(target_id, payload)
            self.assertEqual(disabled.status_code, 503)
            with agent.app.app_context():
                self.assertEqual(Lead.query.count(), 0)
        finally:
            agent.app.config["DIRECT_REQUESTS_ENABLED"] = previous

        lead_response = self.post_direct_request(target_id, payload)
        lead_id = lead_response.get_json()["lead_id"]
        other_headers = {
            "Authorization": "Bearer " + agent.create_token(other_id)
        }
        target_headers = {
            "Authorization": "Bearer " + agent.create_token(target_id)
        }
        def fake_create_intent(**kwargs):
            return SimpleNamespace(
                id="pi_test_direct_target",
                client_secret="pi_test_secret",
                amount=kwargs["amount"],
                currency=kwargs["currency"],
                metadata=kwargs["metadata"],
                status="requires_payment_method",
            )

        with patch.object(agent.stripe, "api_key", "sk_test_local"), patch.object(
            agent.stripe.PaymentIntent,
            "create",
            side_effect=fake_create_intent,
        ) as create_intent:
            denied = self.client.post(
                "/api/create-payment-intent",
                json={
                    "lead_id": lead_id,
                    "request_key": str(uuid.uuid4()),
                },
                headers=other_headers,
            )
            self.assertEqual(denied.status_code, 403)
            create_intent.assert_not_called()

            allowed = self.client.post(
                "/api/create-payment-intent",
                json={
                    "lead_id": lead_id,
                    "request_key": str(uuid.uuid4()),
                },
                headers=target_headers,
            )
            self.assertEqual(allowed.status_code, 200)
            create_intent.assert_called_once()

    def test_stripe_webhook_cannot_attribute_a_direct_lead_to_another_artisan(self):
        target_id = self.create_artisan("target@example.test")
        other_id = self.create_artisan("other@example.test")
        response = self.post_direct_request(target_id)
        lead_id = response.get_json()["lead_id"]
        event = {
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_test_wrong_target",
                    "metadata": {
                        "lead_id": str(lead_id),
                        "artisan_id": str(other_id),
                    },
                }
            },
        }

        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test_local"}):
            with patch.object(
                agent.stripe.Webhook,
                "construct_event",
                return_value=event,
            ):
                webhook = self.client.post(
                    "/api/webhook/stripe",
                    data=b"{}",
                    headers={"Stripe-Signature": "test-signature"},
                )

        self.assertEqual(webhook.status_code, 200)
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            self.assertEqual(lead.statut, "disponible")
            self.assertIsNone(lead.artisan_id)

    def test_direct_request_rate_limit_rejects_excess_submissions(self):
        target_id = self.create_artisan("target@example.test")
        statuses = []
        for _ in range(6):
            payload = self.direct_request_payload()
            with patch("agent.geocode_ville", return_value=(48.8566, 2.3522)):
                response = self.client.post(
                    f"/api/artisans/public/{target_id}/requests",
                    json=payload,
                    environ_overrides={"REMOTE_ADDR": "203.0.113.77"},
                )
            statuses.append(response.status_code)

        self.assertEqual(statuses[:5], [201] * 5)
        self.assertEqual(statuses[5], 429)
        with agent.app.app_context():
            self.assertEqual(Lead.query.count(), 5)

    def test_direct_request_migration_preserves_existing_leads_and_is_idempotent(self):
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE artisans (id INTEGER PRIMARY KEY, nom TEXT NOT NULL)"
            ))
            connection.execute(text(
                "INSERT INTO artisans (id, nom) VALUES (7, 'Historique')"
            ))
            connection.execute(text(
                "CREATE TABLE leads (id INTEGER PRIMARY KEY, description TEXT)"
            ))
            connection.execute(text(
                "INSERT INTO leads (id, description) VALUES (9, 'Demande historique')"
            ))

        migrate_public_profile_column(engine)
        migrate_direct_request_columns(engine)
        migrate_direct_request_columns(engine)

        with engine.begin() as connection:
            artisan = connection.execute(text(
                "SELECT id, nom, profil_public FROM artisans WHERE id = 7"
            )).one()
            lead = connection.execute(text(
                "SELECT id, description, direct_artisan_id, demande_type, "
                "consentement_coordonnees, consentement_at, consentement_version, "
                "submission_key FROM leads WHERE id = 9"
            )).one()
            self.assertEqual(tuple(artisan), (7, "Historique", 0))
            self.assertEqual(lead.id, 9)
            self.assertEqual(lead.description, "Demande historique")
            self.assertIsNone(lead.direct_artisan_id)
            self.assertEqual(lead.demande_type, "generale")
            self.assertEqual(lead.consentement_coordonnees, 0)
            self.assertIsNone(lead.consentement_at)
            self.assertIsNone(lead.consentement_version)
            self.assertIsNone(lead.submission_key)
            connection.execute(text(
                "INSERT INTO leads (id, description, submission_key) "
                "VALUES (10, 'Nouvelle demande', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')"
            ))
            with self.assertRaises(IntegrityError):
                connection.execute(text(
                    "INSERT INTO leads (id, description, submission_key) "
                    "VALUES (11, 'Doublon', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')"
                ))
        engine.dispose()

    def test_sqlite_migration_is_additive_private_by_default_and_idempotent(self):
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE artisans (id INTEGER PRIMARY KEY, nom TEXT NOT NULL)"
            ))
            connection.execute(text(
                "INSERT INTO artisans (id, nom) VALUES (7, 'Historique')"
            ))

        migrate_public_profile_column(engine)
        migrate_public_profile_column(engine)

        with engine.connect() as connection:
            row = connection.execute(text(
                "SELECT id, nom, profil_public FROM artisans WHERE id = 7"
            )).one()
            self.assertEqual(tuple(row), (7, "Historique", 0))
            connection.execute(text(
                "UPDATE artisans SET profil_public = 1 WHERE id = 7"
            ))
            self.assertEqual(
                connection.execute(text(
                    "SELECT profil_public FROM artisans WHERE id = 7"
                )).scalar_one(),
                1,
            )
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
