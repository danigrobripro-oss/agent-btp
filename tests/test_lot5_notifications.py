"""
BâtiSwift LOT 5 — Tests des notifications, historique, suivi et relances.

Ces tests vérifient :
1. Notification d'une nouvelle demande classique
2. Notification d'une demande directe au seul artisan ciblé
3. Absence de notification aux artisans non concernés
4. Notification après achat confirmé
5. Absence de notification avant confirmation effective du paiement
6. Absence de doublons en cas d'événement répété
7. Gestion d'un échec d'envoi
8. Nouvelle tentative après échec
9. Respect des préférences de notification
10. Protection des coordonnées personnelles
11. Historique cohérent après achat
12. Historique cohérent après demande directe
13. Relances sans doublons
14. Régression des fonctionnalités des LOTS 1 à 4
"""
import json
import os
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_lot5_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["DIRECT_REQUESTS_ENABLED"] = "true"
os.environ["STRIPE_SECRET_KEY"] = ""
os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_lot5"

import agent
from database import (
    Artisan,
    Lead,
    LeadPaymentAttempt,
    Notification,
    db,
    migrate_notification_idempotency_column,
)
from entitlements import Entitlement, SubscriptionEvent


class Lot5NotificationTests(unittest.TestCase):
    """Tests pour les notifications du LOT 5."""

    webhook_secret = "whsec_test_lot5"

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
            DIRECT_REQUESTS_ENABLED=True,
        )

    def setUp(self):
        self.client = agent.app.test_client()
        with agent.app.app_context():
            # Nettoyer toutes les tables
            db.session.execute(text("DELETE FROM notifications"))
            LeadPaymentAttempt.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.artisan1 = self.create_artisan("artisan1@test.com", "0600000001")
        self.artisan2 = self.create_artisan("artisan2@test.com", "0600000002")
        self.artisan3 = self.create_artisan("artisan3@test.com", "0600000003")

    def tearDown(self):
        with agent.app.app_context():
            db.session.execute(text("DELETE FROM notifications"))
            LeadPaymentAttempt.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()

    def create_artisan(self, email, telephone, ville="Paris", latitude=48.8566, longitude=2.3522, 
                       notif_whatsapp=True, notif_email=False, notif_sms=True):
        with agent.app.app_context():
            artisan = Artisan(
                nom=f"Artisan {email}",
                email=email,
                password_hash="test-hash",
                telephone=telephone,
                ville=ville,
                latitude=latitude,
                longitude=longitude,
                rayon=100,
                role="artisan",
                confirmed=True,
                nom_entreprise="Entreprise Test",
                notif_whatsapp=notif_whatsapp,
                notif_email=notif_email,
                notif_sms=notif_sms,
            )
            db.session.add(artisan)
            db.session.commit()
            db.session.refresh(artisan)
            return artisan

    def create_lead(self, demande_type="generale", direct_artisan_id=None, client_ville="Paris",
                    latitude=48.8566, longitude=2.3522):
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client Test",
                client_telephone="0611111111",
                client_ville=client_ville,
                latitude=latitude,
                longitude=longitude,
                description="Test description",
                type_travaux="plomberie",
                urgence="normale",
                statut="disponible",
                demande_type=demande_type,
                direct_artisan_id=direct_artisan_id,
                consentement_coordonnees=bool(direct_artisan_id),
            )
            db.session.add(lead)
            db.session.commit()
            db.session.refresh(lead)
            return lead

    def headers(self, artisan_id):
        return {
            "Authorization": "Bearer " + agent.create_token(artisan_id),
        }

    # ========================================================================
    # TEST 1: Notification d'une nouvelle demande classique
    # ========================================================================
    def test_new_lead_notification_to_eligible_artisans(self):
        """Test 1: Les artisans éligibles (zone géographique) reçoivent la notification pour une demande générale."""
        # Créer un lead général
        lead = self.create_lead(demande_type="generale", client_ville="Paris")
        lead_id = lead.id
        
        # Appeler notify_artisans dans un contexte de session
        with agent.app.app_context():
            # Recharger le lead pour s'assurer qu'il est attaché à la session
            lead = db.session.get(Lead, lead_id)
            agent.notify_artisans(lead)
        
        # Vérifier que tous les artisans de Paris ont reçu une notification
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='new_lead',
                lead_id=lead_id
            ).all()
            
            # Tous les 3 artisans sont à Paris, donc doivent recevoir la notification
            self.assertEqual(len(notifications), 6)
            
            # Vérifier qu'ils ont tous reçu la notification
            artisan_ids = {n.destinataire_id for n in notifications}
            self.assertIn(self.artisan1.id, artisan_ids)
            self.assertIn(self.artisan2.id, artisan_ids)
            self.assertIn(self.artisan3.id, artisan_ids)

    # ========================================================================
    # TEST 2: Notification d'une demande directe au seul artisan ciblé
    # ========================================================================
    def test_direct_request_notification_only_to_target_artisan(self):
        """Test 2: Pour une demande directe, seul l'artisan ciblé reçoit la notification."""
        # Créer une demande directe pour artisan2
        lead = self.create_lead(
            demande_type="directe",
            direct_artisan_id=self.artisan2.id
        )
        
        # Appeler notify_artisans
        with agent.app.app_context():
            agent.notify_artisans(lead)
        
        # Vérifier que SEUL artisan2 a reçu la notification
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='direct_request',
                lead_id=lead.id
            ).all()
            
            self.assertEqual(len(notifications), 2)
            self.assertEqual(
                {item.destinataire_id for item in notifications},
                {self.artisan2.id},
            )

    def test_direct_notification_helper_rejects_non_target_artisan(self):
        lead = self.create_lead(
            demande_type="directe",
            direct_artisan_id=self.artisan2.id,
        )
        with patch.object(agent, "send_whatsapp") as whatsapp, patch.object(
            agent, "send_sms"
        ) as sms, agent.app.app_context():
            sent = agent.send_notification_to_artisan(
                self.artisan1,
                "direct_request",
                lead,
                event_id=f"direct-request:{lead.id}",
            )
            whatsapp.assert_not_called()
            sms.assert_not_called()
        self.assertFalse(sent)
        with agent.app.app_context():
            self.assertEqual(Notification.query.filter_by(lead_id=lead.id).count(), 0)

    # ========================================================================
    # TEST 3: Absence de notification aux artisans non concernés
    # ========================================================================
    def test_no_notification_to_unrelated_artisans(self):
        """Test 3: Les artisans non concernés (hors zone ou non ciblés) ne reçoivent pas de notification."""
        # Créer un artisan à Lyon (hors de la zone de Paris)
        artisan_lyon = self.create_artisan("lyon@test.com", "0600000004", 
                                          ville="Lyon", latitude=45.7640, longitude=4.8357)
        
        # Créer un lead à Paris (demande générale)
        lead = self.create_lead(demande_type="generale", client_ville="Paris")
        
        # Appeler notify_artisans
        with patch.object(agent, "send_whatsapp", return_value=True), patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            agent.notify_artisans(lead)
        
        # Vérifier que l'artisan de Lyon n'a PAS reçu de notification
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='new_lead',
                lead_id=lead.id,
                destinataire_id=artisan_lyon.id
            ).all()
            
            self.assertEqual(len(notifications), 0)

    def test_direct_request_route_notifies_only_its_target(self):
        target = self.create_artisan(
            "direct-target@test.com",
            "0600000004",
            notif_email=False,
        )
        other = self.create_artisan(
            "direct-other@test.com",
            "0600000005",
            notif_email=False,
        )
        with agent.app.app_context():
            db.session.get(Artisan, target.id).profil_public = True
            db.session.get(Artisan, other.id).profil_public = True
            db.session.commit()

        payload = {
            "client_nom": "Client Test",
            "client_telephone": "0612345678",
            "client_ville": "Paris",
            "description": "Une réparation de plomberie est nécessaire.",
            "type_travaux": "plomberie",
            "urgence": "normale",
            "consentement_coordonnees": True,
            "submission_key": str(uuid.uuid4()),
        }
        with patch.object(agent, "geocode_ville", return_value=(48.8566, 2.3522)), patch.object(
            agent, "send_whatsapp", return_value=True
        ), patch.object(agent, "send_sms", return_value=True):
            response = self.client.post(
                f"/api/artisans/public/{target.id}/requests",
                json=payload,
            )

        self.assertEqual(response.status_code, 201)
        lead_id = response.get_json()["lead_id"]
        with agent.app.app_context():
            notifications = Notification.query.filter_by(lead_id=lead_id).all()
            self.assertEqual(len(notifications), 2)
            self.assertEqual(
                {item.destinataire_id for item in notifications},
                {target.id},
            )
            self.assertEqual(
                {item.event_id for item in notifications},
                {f"direct-request:{lead_id}"},
            )

    # ========================================================================
    # TEST 4: Notification après achat confirmé
    # ========================================================================
    def test_lead_purchased_notification(self):
        """Test 4: Notification envoyée après achat confirmé d'un lead."""
        # Créer un lead et l'attribuer à artisan1
        lead = self.create_lead(demande_type="generale")
        lead_id = lead.id
        
        with patch.object(agent, "send_whatsapp", return_value=True), patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            # Simuler un achat (modification directe pour le test)
            current = db.session.get(Lead, lead_id)
            current.statut = "acheté"
            current.artisan_id = self.artisan1.id
            current.stripe_payment_id = "pi_test_" + str(uuid.uuid4())
            db.session.commit()
            
            # Envoyer la notification manuellement (comme le fait le webhook Stripe)
            agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                current,
                event_id=current.stripe_payment_id
            )
        
        # Vérifier que la notification a été enregistrée
        with agent.app.app_context():
            notification = Notification.query.filter_by(
                type='lead_purchased',
                lead_id=lead_id,
                destinataire_id=self.artisan1.id
            ).first()
            
            self.assertIsNotNone(notification)
            self.assertEqual(notification.statut, 'sent')
            self.assertEqual(notification.type, 'lead_purchased')

    # ========================================================================
    # TEST 5: Absence de notification avant confirmation effective du paiement
    # ========================================================================
    def test_no_notification_before_payment_confirmation(self):
        """Test 5: Aucune notification n'est envoyée avant la confirmation du paiement."""
        # Créer un lead disponible
        lead = self.create_lead(demande_type="generale")
        
        # Créer une tentative de paiement mais pas encore confirmée
        with agent.app.app_context():
            attempt = LeadPaymentAttempt(
                lead_id=lead.id,
                artisan_id=self.artisan1.id,
                request_key=str(uuid.uuid4()),
                stripe_idempotency_key="test-key",
                amount_cents=1000,
                currency="eur",
                status="creating"
            )
            db.session.add(attempt)
            db.session.commit()
        
        # Vérifier qu'aucune notification lead_purchased n'existe
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='lead_purchased',
                lead_id=lead.id
            ).all()
            
            self.assertEqual(len(notifications), 0)

    # ========================================================================
    # TEST 6: Absence de doublons en cas d'événement répété
    # ========================================================================
    def test_no_duplicate_notifications(self):
        """Test 6: Pas de doublons même si l'événement est répété."""
        lead = self.create_lead(demande_type="generale")
        
        with patch.object(agent, "send_whatsapp", return_value=True), patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            # Envoyer la notification une première fois
            agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                lead,
                event_id="pi_test_123"
            )
            
            # Essayer d'envoyer la même notification une deuxième fois
            agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                lead,
                event_id="pi_test_123"
            )
        
        # Vérifier qu'une seule notification existe
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='lead_purchased',
                lead_id=lead.id,
                destinataire_id=self.artisan1.id,
                event_id="pi_test_123"
            ).all()
            
            self.assertEqual(len(notifications), 2)
            self.assertEqual(
                {item.canal for item in notifications},
                {"whatsapp", "sms"},
            )
            self.assertTrue(all(item.idempotency_key for item in notifications))
            self.assertTrue(all(item.statut == "sent" for item in notifications))
            self.assertTrue(all(item.sent_at and item.created_at and item.updated_at for item in notifications))
            self.assertEqual(
                {item.destinataire_id for item in notifications},
                {self.artisan1.id},
            )

    def test_concurrent_duplicate_events_are_claimed_once(self):
        lead = self.create_lead()
        artisan_id = self.artisan1.id

        def send_once():
            with agent.app.app_context():
                artisan = db.session.get(Artisan, artisan_id)
                current_lead = db.session.get(Lead, lead.id)
                return agent.send_notification_to_artisan(
                    artisan,
                    "lead_purchased",
                    current_lead,
                    event_id="pi_concurrent_event",
                )

        with patch.object(agent, "send_whatsapp", return_value=True) as whatsapp, patch.object(
            agent, "send_sms", return_value=True
        ) as sms, ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: send_once(), range(2)))

        self.assertTrue(any(results))
        self.assertEqual(whatsapp.call_count, 1)
        self.assertEqual(sms.call_count, 1)
        with agent.app.app_context():
            rows = Notification.query.filter_by(
                lead_id=lead.id,
                event_id="pi_concurrent_event",
            ).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(len({row.idempotency_key for row in rows}), 2)
            self.assertTrue(all(row.statut == "sent" for row in rows))
            self.assertTrue(all(row.sent_at is not None for row in rows))

    def test_read_notification_remains_deduplicated_for_replayed_event(self):
        lead = self.create_lead()
        with patch.object(agent, "send_whatsapp", return_value=True) as whatsapp, patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            agent.send_notification_to_artisan(
                self.artisan1,
                "lead_purchased",
                lead,
                event_id="pi_read_replay",
            )

        with agent.app.app_context():
            row = Notification.query.filter_by(
                lead_id=lead.id,
                destinataire_id=self.artisan1.id,
                event_id="pi_read_replay",
                canal="whatsapp",
            ).one()
            row.statut = "read"
            db.session.commit()

        with patch.object(agent, "send_whatsapp", return_value=True) as replay, patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            agent.send_notification_to_artisan(
                self.artisan1,
                "lead_purchased",
                lead,
                event_id="pi_read_replay",
            )
        self.assertEqual(whatsapp.call_count, 1)
        replay.assert_not_called()

    # ========================================================================
    # TEST 7: Gestion d'un échec d'envoi
    # ========================================================================
    def test_notification_send_failure(self):
        """Test 7: Gestion correcte d'un échec d'envoi de notification."""
        lead = self.create_lead(demande_type="generale")
        
        with patch.object(agent, "send_whatsapp", return_value=False), patch.object(
            agent, "send_sms", return_value=False
        ), agent.app.app_context():
            result = agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                lead,
                event_id="pi_test_fail"
            )
        
        # Vérifier que l'envoi a échoué
        self.assertFalse(result)
        
        # Chaque canal activé conserve son propre résultat.
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='lead_purchased',
                lead_id=lead.id,
                destinataire_id=self.artisan1.id,
                event_id="pi_test_fail"
            ).all()
            self.assertEqual(len(notifications), 2)
            self.assertEqual({item.statut for item in notifications}, {"failed"})

    # ========================================================================
    # TEST 8: Nouvelle tentative après échec
    # ========================================================================
    def test_notification_retry_after_failure(self):
        """Test 8: Nouvelle tentative possible après un échec."""
        lead = self.create_lead(demande_type="generale")
        
        with patch.object(agent, "send_whatsapp", return_value=False), patch.object(
            agent, "send_sms", return_value=False
        ), agent.app.app_context():
            agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                lead,
                event_id="pi_test_retry"
            )
        
        with patch.object(agent, "send_whatsapp", return_value=True), patch.object(
            agent, "send_sms", return_value=False
        ), agent.app.app_context():
            result = agent.send_notification_to_artisan(
                self.artisan1,
                "lead_purchased",
                lead,
                event_id="pi_test_retry",
            )
        
        # Vérifier que la nouvelle tentative a réussi
        self.assertTrue(result)
        
        # Vérifier que la notification a été mise à jour
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='lead_purchased',
                lead_id=lead.id,
                destinataire_id=self.artisan1.id,
                event_id="pi_test_retry",
            ).all()
            
            self.assertEqual(len(notifications), 2)
            whatsapp = next(item for item in notifications if item.canal == "whatsapp")
            self.assertEqual(whatsapp.statut, "sent")
            self.assertEqual(whatsapp.attempt_count, 2)

    # ========================================================================
    # TEST 9: Respect des préférences de notification
    # ========================================================================
    def test_respect_notification_preferences(self):
        """Test 9: Les préférences de notification de l'artisan sont respectées."""
        lead = self.create_lead(demande_type="generale")
        
        # Créer un artisan avec seulement l'email activé
        artisan_email_only = self.create_artisan(
            "emailonly@test.com", "0600000005",
            notif_whatsapp=False, notif_email=True, notif_sms=False
        )
        
        # Mock de send_brevo_email pour vérifier qu'il est appelé
        with patch.object(agent, 'send_brevo_email', return_value=True) as mock_email:
            with patch.object(agent, 'send_whatsapp', return_value=False):
                with patch.object(agent, 'send_sms', return_value=False):
                    with agent.app.app_context():
                        agent.send_notification_to_artisan(
                            artisan_email_only,
                            'new_lead',
                            lead
                        )
        
        # Vérifier que seul l'email a été appelé
        self.assertTrue(mock_email.called)
        
        # Vérifier que la notification a été enregistrée
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='new_lead',
                lead_id=lead.id,
                destinataire_id=artisan_email_only.id
            ).all()
            self.assertEqual(len(notifications), 1)
            self.assertEqual(notifications[0].canal, "email")

    # ========================================================================
    # TEST 10: Protection des coordonnées personnelles
    # ========================================================================
    def test_coordinates_protection_before_purchase(self):
        """Test 10: Les coordonnées personnelles ne sont pas exposées avant l'achat."""
        lead = self.create_lead(
            demande_type="directe",
            direct_artisan_id=self.artisan1.id
        )
        
        # Vérifier que l'artisan ne peut pas accéder aux coordonnées
        with agent.app.app_context():
            can_access = agent.artisan_can_access_lead_contact(self.artisan1, lead)
            self.assertFalse(can_access)

    # ========================================================================
    # TEST 11: Historique cohérent après achat
    # ========================================================================
    def test_coherent_history_after_purchase(self):
        """Test 11: L'historique des notifications est cohérent après un achat."""
        lead = self.create_lead(demande_type="generale")
        lead_id = lead.id
        
        with agent.app.app_context():
            # Simuler un achat
            lead = db.session.get(Lead, lead_id)
            lead.statut = "acheté"
            lead.artisan_id = self.artisan1.id
            lead.stripe_payment_id = "pi_test_" + str(uuid.uuid4())
            db.session.commit()
            
            # Envoyer les notifications
            agent.notify_artisans(lead)  # Notification de nouveau lead
            agent.send_notification_to_artisan(
                self.artisan1,
                'lead_purchased',
                lead,
                event_id=lead.stripe_payment_id
            )
        
        # Vérifier l'historique
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                destinataire_id=self.artisan1.id,
                lead_id=lead_id
            ).order_by(Notification.created_at.asc()).all()
            
            # Doit avoir au moins 2 notifications : new_lead et lead_purchased
            self.assertGreaterEqual(len(notifications), 2)
            
            # Vérifier les types
            types = [n.type for n in notifications]
            self.assertIn('new_lead', types)
            self.assertIn('lead_purchased', types)

    # ========================================================================
    # TEST 12: Historique cohérent après demande directe
    # ========================================================================
    def test_coherent_history_after_direct_request(self):
        """Test 12: L'historique est cohérent pour une demande directe."""
        lead = self.create_lead(
            demande_type="directe",
            direct_artisan_id=self.artisan2.id
        )
        
        with agent.app.app_context():
            agent.notify_artisans(lead)
        
        # Vérifier l'historique pour artisan2
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                destinataire_id=self.artisan2.id,
                lead_id=lead.id
            ).all()
            
            self.assertEqual(len(notifications), 2)
            self.assertEqual(notifications[0].type, 'direct_request')
        
        # Vérifier qu'artisan1 n'a rien reçu
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                destinataire_id=self.artisan1.id,
                lead_id=lead.id
            ).all()
            
            self.assertEqual(len(notifications), 0)

    # ========================================================================
    # TEST 13: Relances sans doublons
    # ========================================================================
    def test_relance_without_duplicates(self):
        """Test 13: Les relances ne créent pas de doublons."""
        # Créer un lead acheté par artisan1
        lead = self.create_lead(demande_type="generale")
        lead_id = lead.id
        
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            lead.statut = "acheté"
            lead.artisan_id = self.artisan1.id
            lead.date_creation = datetime.now(timezone.utc) - timedelta(days=4)
            lead.purchased_at = datetime.now(timezone.utc) - timedelta(days=4)
            lead.statut_lead = "devis envoyé"
            db.session.commit()
        
        # Appeler check_relances
        with patch.object(agent, "send_whatsapp", return_value=True), patch.object(
            agent, "send_sms", return_value=True
        ), agent.app.app_context():
            agent.check_relances()
        
        # Vérifier qu'une relance a été envoyée
        with agent.app.app_context():
            notifications = Notification.query.filter_by(
                type='relance_artisan',
                lead_id=lead_id,
                destinataire_id=self.artisan1.id
            ).all()
            
            # Une ligne est conservée pour chaque canal activé.
            self.assertEqual(len(notifications), 2)
            self.assertIn(
                'relance_4j',
                db.session.get(Lead, lead_id).get_tags(),
            )

    def test_failed_or_early_reminders_do_not_advance_the_schedule(self):
        lead = self.create_lead()
        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            current.statut = "acheté"
            current.artisan_id = self.artisan1.id
            current.date_creation = datetime.now(timezone.utc) - timedelta(days=20)
            current.purchased_at = datetime.now(timezone.utc) - timedelta(days=3)
            current.statut_lead = "devis envoyé"
            db.session.commit()

        with patch.object(
            agent, "send_notification_to_artisan", return_value=False
        ), agent.app.app_context():
            agent.check_relances()
        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            self.assertNotIn("relance_4j", current.get_tags())

        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            current.purchased_at = datetime.now(timezone.utc) - timedelta(days=5)
            db.session.commit()
        with patch.object(
            agent, "send_notification_to_artisan", return_value=False
        ), agent.app.app_context():
            agent.check_relances()
        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            self.assertNotIn("relance_4j", current.get_tags())

        with patch.object(
            agent, "send_notification_to_artisan", return_value=True
        ), agent.app.app_context():
            agent.check_relances()
        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            self.assertIn("relance_4j", current.get_tags())

    def test_client_reminder_uses_enabled_preference_and_success(self):
        lead = self.create_lead()
        with agent.app.app_context():
            artisan = db.session.get(Artisan, self.artisan1.id)
            # Droit Pro actif dans le registre central (source de verite).
            db.session.add(Entitlement(
                artisan_id=artisan.id,
                right="pro",
                status="active",
                plan_source="pro_independant",
            ))
            artisan.notif_whatsapp = False
            artisan.notif_sms = False
            current = db.session.get(Lead, lead.id)
            current.statut = "acheté"
            current.artisan_id = artisan.id
            current.statut_lead = "devis envoyé"
            current.devis_envoye_at = datetime.now(timezone.utc) - timedelta(hours=50)
            current.relance_client_envoyee = False
            db.session.commit()

        with patch.object(agent, "send_whatsapp") as whatsapp, patch.object(
            agent, "send_sms"
        ) as sms, agent.app.app_context():
            agent.check_relances()
            whatsapp.assert_not_called()
            sms.assert_not_called()
        with agent.app.app_context():
            self.assertFalse(db.session.get(Lead, lead.id).relance_client_envoyee)

        with agent.app.app_context():
            db.session.get(Artisan, self.artisan1.id).notif_whatsapp = True
            db.session.commit()
        with patch.object(agent, "send_whatsapp", return_value=True) as whatsapp, patch.object(
            agent, "send_sms"
        ) as sms, agent.app.app_context():
            agent.check_relances()
            whatsapp.assert_called_once()
            sms.assert_not_called()
        with agent.app.app_context():
            current = db.session.get(Lead, lead.id)
            self.assertTrue(current.relance_client_envoyee)
            row = Notification.query.filter_by(
                destinataire_type="client",
                lead_id=lead.id,
                type="relance_client",
                canal="whatsapp",
            ).one()
            self.assertEqual(row.statut, "sent")

    def test_notification_idempotency_migration_preserves_rows_and_is_repeatable(self):
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                connection.execute(text(
                    "CREATE TABLE notifications "
                    "(id INTEGER PRIMARY KEY, message TEXT)"
                ))
                connection.execute(text(
                    "INSERT INTO notifications (id, message) "
                    "VALUES (9, 'existing')"
                ))

            migrate_notification_idempotency_column(engine)
            migrate_notification_idempotency_column(engine)
            columns = {
                column["name"]
                for column in inspect(engine).get_columns("notifications")
            }
            self.assertIn("idempotency_key", columns)
            self.assertIn(
                "uq_notification_idempotency_key",
                {index["name"] for index in inspect(engine).get_indexes("notifications")},
            )
            with engine.begin() as connection:
                connection.execute(text(
                    "UPDATE notifications SET idempotency_key='same-key' WHERE id=9"
                ))
                existing = connection.execute(text(
                    "SELECT message FROM notifications WHERE id=9"
                )).scalar_one()
            self.assertEqual(existing, "existing")
            with self.assertRaises(IntegrityError):
                with engine.begin() as connection:
                    connection.execute(text(
                        "INSERT INTO notifications (id, idempotency_key) "
                        "VALUES (10, 'same-key')"
                    ))
        finally:
            engine.dispose()

    # ========================================================================
    # TEST 14: Régression — Vérifier que les fonctionnalités LOT 4 marchent toujours
    # ========================================================================
    def test_lot4_regression_direct_request_protection(self):
        """Test 14a: Régression — Protection des demandes directes (seul l'artisan ciblé peut acheter)."""
        # Créer une demande directe pour artisan2
        lead = self.create_lead(
            demande_type="directe",
            direct_artisan_id=self.artisan2.id
        )
        
        # artisan1 essaie d'acheter ce lead (devrait échouer)
        with patch.object(agent.stripe, "api_key", "sk_test_local"), \
             patch.object(agent.stripe.PaymentIntent, "create", return_value=SimpleNamespace(
                 id="pi_test_123",
                 client_secret="pi_test_secret",
                 amount=1000,
                 currency="eur",
                 metadata={},
                 status="requires_payment_method",
             )):
            response = self.client.post(
                "/api/create-payment-intent",
                json={"lead_id": lead.id, "request_key": str(uuid.uuid4())},
                headers=self.headers(self.artisan1.id),
            )
        
        # Doit retourner une erreur 403
        self.assertEqual(response.status_code, 403)
        data = response.get_json()
        self.assertIn("réservée", data.get("error", "").lower())

    def test_lot4_regression_payment_protection(self):
        """Test 14b: Régression — Un lead déjà acheté ne peut pas être acheté une deuxième fois."""
        # Créer un lead
        lead = self.create_lead(demande_type="generale")
        lead_id = lead.id
        
        # artisan1 achète le lead
        with agent.app.app_context():
            current = db.session.get(Lead, lead_id)
            current.statut = "acheté"
            current.artisan_id = self.artisan1.id
            current.stripe_payment_id = "pi_test_" + str(uuid.uuid4())
            db.session.commit()
        
        # artisan2 essaie d'acheter le même lead
        with patch.object(agent.stripe, "api_key", "sk_test_local"), \
             patch.object(agent.stripe.PaymentIntent, "create", return_value=SimpleNamespace(
                 id="pi_test_456",
                 client_secret="pi_test_secret",
                 amount=1000,
                 currency="eur",
                 metadata={},
                 status="requires_payment_method",
             )) as create_intent:
            response = self.client.post(
                "/api/create-payment-intent",
                json={"lead_id": lead_id, "request_key": str(uuid.uuid4())},
                headers=self.headers(self.artisan2.id),
            )
        
        # Doit retourner une erreur 409
        self.assertEqual(response.status_code, 409)
        create_intent.assert_not_called()


