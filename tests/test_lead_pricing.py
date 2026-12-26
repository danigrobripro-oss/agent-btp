"""
BâtiSwift — tests/test_lead_pricing.py
Tests de la classification déterministe et de la tarification des leads
sur la grille de lancement à 4 niveaux (5 €, 10 €, 30 €, 50 €).

Aucun tarif à 100 € ne doit jamais être produit.
"""

import os
import time
import unittest
import uuid
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_pricing_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "true"
os.environ["STRIPE_SECRET_KEY"] = ""

import agent
from database import Artisan, Lead, LeadPaymentAttempt, db
from entitlements import Entitlement, SubscriptionEvent
from lead_pricing import (
    LEAD_CATEGORIES,
    classify_and_price_lead,
    evaluate_lead_quality,
)


class LeadPricingGridTests(unittest.TestCase):
    """Grille tarifaire serveur : exactement 4 niveaux, jamais 100 €."""

    def test_grid_has_exactly_four_levels_without_100_euros(self):
        self.assertEqual(
            set(LEAD_CATEGORIES.keys()),
            {"depannage", "intermediaire", "projet_moyen", "gros_projet"},
        )
        prices = sorted(cat["price_eur"] for cat in LEAD_CATEGORIES.values())
        self.assertEqual(prices, [5, 10, 30, 50])
        self.assertNotIn(100, prices)
        self.assertNotIn("construction_complete", LEAD_CATEGORIES)

    def test_categorie_1_depannage_5_euros(self):
        cases = [
            {"description": "Fuite d'eau sous évier dans la cuisine à réparer rapidement", "type_travaux": "plomberie", "urgence": "immediate"},
            {"description": "Serrure bloquée, impossible d'ouvrir la porte d'entrée", "type_travaux": "serrurerie", "urgence": "immediate"},
            {"description": "Prise électrique qui fait des étincelles, petite réparation ponctuelle", "type_travaux": "electricite", "nature_projet": "depannage"},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "depannage", data["description"])
            self.assertEqual(res["price_eur"], 5)
            self.assertEqual(res["price_cents"], 500)

    def test_categorie_2_intermediaire_10_euros(self):
        cases = [
            {"description": "Remplacement d'un chauffe-eau électrique 200L en panne", "nature_projet": "remplacement_equipement"},
            {"description": "Changement de tableau électrique vétuste dans un studio", "type_travaux": "electricite", "etendue_projet": "ponctuelle"},
            {"description": "Remplacement de 2 fenêtres PVC en rénovation", "nature_projet": "remplacement_equipement", "nb_equipements": 2},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "intermediaire", data["description"])
            self.assertEqual(res["price_eur"], 10)
            self.assertEqual(res["price_cents"], 1000)

    def test_categorie_3_projet_moyen_30_euros(self):
        cases = [
            {"description": "Rénovation partielle de salle de bain 6m2 avec douche à l'italienne", "nature_projet": "renovation_partielle", "surface_m2": 6},
            {"description": "Aménagement complet de combles 35m2", "nature_projet": "renovation_partielle", "surface_m2": 35},
            {"description": "Installation complète pompe à chaleur air-eau", "nature_projet": "installation_complete", "complexite": "elevee"},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "projet_moyen", data["description"])
            self.assertEqual(res["price_eur"], 30)
            self.assertEqual(res["price_cents"], 3000)

    def test_lot_unique_sur_construction_neuve_30_euros(self):
        """Un lot unique d'une construction neuve ne doit jamais dépasser 30 €."""
        cases = [
            {"description": "Réaliser uniquement le lot électricité d'une maison neuve", "nature_projet": "construction_neuve", "lot_unique_sur_neuf": True, "type_batiment": "maison_individuelle"},
            {"description": "Pose de carrelage uniquement sur construction neuve 90m2", "nature_projet": "construction_neuve", "lot_unique_sur_neuf": True, "surface_m2": 90},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "projet_moyen", data["description"])
            self.assertEqual(res["price_eur"], 30)

    def test_categorie_4_gros_projet_50_euros(self):
        """Rénovation complète, extension, gros chantier : jamais 100 €."""
        cases = [
            {"description": "Rénovation complète d'un appartement de 85m2 tous corps d'état", "nature_projet": "renovation_complete", "surface_m2": 85, "nb_corps_metier": 4},
            {"description": "Rénovation totale d'une maison de maître 160m2", "nature_projet": "renovation_complete", "surface_m2": 160},
            {"description": "Extension de maison en ossature bois 45m2", "nature_projet": "gros_chantier", "duree_estimee_jours": 30},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "gros_projet", data["description"])
            self.assertEqual(res["price_eur"], 50)
            self.assertEqual(res["price_cents"], 5000)

    def test_construction_complete_confirmed_capped_at_50_euros(self):
        """Même une construction complète confirmée reste plafonnée à 50 €."""
        data = {
            "description": "Projet de construction d'une maison individuelle neuve de 145m2 clé en main",
            "nature_projet": "construction_neuve",
            "construction_complete_confirmee": True,
            "type_batiment": "maison_individuelle",
            "surface_m2": 145,
            "stade_projet": "permis_de_construire",
            "nb_corps_metier": 5,
            "nombre_batiments": 1,
        }
        res = classify_and_price_lead(data)
        self.assertEqual(res["project_category"], "gros_projet")
        self.assertEqual(res["price_eur"], 50)
        self.assertLessEqual(res["price_cents"], 5000)

    def test_construction_neuve_incomplete_flagged_for_review(self):
        """Données manquantes : plafond 50 € et revue humaine explicite."""
        data = {
            "description": "Je voudrais faire construire un bâtiment",
            "nature_projet": "construction_neuve",
        }
        res = classify_and_price_lead(data)
        self.assertEqual(res["project_category"], "gros_projet")
        self.assertEqual(res["price_eur"], 50)
        self.assertTrue(res["needs_human_review"])

    def test_boolean_normalization_from_ai_strings(self):
        """bool("false") vaut True en Python : les chaînes IA doivent être normalisées."""
        base = {
            "description": "Construction neuve d'une maison individuelle",
            "nature_projet": "construction_neuve",
            "type_batiment": "maison_individuelle",
        }
        lot_true = classify_and_price_lead({**base, "lot_unique_sur_neuf": "true"})
        lot_false = classify_and_price_lead({**base, "lot_unique_sur_neuf": "false"})
        self.assertEqual(lot_true["project_category"], "projet_moyen")
        self.assertNotEqual(lot_false["project_category"], "projet_moyen")

        confirmed = classify_and_price_lead({**base, "construction_complete_confirmee": "false"})
        self.assertFalse(confirmed["project_details"]["construction_complete_confirmee"])

        from lead_pricing import _to_bool
        self.assertFalse(_to_bool("false"))
        self.assertFalse(_to_bool("False"))
        self.assertFalse(_to_bool("0"))
        self.assertFalse(_to_bool("non"))
        self.assertFalse(_to_bool(None))
        self.assertFalse(_to_bool(""))
        self.assertTrue(_to_bool(True))
        self.assertTrue(_to_bool("true"))
        self.assertTrue(_to_bool("1"))

    def test_quality_evaluation_is_independent_of_price(self):
        """Un dépannage à 5 € peut être un lead de très bonne qualité."""
        data = {
            "nom": "Jean Dupont",
            "telephone": "0612345678",
            "email": "jean.dupont@example.com",
            "description": "Fuite d'eau importante au niveau du raccord sous évier cuisine, couper l'eau nécessaire",
        }
        pricing = classify_and_price_lead(data)
        quality = evaluate_lead_quality(
            data,
            {"localisation": "Paris", "qualification_complete": True},
            pricing,
        )
        self.assertEqual(pricing["price_eur"], 5)
        self.assertEqual(quality["quality_level"], "elevee")
        self.assertGreaterEqual(quality["quality_score"], 70)

    def test_pricing_is_deterministic(self):
        data = {
            "description": "Rénovation complète d'un appartement de 85m2 tous corps d'état",
            "nature_projet": "renovation_complete",
            "surface_m2": 85,
            "nb_corps_metier": 4,
        }
        first = classify_and_price_lead(data)
        second = classify_and_price_lead(dict(data))
        self.assertEqual(first, second)


