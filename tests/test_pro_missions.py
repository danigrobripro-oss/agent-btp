"""Tests automatisés des missions Pro multi-étapes.

Réutilise le faux serveur Laz HTTP de tests/test_pro_laz_flow.py (fixture
existante) et de VRAIES routes Pro : require_pro_agent n'est JAMAIS mocké.
Seuls les appels IA (run_json / run_text) sont stubbés pour un plan
déterministe, comme dans le flux Pro ↔ Laz existant.

Couvre :
- la persistance d'une mission ordonnée avec dépendances et statut par étape ;
- les confirmations obligatoires pour les écritures/finances Laz
  (ProPendingAction + route confirm existante) ;
- les erreurs partielles et la reprise après interruption (reconnexion Laz) ;
- la prévention des doubles exécutions (étape terminée, action en attente
  unique, idempotence de création, Idempotency-Key Laz) ;
- l'intégration du plan du chatbot Pro comme mission.
"""

import json
import os
import time
import unittest
import uuid
from unittest.mock import patch

import requests

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_mission_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_mission_mock"
os.environ["AI_PROVIDER"] = "gemini"

import agent
import laz_connector
from database import Artisan, ArtisanAISubscription, Lead, db
from entitlements import Entitlement, SubscriptionEvent
from pro_models import (
    LazConnection,
    MarketplaceSearchPreference,
    ProAgentSettings,
    ProAgentTask,
    ProConversation,
    ProDocument,
    ProMission,
    ProPendingAction,
    ProSubscription,
)
import pro_routes
from test_pro_laz_flow import CHAT_READ_SCOPES, FakeLazServer


