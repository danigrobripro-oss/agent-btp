"""
BâtiSwift — tests/test_lead_pricing.py
Tests automatisés exhaustifs pour la classification des projets,
la grille tarifaire sur 5 niveaux (5 €, 10 €, 30 €, 50 €, 100 €)
et l'intégration des paiements Stripe dynamiques.
"""

import os
import time
import unittest
import uuid
from unittest.mock import patch, MagicMock

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_pricing_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "true"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_mock"

import agent
from database import db, Artisan, Lead, LeadPaymentAttempt
import lead_pricing
from lead_pricing import (
    classify_and_price_lead,
    evaluate_lead_quality,
    LEAD_CATEGORIES,
)


class LeadPricingClassificationTests(unittest.TestCase):
    """Vérifie le moteur de règles déterministe pour chaque cas métier."""

    def test_categorie_1_depannage_5_euros(self):
        """Dépannage ponctuel, urgence simple ou petite réparation rapide."""
        cases = [
            {"description": "Fuite d'eau sous évier dans la cuisine à réparer rapidement", "type_travaux": "plomberie", "urgence": "immediate"},
            {"description": "Serrure bloquée, impossible d'ouvrir la porte d'entrée", "type_travaux": "serrurerie", "urgence": "immediate"},
            {"description": "Prise électrique qui fait des étincelles, petite réparation ponctuelle", "type_travaux": "electricite", "nature_projet": "depannage"},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "depannage", f"Échec pour {data['description']}")
            self.assertEqual(res["price_eur"], 5)
            self.assertEqual(res["price_cents"], 500)

    def test_categorie_2_intermediaire_10_euros(self):
        """Remplacement d'équipement simple ou intervention technique ciblée."""
        cases = [
            {"description": "Remplacement d'un chauffe-eau électrique 200L en panne", "nature_projet": "remplacement_equipement"},
            {"description": "Changement de tableau électrique vétuste dans un studio", "type_travaux": "electricite", "etendue_projet": "ponctuelle"},
            {"description": "Remplacement de 2 fenêtres PVC en rénovation", "nature_projet": "remplacement_equipement", "nb_equipements": 2},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "intermediaire", f"Échec pour {data['description']}")
            self.assertEqual(res["price_eur"], 10)
            self.assertEqual(res["price_cents"], 1000)

    def test_categorie_3_projet_moyen_30_euros(self):
        """Rénovation partielle, installation complète d'équipement."""
        cases = [
            {"description": "Rénovation partielle de salle de bain 6m2 avec douche à l'italienne et carrelage", "nature_projet": "renovation_partielle", "surface_m2": 6},
            {"description": "Aménagement complet de combles 35m2", "nature_projet": "renovation_partielle", "surface_m2": 35},
            {"description": "Installation complète pompe à chaleur air-eau avec dépose ancienne chaudière", "nature_projet": "installation_complete", "complexite": "elevee"},
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "projet_moyen", f"Échec pour {data['description']}")
            self.assertEqual(res["price_eur"], 30)
            self.assertEqual(res["price_cents"], 3000)

    def test_categorie_3_lot_unique_sur_construction_neuve_30_euros(self):
        """Une intervention limitée à un lot d'une construction neuve ne doit JAMAIS valoir 100 €."""
        cases = [
            {
                "description": "Recherche artisan électricien pour réaliser uniquement le lot électricité d'une maison neuve",
                "nature_projet": "construction_neuve",
                "lot_unique_sur_neuf": True,
                "type_batiment": "maison_individuelle",
            },
            {
                "description": "Pose de carrelage uniquement sur construction neuve 90m2",
                "nature_projet": "construction_neuve",
                "lot_unique_sur_neuf": True,
                "type_batiment": "maison_individuelle",
                "surface_m2": 90,
            },
            {
                "description": "Plomberie et sanitaires seulement pour maison neuve en cours de chantier",
                "nature_projet": "construction_neuve",
                "lot_unique_sur_neuf": True,
            },
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "projet_moyen", f"Échec pour {data['description']}")
            self.assertEqual(res["price_eur"], 30)
            self.assertFalse(res["project_details"]["construction_complete_confirmee"])

    def test_categorie_4_gros_projet_50_euros(self):
        """Rénovation complète, extension, surélévation, gros chantier (JAMAIS 100 €)."""
        cases = [
            {
                "description": "Rénovation complète d'un appartement de 85m2 tous corps d'état (électricité, plomberie, sols, peintures)",
                "nature_projet": "renovation_complete",
                "surface_m2": 85,
                "nb_corps_metier": 4,
            },
            {
                "description": "Rénovation totale d'une maison de maître 160m2",
                "nature_projet": "renovation_complete",
                "surface_m2": 160,
            },
            {
                "description": "Extension de maison en ossature bois 45m2 avec ouverture de mur porteur",
                "nature_projet": "gros_chantier",
                "duree_estimee_jours": 30,
            },
        ]
        for data in cases:
            res = classify_and_price_lead(data)
            self.assertEqual(res["project_category"], "gros_projet", f"Échec pour {data['description']}")
            self.assertEqual(res["price_eur"], 50)
            self.assertEqual(res["price_cents"], 5000)
            # Règle impérative : une rénovation même lourde n'est jamais à 100 €
            self.assertNotEqual(res["project_category"], "construction_complete")

    def test_categorie_5_construction_complete_batiment_100_euros(self):
        """Construction complète d'un bâtiment qualifiée avec type, surface, stade et lots multiples."""
        data = {
            "description": "Projet de construction d'une maison individuelle neuve contemporaine de 145m2 clé en main",
            "nature_projet": "construction_neuve",
            "construction_complete_confirmee": True,
            "type_batiment": "maison_individuelle",
            "surface_m2": 145,
            "stade_projet": "permis_de_construire",
            "nb_corps_metier": 5,
            "nombre_batiments": 1,
        }
        res = classify_and_price_lead(data)
        self.assertEqual(res["project_category"], "construction_complete")
        self.assertEqual(res["price_eur"], 100)
        self.assertEqual(res["price_cents"], 10000)
        self.assertTrue(res["project_details"]["construction_complete_confirmee"])
        self.assertEqual(res["classification_confidence"], "high")

    def test_construction_neuve_incomplete_ne_vaut_pas_100_euros(self):
        """Une demande neuve non confirmée ou sans détails est plafonnée à 50 € avec revue humaine."""
        data = {
            "description": "Je voudrais faire construire un bâtiment",
            "nature_projet": "construction_neuve",
            "construction_complete_confirmee": False,
        }
        res = classify_and_price_lead(data)
        self.assertEqual(res["project_category"], "gros_projet")
        self.assertEqual(res["price_eur"], 50)
        self.assertTrue(res["needs_human_review"])
        self.assertEqual(res["classification_confidence"], "low")

    def test_evaluation_qualite_lead(self):
        """Vérifie l'évaluation de la qualité indépendamment de la catégorie tarifaire."""
        # Lead de dépannage (5 €) mais très qualifié
        depannage_complet = {
            "nom": "Jean Dupont",
            "telephone": "0612345678",
            "email": "jean.dupont@example.com",
            "adresse": "12 rue de la Paix, 75002 Paris",
            "description": "Fuite d'eau importante au niveau du raccord sous évier cuisine, couper l'eau nécessaire",
        }
        pricing = classify_and_price_lead(depannage_complet)
        quality = evaluate_lead_quality(depannage_complet, {"localisation": "Paris", "qualification_complete": True}, pricing)
        self.assertEqual(pricing["price_eur"], 5)
        self.assertEqual(quality["quality_level"], "elevee")
        self.assertGreaterEqual(quality["quality_score"], 70)