class LeadPricingIntegrationTests(unittest.TestCase):
    """Intégration base de données + paiement Stripe au prix réel du lead."""

    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        agent.app.config.update(
            TESTING=True,
            RATELIMIT_ENABLED=False,
            LEAD_PAYMENTS_ENABLED=True,
        )

    def setUp(self):
        self.client = agent.app.test_client()
        with agent.app.app_context():
            LeadPaymentAttempt.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
            self.artisan = Artisan(
                nom="Artisan Test",
                email=f"artisan.{uuid.uuid4()}@test.com",
                password_hash="test-hash",
                telephone="0600000001",
                ville="Paris",
                specialite="plomberie",
                confirmed=True,
                rayon=50,
                latitude=48.8566,
                longitude=2.3522,
            )
            db.session.add(self.artisan)
            db.session.commit()
            self.artisan_id = self.artisan.id
        self.headers = {
            "Authorization": f"Bearer {agent.create_token(self.artisan_id)}",
            "Content-Type": "application/json",
        }

    def _create_lead(self, **kwargs):
        with agent.app.app_context():
            payload = {
                "client_nom": "Client Test",
                "client_telephone": "0611223344",
                "client_ville": "Paris",
                "description": "Rénovation complète d'une maison de 100m2",
                "type_travaux": "maconnerie",
                "statut": "disponible",
                "latitude": 48.8566,
                "longitude": 2.3522,
                # Lead autorisé : les tests de paiement vérifient le parcours
                # commercial complet (réservation, paiement, tarification).
                "consentement_coordonnees": True,
            }
            payload.update(kwargs)
            lead = Lead(**payload)
            db.session.add(lead)
            db.session.commit()
            return lead.id

    def test_lead_public_preview_exposes_price_without_private_data(self):
        lead_id = self._create_lead(
            project_category="gros_projet",
            price_cents=5000,
            client_nom="Client Secret",
            client_telephone="0699999999",
        )
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            preview = lead.to_dict()
            self.assertEqual(preview["price_cents"], 5000)
            self.assertEqual(preview["price_eur"], 50)
            self.assertNotIn("client_nom", preview)
            self.assertNotIn("client_telephone", preview)
            contact = lead.to_dict(include_contact=True)
            self.assertEqual(contact["client_nom"], "Client Secret")

    @patch("stripe.PaymentIntent.create")
    def test_payment_intent_uses_lead_dynamic_price(self, mock_pi_create):
        """Le PaymentIntent doit utiliser le prix stocké du lead (30 € ici)."""
        def fake_create_intent(**kwargs):
            return {
                "id": f"pi_dyn_{kwargs['metadata']['attempt_id']}",
                "client_secret": f"secret_{kwargs['metadata']['attempt_id']}",
                "amount": kwargs["amount"],
                "currency": kwargs["currency"],
                "metadata": kwargs["metadata"],
                "status": "requires_payment_method",
            }
        mock_pi_create.side_effect = fake_create_intent

        lead_id = self._create_lead(
            project_category="projet_moyen",
            price_cents=3000,
        )

        req_key = str(uuid.uuid4())
        with patch.object(agent.stripe, "api_key", "sk_test_mock"):
            resp = self.client.post(
                "/api/create-payment-intent",
                headers=self.headers,
                json={"lead_id": lead_id, "request_key": req_key},
            )
        self.assertEqual(resp.status_code, 200, resp.get_json())

        mock_pi_create.assert_called_once()
        call_kwargs = mock_pi_create.call_args.kwargs
        self.assertEqual(call_kwargs["amount"], 3000)
        self.assertEqual(call_kwargs["currency"], "eur")

        with agent.app.app_context():
            attempt = LeadPaymentAttempt.query.filter_by(request_key=req_key).first()
            self.assertIsNotNone(attempt)
            self.assertEqual(attempt.amount_cents, 3000)

    @patch("stripe.PaymentIntent.create")
    def test_displayed_price_matches_paid_price_for_every_tier(self, mock_pi_create):
        """Prix affiché (fiche publique) == prix demandé au paiement."""
        def fake_create_intent(**kwargs):
            return {
                "id": f"pi_{kwargs['metadata']['attempt_id']}",
                "client_secret": f"secret_{kwargs['metadata']['attempt_id']}",
                "amount": kwargs["amount"],
                "currency": kwargs["currency"],
                "metadata": kwargs["metadata"],
                "status": "requires_payment_method",
            }
        mock_pi_create.side_effect = fake_create_intent

        for category, cents in (
            ("depannage", 500),
            ("intermediaire", 1000),
            ("projet_moyen", 3000),
            ("gros_projet", 5000),
        ):
            lead_id = self._create_lead(
                project_category=category,
                price_cents=cents,
            )
            req_key = str(uuid.uuid4())
            with patch.object(agent.stripe, "api_key", "sk_test_mock"):
                resp = self.client.post(
                    "/api/create-payment-intent",
                    headers=self.headers,
                    json={"lead_id": lead_id, "request_key": req_key},
                )
            self.assertEqual(resp.status_code, 200, resp.get_json())

            with agent.app.app_context():
                from pro_routes import _public_lead_card
                lead = db.session.get(Lead, lead_id)
                card = _public_lead_card(lead)
                self.assertEqual(card["price_eur"], cents / 100)
                attempt = LeadPaymentAttempt.query.filter_by(request_key=req_key).first()
                self.assertEqual(attempt.amount_cents, cents)
                self.assertEqual(card["price_eur"] * 100, attempt.amount_cents)

    def test_client_cannot_inject_price_or_amount(self):
        """Le montant et le prix ne sont jamais acceptés depuis la requête."""
        lead_id = self._create_lead(price_cents=500)
        req_key = str(uuid.uuid4())
        with patch.object(agent.stripe, "api_key", "sk_test_mock"):
            resp = self.client.post(
                "/api/create-payment-intent",
                headers=self.headers,
                json={
                    "lead_id": lead_id,
                    "request_key": req_key,
                    "amount": 1,
                    "currency": "eur",
                },
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("serveur", resp.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