class ProMissionTests(unittest.TestCase):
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
            ProMission.query.delete()
            ProPendingAction.query.delete()
            LazConnection.query.delete()
            from ai_models import AIQuotaUsage
            AIQuotaUsage.query.delete()
            ProSubscription.query.delete()
            ProAgentSettings.query.delete()
            ProAgentTask.query.delete()
            ProConversation.query.delete()
            ProDocument.query.delete()
            MarketplaceSearchPreference.query.delete()
            ArtisanAISubscription.query.delete()
            Lead.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            Artisan.query.delete()
            db.session.commit()
        self.artisan_id = self.create_artisan(is_pro=True)
        self.other_artisan_id = self.create_artisan(is_pro=True)
        # Faux serveur Laz + patch de l'URL et du secret du connecteur.
        self.laz = FakeLazServer()
        self.addCleanup(self.laz.stop)
        for patcher in (
            patch.object(laz_connector, "LAZ_API_URL", self.laz.url),
            patch.object(laz_connector, "LAZ_CLIENT_SECRET", "test-secret"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- helpers -------------------------------------------------------------

    def create_artisan(self, is_pro=False):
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
                plan="pro" if is_pro else "standard",
                subscription_active=is_pro,
            )
            db.session.add(artisan)
            db.session.commit()
            artisan_id = artisan.id
            if is_pro:
                db.session.add(ProSubscription(
                    artisan_id=artisan_id,
                    stripe_checkout_session_id=f"cs_active_{artisan_id}",
                    stripe_subscription_id=f"sub_active_{artisan_id}",
                    status="active",
                ))
                db.session.commit()
            return artisan_id

    def headers(self, artisan_id=None):
        return {
            "Authorization": "Bearer "
            + agent.create_token(artisan_id or self.artisan_id)
        }

    def create_laz_connection(self, scopes, artisan_id=None, company="cmp_test"):
        """Connecte un compte Laz via la route lot E existante."""
        code = self.laz.state.make_code(scopes, company_id=company)
        response = self.client.post(
            "/api/artisan/laz-sync/connection",
            json={"laz_auth_code": code, "laz_company_id": company},
            headers=self.headers(artisan_id),
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def create_mission(self, steps, artisan_id=None, headers=None, **kwargs):
        body = {"title": "Mission test", "input_text": "Scénario de test", "steps": steps}
        body.update(kwargs)
        return self.client.post(
            "/api/pro/v1/missions",
            json=body,
            headers=headers or self.headers(artisan_id),
        )

    def get_mission(self, mission_id, artisan_id=None):
        return self.client.get(
            f"/api/pro/v1/missions/{mission_id}",
            headers=self.headers(artisan_id),
        )

    def execute_step(self, mission_id, position, body=None, artisan_id=None):
        return self.client.post(
            f"/api/pro/v1/missions/{mission_id}/steps/{position}/execute",
            json=body or {},
            headers=self.headers(artisan_id),
        )

    def resume_mission(self, mission_id, artisan_id=None):
        return self.client.post(
            f"/api/pro/v1/missions/{mission_id}/resume",
            headers=self.headers(artisan_id),
        )

    def missions_of(self, artisan_id=None):
        with agent.app.app_context():
            return ProMission.query.filter_by(
                artisan_id=artisan_id or self.artisan_id
            ).all()

    # -- création / modèle de données ----------------------------------------

    def test_create_mission_persists_ordered_steps_with_dependencies(self):
        """Mission ordonnée : étapes chaînées séquentiellement par défaut."""
        response = self.create_mission([
            {"kind": "skill", "skill_id": "qualification"},
            {"kind": "skill", "skill_id": "travaux_sup"},
            {"kind": "skill", "skill_id": "coordination"},
        ])
        self.assertEqual(response.status_code, 201, response.get_json())
        mission = response.get_json()["mission"]
        self.assertEqual(mission["status"], "ready")
        steps = mission["steps"]
        self.assertEqual([s["position"] for s in steps], [1, 2, 3])
        # Dépendances séquentielles par défaut.
        self.assertEqual(steps[0]["depends_on"], [])
        self.assertEqual(steps[1]["depends_on"], [1])
        self.assertEqual(steps[2]["depends_on"], [2])
        # Statut par étape : seule la première est prête.
        self.assertEqual(steps[0]["status"], "ready")
        self.assertEqual(steps[1]["status"], "blocked")
        self.assertEqual(steps[2]["status"], "blocked")
        # Persistance en base.
        with agent.app.app_context():
            stored = ProMission.query.filter_by(id=mission["id"]).one()
            self.assertEqual(stored.status, "ready")
            self.assertEqual(len(stored.steps()), 3)

    def test_create_mission_validates_steps_and_cycles(self):
        """Étapes invalides, compétences inconnues et cycles sont refusés."""
        bad_payloads = [
            [],  # liste vide
            [{"kind": "unknown"}],
            [{"kind": "skill", "skill_id": "not_a_skill"}],
            [{"kind": "skill", "skill_id": "qualification", "operation": "hack"}],
            [{"kind": "laz_action", "action_type": "delete_everything"}],
            # Cycle : 1 dépend de 2, 2 dépend de 1.
            [
                {"kind": "skill", "skill_id": "qualification", "depends_on": [2]},
                {"kind": "skill", "skill_id": "travaux_sup", "depends_on": [1]},
            ],
        ]
        for steps in bad_payloads:
            with self.subTest(steps=steps):
                response = self.create_mission(steps)
                self.assertEqual(response.status_code, 400, response.get_json())
        with agent.app.app_context():
            self.assertEqual(ProMission.query.count(), 0)

    def test_idempotency_key_prevents_double_creation(self):
        """Même Idempotency-Key -> mission existante, jamais de doublon."""
        headers = {**self.headers(), "Idempotency-Key": "mission-cle-123"}
        steps = [{"kind": "skill", "skill_id": "qualification"}]
        first = self.create_mission(steps, headers=headers)
        self.assertEqual(first.status_code, 201)
        second = self.create_mission(steps, headers=headers)
        self.assertEqual(second.status_code, 200)
        payload = second.get_json()
        self.assertTrue(payload["idempotent_replay"])
        self.assertEqual(payload["mission"]["id"], first.get_json()["mission"]["id"])
        with agent.app.app_context():
            self.assertEqual(ProMission.query.count(), 1)

    def test_mission_routes_are_owner_scoped(self):
        """Une autre artisan ne peut ni lire ni reprendre la mission."""
        response = self.create_mission([{"kind": "skill", "skill_id": "qualification"}])
        mission_id = response.get_json()["mission"]["id"]
        self.assertEqual(self.get_mission(mission_id, self.other_artisan_id).status_code, 404)
        self.assertEqual(self.resume_mission(mission_id, self.other_artisan_id).status_code, 404)
        self.assertEqual(
            self.execute_step(mission_id, 1, artisan_id=self.other_artisan_id).status_code,
            404,
        )

    # -- exécution des étapes compétences -------------------------------------

    def test_skill_steps_execute_in_order_and_complete_mission(self):
        """Dépendances respectées, statut par étape, double exécution bloquée."""
        response = self.create_mission([
            {"kind": "skill", "skill_id": "qualification"},
            {"kind": "skill", "skill_id": "travaux_sup"},
        ])
        mission_id = response.get_json()["mission"]["id"]

        # Étape 2 bloquée tant que l'étape 1 n'est pas terminée.
        blocked = self.execute_step(mission_id, 2)
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.get_json()["blocked_by"], [1])

        # Étape 1 : démarrage puis rapport de résultat (module métier).
        started = self.execute_step(mission_id, 1)
        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.get_json()["step"]["status"], "in_progress")
        # Retour idempotent tant qu'aucun résultat n'est rapporté.
        again = self.execute_step(mission_id, 1)
        self.assertEqual(again.get_json()["step"]["status"], "in_progress")

        done = self.execute_step(mission_id, 1, {"summary": "Devis analysé dans le module."})
        self.assertEqual(done.status_code, 200)
        payload = done.get_json()
        self.assertEqual(payload["step"]["status"], "completed")
        self.assertFalse(payload["step"]["result"]["verified"])
        # L'étape 2 est maintenant prête.
        mission = payload["mission"]
        self.assertEqual(mission["steps"][1]["status"], "ready")
        self.assertEqual(mission["status"], "in_progress")

        # Double exécution de l'étape terminée : jamais ré-exécutée.
        replay = self.execute_step(mission_id, 1, {"summary": "Autre chose"})
        self.assertTrue(replay.get_json()["already_completed"])
        self.assertEqual(
            replay.get_json()["step"]["result"]["summary"],
            "Devis analysé dans le module.",
        )

        final = self.execute_step(mission_id, 2, {"summary": "Comparaison faite."})
        self.assertEqual(final.get_json()["mission"]["status"], "completed")
        self.assertTrue(
            all(s["status"] == "completed" for s in final.get_json()["mission"]["steps"])
        )

    # -- écritures Laz : confirmation obligatoire ------------------------------

    def test_laz_action_step_requires_confirmation_and_executes_once(self):
        """Écriture Laz : confirmation humaine, exécution unique côté Laz."""
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.create_mission([
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche mission"},
            }
        ])
        self.assertEqual(response.status_code, 201, response.get_json())
        mission_id = response.get_json()["mission"]["id"]
        # Écriture Laz : la étape exige une confirmation (requires_confirmation).
        self.assertTrue(response.get_json()["mission"]["steps"][0]["requires_confirmation"])

        executed = self.execute_step(mission_id, 1)
        self.assertEqual(executed.status_code, 202, executed.get_json())
        payload = executed.get_json()
        self.assertEqual(payload["mission"]["status"], "waiting_confirmation")
        self.assertEqual(payload["mission"]["steps"][0]["status"], "pending_confirmation")
        pending_id = payload["pending_action"]["id"]
        # Aucune écriture n'a encore atteint Laz.
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])

        # Ré-exécution idempotente : la MÊME action en attente est renvoyée,
        # jamais de doublon.
        replay = self.execute_step(mission_id, 1)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["pending_action"]["id"], pending_id)
        with agent.app.app_context():
            self.assertEqual(ProPendingAction.query.count(), 1)

        # Confirmation humaine via la route existante.
        confirm_url = f"/api/pro/v1/actions/{pending_id}/confirm"
        confirm = self.client.post(confirm_url, headers=self.headers())
        self.assertEqual(confirm.status_code, 200, confirm.get_json())
        self.assertTrue(confirm.get_json()["success"])
        task_calls = self.laz.requests_to("POST", "/api/v1/tasks")
        self.assertEqual(len(task_calls), 1)
        self.assertEqual(task_calls[0]["body"]["title"], "Tâche mission")

        # La mission suit l'exécution : étape terminée, mission terminée.
        followed = self.get_mission(mission_id)
        mission = followed.get_json()["mission"]
        self.assertEqual(mission["status"], "completed")
        self.assertEqual(mission["steps"][0]["status"], "completed")
        self.assertEqual(mission["steps"][0]["result"]["id"], "task_1")

        # Double confirmation : résultat déjà exécuté, aucune nouvelle écriture.
        second = self.client.post(confirm_url, headers=self.headers())
        self.assertTrue(second.get_json()["already_executed"])
        self.assertEqual(len(self.laz.requests_to("POST", "/api/v1/tasks")), 1)

    def test_laz_action_multiple_companies_requires_selection(self):
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"], company="cmp_test")
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"], company="cmp_other")
        response = self.create_mission([
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche entreprise"},
            }
        ])
        mission_id = response.get_json()["mission"]["id"]

        ambiguous = self.execute_step(mission_id, 1)
        self.assertEqual(ambiguous.status_code, 409, ambiguous.get_json())
        self.assertTrue(ambiguous.get_json()["requires_company_selection"])

        selected = self.execute_step(
            mission_id, 1, {"laz_company_id": "cmp_other"}
        )
        self.assertEqual(selected.status_code, 202, selected.get_json())
        self.assertEqual(
            selected.get_json()["pending_action"]["laz_company_id"], "cmp_other"
        )

    def test_laz_action_step_without_laz_connection_is_refused(self):
        """Sans connexion Laz, l'étape d'écriture est refusée (409)."""
        response = self.create_mission([
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche sans Laz"},
            }
        ])
        mission_id = response.get_json()["mission"]["id"]
        refused = self.execute_step(mission_id, 1)
        self.assertEqual(refused.status_code, 409)
        self.assertTrue(refused.get_json()["requires_laz_reconnection"])
        with agent.app.app_context():
            self.assertEqual(ProPendingAction.query.count(), 0)
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])

    # -- erreurs partielles et reprise ----------------------------------------

    def test_partial_error_then_resume_after_reconnection(self):
        """Erreur Laz partielle -> mission partial_error -> reprise après reconnexion."""
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.create_mission([
            {"kind": "skill", "skill_id": "qualification"},
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche à révoquer"},
            },
        ])
        mission_id = response.get_json()["mission"]["id"]

        # Étape 1 terminée (compétence).
        self.execute_step(mission_id, 1, {"summary": "Devis analysé."})
        # Étape 2 : action Laz en confirmation.
        pending = self.execute_step(mission_id, 2).get_json()["pending_action"]
        # Jeton révoqué côté faux serveur Laz.
        with agent.app.app_context():
            from laz_connector import decrypt_delegated_token
            row = db.session.get(ProPendingAction, pending["id"])
            raw_token = decrypt_delegated_token(row.delegated_token)
        self.laz.state.tokens[raw_token]["revoked"] = True

        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending['id']}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 410)

        # Erreur PARTIELLE : étape 1 terminée, étape 2 en échec.
        followed = self.get_mission(mission_id).get_json()["mission"]
        self.assertEqual(followed["status"], "partial_error")
        self.assertEqual(followed["steps"][0]["status"], "completed")
        self.assertEqual(followed["steps"][1]["status"], "failed")
        self.assertIn("reconnexion", followed["steps"][1]["error"])
        # L'étape en échec ne s'exécute pas directement : reprise via /resume.
        self.assertEqual(self.execute_step(mission_id, 2).status_code, 409)

        # Reprise après interruption : l'étape en échec redevient rejouable
        # (nouvelle tentative), l'étape terminée n'est JAMAIS réinitialisée.
        resumed = self.resume_mission(mission_id)
        self.assertEqual(resumed.status_code, 200, resumed.get_json())
        self.assertGreaterEqual(resumed.get_json()["resumed_steps"], 1)
        mission = resumed.get_json()["mission"]
        self.assertEqual(mission["steps"][1]["status"], "ready")
        self.assertEqual(mission["status"], "in_progress")
        self.assertEqual(mission["steps"][0]["status"], "completed")

        # Reconnexion Laz (nouveau jeton) puis nouvelle tentative : une action
        # en attente neuve, exécution unique côté Laz.
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        retry = self.execute_step(mission_id, 2)
        self.assertEqual(retry.status_code, 202, retry.get_json())
        new_pending_id = retry.get_json()["pending_action"]["id"]
        self.assertNotEqual(new_pending_id, pending["id"])
        confirm = self.client.post(
            f"/api/pro/v1/actions/{new_pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 200, confirm.get_json())
        self.assertEqual(len(self.laz.requests_to("POST", "/api/v1/tasks")), 1)
        final = self.get_mission(mission_id).get_json()["mission"]
        self.assertEqual(final["status"], "completed")

    def test_reconnection_reactivates_pending_step_without_double_execution(self):
        """Action rebinding après reconnexion -> étape réactivée, une seule écriture."""
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.create_mission([
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche rebinding"},
            }
        ])
        mission_id = response.get_json()["mission"]["id"]
        pending_id = self.execute_step(mission_id, 1).get_json()["pending_action"]["id"]
        with agent.app.app_context():
            from laz_connector import decrypt_delegated_token
            row = db.session.get(ProPendingAction, pending_id)
            raw_token = decrypt_delegated_token(row.delegated_token)
        self.laz.state.tokens[raw_token]["revoked"] = True
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 410)
        self.assertEqual(
            self.get_mission(mission_id).get_json()["mission"]["status"],
            "failed",
        )

        # Reconnexion Laz : la route lot E rebind l'action expirée en pending.
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        # La synchro de suivi réactive l'étape en pending_confirmation.
        followed = self.get_mission(mission_id).get_json()["mission"]
        self.assertEqual(followed["steps"][0]["status"], "pending_confirmation")
        self.assertEqual(followed["status"], "waiting_confirmation")

        # Confirmation de LA MÊME action : exécution unique côté Laz.
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 200, confirm.get_json())
        self.assertEqual(len(self.laz.requests_to("POST", "/api/v1/tasks")), 1)
        self.assertEqual(
            self.get_mission(mission_id).get_json()["mission"]["status"],
            "completed",
        )

    def test_temporary_laz_timeout_keeps_confirmed_action_retryable_and_idempotent(self):
        self.create_laz_connection(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.create_mission([
            {
                "kind": "laz_action",
                "action_type": "create_task",
                "params": {"title": "Tâche après incident réseau"},
            }
        ])
        mission_id = response.get_json()["mission"]["id"]
        pending = self.execute_step(mission_id, 1).get_json()["pending_action"]
        original_post = laz_connector.requests.post
        calls = 0

        def drop_first_response(*args, **kwargs):
            nonlocal calls
            result = original_post(*args, **kwargs)
            calls += 1
            if calls == 1:
                raise requests.Timeout("simulated lost Laz response")
            return result

        with patch.object(laz_connector.requests, "post", side_effect=drop_first_response):
            first = self.client.post(
                f"/api/pro/v1/actions/{pending['id']}/confirm", headers=self.headers()
            )
            self.assertEqual(first.status_code, 503, first.get_json())
            self.assertEqual(
                first.get_json()["action"]["status"],
                "pending",
            )
            self.assertEqual(
                self.get_mission(mission_id).get_json()["mission"]["status"],
                "waiting_confirmation",
            )

            retried = self.client.post(
                f"/api/pro/v1/actions/{pending['id']}/confirm", headers=self.headers()
            )

        self.assertEqual(retried.status_code, 200, retried.get_json())
        self.assertNotIn("error", retried.get_json()["action"])
        writes = self.laz.requests_to("POST", "/api/v1/tasks")
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0]["idempotency_key"], writes[1]["idempotency_key"])
        self.assertEqual(len(self.laz.state.idempotency), 1)
        self.assertEqual(
            self.get_mission(mission_id).get_json()["mission"]["status"],
            "completed",
        )

    # -- intégration du chatbot Pro --------------------------------------------

    def test_chat_skill_plan_becomes_ordered_mission(self):
        """Le plan « skills » du chatbot est persisté comme mission ordonnée."""
        with patch.object(pro_routes, "run_json", return_value={
            "action": "skills",
            "reply": "Analyser puis comparer.",
            "skills": [
                {"id": "qualification", "operation": "analyze_quote"},
                {"id": "travaux_sup", "operation": "compare_scope"},
            ],
        }):
            response = self.client.post(
                "/api/pro/v1/chat",
                json={"message": "Analyse ce devis puis compare les travaux"},
                headers=self.headers(),
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        task = response.get_json()["task"]
        with agent.app.app_context():
            missions = ProMission.query.filter_by(artisan_id=self.artisan_id).all()
            self.assertEqual(len(missions), 1)
            mission = missions[0]
            self.assertEqual(mission.task_id, task["id"])
            self.assertEqual(mission.conversation_id, task["conversation_id"])
            steps = mission.steps()
            self.assertEqual([s["kind"] for s in steps], ["skill", "skill"])
            self.assertEqual(steps[0]["skill_id"], "qualification")
            self.assertEqual(steps[1]["skill_id"], "travaux_sup")
            # Plan ordonné du chatbot -> dépendances séquentielles.
            self.assertEqual(steps[1]["depends_on"], [1])

    def test_chat_laz_action_becomes_mission_linked_to_pending_action(self):
        """Le plan « laz_action » du chatbot est persisté comme mission liée."""
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        with patch.object(pro_routes, "run_json", return_value={
            "action": "laz_action",
            "reply": "Je prépare la tâche.",
            "laz_operation": "create_task",
            "laz_params": {"title": "Tâche du chat"},
        }), patch.object(pro_routes, "run_text", return_value="Synthèse."):
            response = self.client.post(
                "/api/pro/v1/chat",
                json={
                    "message": "Crée une tâche Laz",
                    "laz_auth_code": code,
                    "laz_company_id": "cmp_test",
                },
                headers=self.headers(),
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        pending_id = response.get_json()["pending_action"]["id"]
        with agent.app.app_context():
            missions = ProMission.query.filter_by(artisan_id=self.artisan_id).all()
            self.assertEqual(len(missions), 1)
            mission = missions[0]
            self.assertEqual(mission.status, "waiting_confirmation")
            steps = mission.steps()
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0]["kind"], "laz_action")
            self.assertEqual(steps[0]["action_type"], "create_task")
            self.assertEqual(steps[0]["pending_action_id"], pending_id)
            self.assertEqual(steps[0]["status"], "pending_confirmation")
        # La confirmation exécute l'action et termine la mission (une écriture).
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(len(self.laz.requests_to("POST", "/api/v1/tasks")), 1)
        with agent.app.app_context():
            mission = ProMission.query.filter_by(artisan_id=self.artisan_id).one()
            self.assertEqual(mission.status, "completed")


if __name__ == "__main__":
    unittest.main()