class LeadPricingIntegrationTests(unittest.TestCase):
    """Vérifie l'intégration en base et dans l'API Flask."""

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
            Artisan.query.delete()
            db.session.commit()

            # Créer un artisan test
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

        self.token = agent.create_token(self.artisan_id)
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    def test_lead_to_dict_includes_pricing_and_quality(self):
        """Lead.to_dict() doit exposer les informations de catégorie et de tarif."""
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client Test",
                client_telephone="0611223344",
                client_ville="Paris",
                description="Rénovation complète d'une maison de 100m2",
                type_travaux="maconnerie",
                project_category="gros_projet",
                price_cents=5000,
                quality_score=85,
                quality_level="elevee",
                statut="disponible",
                latitude=48.8566,
                longitude=2.3522,
            )
            lead.set_project_details({"surface_m2": 100, "nature_projet": "renovation_complete"})
            db.session.add(lead)
            db.session.commit()

            d = lead.to_dict()
            self.assertEqual(d["project_category"], "gros_projet")
            self.assertEqual(d["price_eur"], 50)
            self.assertEqual(d["price_cents"], 5000)
            self.assertEqual(d["quality_level"], "elevee")
            self.assertEqual(d["project_details"].get("surface_m2"), 100)

    @patch("stripe.PaymentIntent.create")
    def test_create_payment_intent_uses_lead_dynamic_price(self, mock_pi_create):
        """Le PaymentIntent doit utiliser le prix du lead (ex: 30 € pour projet_moyen)."""
        def fake_create_intent(**kwargs):
            return {
                "id": f"pi_dyn_test_{kwargs['metadata']['attempt_id']}",
                "client_secret": f"pi_dyn_test_secret_{kwargs['metadata']['attempt_id']}",
                "amount": kwargs["amount"],
                "currency": kwargs["currency"],
                "metadata": kwargs["metadata"],
                "status": "requires_payment_method",
            }
        mock_pi_create.side_effect = fake_create_intent

        with agent.app.app_context():
            lead = Lead(
                client_nom="Client Moyen",
                client_telephone="0611223355",
                client_ville="Paris",
                description="Rénovation partielle salle de bain",
                type_travaux="plomberie",
                project_category="projet_moyen",
                price_cents=3000,
                statut="disponible",
                latitude=48.8566,
                longitude=2.3522,
            )
            db.session.add(lead)
            db.session.commit()
            lead_id = lead.id

        req_key = str(uuid.uuid4())
        with patch.object(agent.stripe, "api_key", "sk_test_mock"):
            resp = self.client.post(
                "/api/create-payment-intent",
                headers=self.headers,
                json={"lead_id": lead_id, "request_key": req_key},
            )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        data = resp.get_json()
        self.assertTrue(data["client_secret"].startswith("pi_dyn_test_secret_"))

        # Vérifier que stripe.PaymentIntent.create a bien été appelé avec 3000 cents (30 €)
        mock_pi_create.assert_called_once()
        call_kwargs = mock_pi_create.call_args[1]
        self.assertEqual(call_kwargs["amount"], 3000)
        self.assertEqual(call_kwargs["currency"], "eur")

        # Vérifier l'enregistrement de la tentative avec le montant dynamique de 30 €
        with agent.app.app_context():
            attempt = LeadPaymentAttempt.query.filter_by(request_key=req_key).first()
            self.assertIsNotNone(attempt)
            self.assertEqual(attempt.amount_cents, 3000)


if __name__ == "__main__":
    unittest.main()