class Lot5NotificationAPITests(unittest.TestCase):
    """Tests pour les endpoints API des notifications du LOT 5."""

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
        )

    def setUp(self):
        self.client = agent.app.test_client()
        with agent.app.app_context():
            db.session.execute(text("DELETE FROM notifications"))
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.artisan = self.create_artisan()

    def tearDown(self):
        with agent.app.app_context():
            db.session.execute(text("DELETE FROM notifications"))
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()

    def create_artisan(self):
        with agent.app.app_context():
            artisan = Artisan(
                nom="Test Artisan",
                email="test@test.com",
                password_hash="test-hash",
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
            db.session.refresh(artisan)
            return artisan

    def create_lead(self, artisan_id):
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client Test",
                client_telephone="0611111111",
                client_ville="Paris",
                latitude=48.8566,
                longitude=2.3522,
                description="Test",
                type_travaux="plomberie",
                statut="acheté",
                artisan_id=artisan_id,
            )
            db.session.add(lead)
            db.session.commit()
            db.session.refresh(lead)
            return lead

    def headers(self):
        return {
            "Authorization": "Bearer " + agent.create_token(self.artisan.id),
        }

    def test_get_notifications(self):
        """Test: Récupérer les notifications d'un artisan."""
        # Créer des notifications
        lead = self.create_lead(self.artisan.id)
        
        with agent.app.app_context():
            notification1 = Notification(
                destinataire_type='artisan',
                destinataire_id=self.artisan.id,
                type='new_lead',
                lead_id=lead.id,
                statut='sent',
            )
            notification2 = Notification(
                destinataire_type='artisan',
                destinataire_id=self.artisan.id,
                type='lead_purchased',
                lead_id=lead.id,
                statut='sent',
            )
            db.session.add_all([notification1, notification2])
            db.session.commit()
        
        # Récupérer les notifications
        response = self.client.get("/api/artisan/notifications", headers=self.headers())
        
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["notifications"]), 2)

    def test_get_notification_count(self):
        """Test: Récupérer le nombre de notifications non lues."""
        lead = self.create_lead(self.artisan.id)
        
        with agent.app.app_context():
            # Créer une notification 'sent' (non lue)
            notification = Notification(
                destinataire_type='artisan',
                destinataire_id=self.artisan.id,
                type='new_lead',
                lead_id=lead.id,
                statut='sent',
            )
            db.session.add(notification)
            db.session.commit()
        
        response = self.client.get("/api/artisan/notification-count", headers=self.headers())
        
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["unread_count"], 1)

    def test_mark_read_updates_unread_count_and_is_idempotent(self):
        lead = self.create_lead(self.artisan.id)
        with agent.app.app_context():
            notification = Notification(
                destinataire_type="artisan",
                destinataire_id=self.artisan.id,
                type="new_lead",
                lead_id=lead.id,
                statut="sent",
            )
            db.session.add(notification)
            db.session.commit()
            notification_id = notification.id

        marked = self.client.post(
            f"/api/artisan/notifications/mark-read/{notification_id}",
            headers=self.headers(),
        )
        self.assertEqual(marked.status_code, 200)
        repeated = self.client.post(
            f"/api/artisan/notifications/mark-read/{notification_id}",
            headers=self.headers(),
        )
        self.assertEqual(repeated.status_code, 200)
        count = self.client.get(
            "/api/artisan/notification-count",
            headers=self.headers(),
        )
        self.assertEqual(count.get_json()["unread_count"], 0)
        with agent.app.app_context():
            self.assertEqual(
                db.session.get(Notification, notification_id).statut,
                "read",
            )

    def test_failed_notification_cannot_be_marked_read_or_counted_unread(self):
        lead = self.create_lead(self.artisan.id)
        with agent.app.app_context():
            notification = Notification(
                destinataire_type="artisan",
                destinataire_id=self.artisan.id,
                type="new_lead",
                lead_id=lead.id,
                statut="failed",
            )
            db.session.add(notification)
            db.session.commit()
            notification_id = notification.id

        response = self.client.post(
            f"/api/artisan/notifications/mark-read/{notification_id}",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 409)
        count = self.client.get(
            "/api/artisan/notification-count",
            headers=self.headers(),
        )
        self.assertEqual(count.get_json()["unread_count"], 0)
        with agent.app.app_context():
            self.assertEqual(
                db.session.get(Notification, notification_id).statut,
                "failed",
            )

    def test_preferences_reject_non_boolean_values(self):
        response = self.client.put(
            "/api/artisan/notifications",
            json={"notif_sms": "false"},
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 400)
        with agent.app.app_context():
            self.assertTrue(db.session.get(Artisan, self.artisan.id).notif_sms)

        response = self.client.put(
            "/api/artisan/notifications",
            json={"notif_sms": False, "notif_email": True},
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, self.artisan.id)
            self.assertFalse(artisan.notif_sms)
            self.assertTrue(artisan.notif_email)

    def test_lead_notification_history_is_scoped_to_authorized_recipient(self):
        with agent.app.app_context():
            purchaser = Artisan(
                nom="Purchaser",
                email="purchaser@test.com",
                password_hash="test-hash",
                telephone="0600000009",
                ville="Paris",
                role="artisan",
                confirmed=True,
            )
            db.session.add(purchaser)
            db.session.commit()
            lead = Lead(
                client_nom="Client",
                client_telephone="0611111111",
                client_ville="Paris",
                description="Travaux de test",
                type_travaux="plomberie",
                statut="acheté",
                demande_type="directe",
                direct_artisan_id=self.artisan.id,
                artisan_id=purchaser.id,
            )
            db.session.add(lead)
            db.session.flush()
            db.session.add_all([
                Notification(
                    destinataire_type="artisan",
                    destinataire_id=self.artisan.id,
                    type="direct_request",
                    lead_id=lead.id,
                    statut="sent",
                ),
                Notification(
                    destinataire_type="artisan",
                    destinataire_id=purchaser.id,
                    type="lead_purchased",
                    lead_id=lead.id,
                    statut="sent",
                ),
            ])
            db.session.commit()
            lead_id = lead.id

        response = self.client.get(
            f"/api/leads/{lead_id}/notifications",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 200)
        notifications = response.get_json()["notifications"]
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["destinataire_id"], self.artisan.id)


if __name__ == '__main__':
    unittest.main()
