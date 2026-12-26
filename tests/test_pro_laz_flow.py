"""Tests automatisés du flux Pro ↔ Laz (lot D).

Un faux serveur Laz HTTP local (http.server.ThreadingHTTPServer dans un
thread) implémente :
- POST /api/v1/integrations/pro/token (échange code → jeton délégué,
  code à usage unique, client_secret vérifié) ;
- les routes de données et d'actions utilisées par le connecteur
  (projects, dashboard, quotes, contacts, expenses, tasks, purchases,
  invoices), avec vérification Bearer + scopes et idempotence
  Idempotency-Key (rejeu à l'identique, 409 si corps différent).

Les tests passent par de VRAIES routes Pro (/api/pro/v1/chat,
/api/pro/v1/actions/<id>/confirm) avec de vrais entitlements actifs en base
de test : require_pro_agent n'est JAMAIS mocké. Seuls les appels IA
(run_json / run_text) sont stubbés pour un plan déterministe.
"""

import hashlib
import json
import os
import threading
import time
import unittest
import uuid
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_laz_flow_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_laz_flow_mock"
os.environ["AI_PROVIDER"] = "gemini"

import agent
import laz_connector
from ai_models import AIQuotaUsage
from database import Artisan, ArtisanAISubscription, Lead, db
from entitlements import Entitlement, SubscriptionEvent
from laz_connector import LazConnectorError
from pro_models import (
    LazConnection,
    MarketplaceSearchPreference,
    ProAgentSettings,
    ProAgentTask,
    ProConversation,
    ProDocument,
    ProPendingAction,
    ProSubscription,
)
import pro_routes


# ---------------------------------------------------------------------------
# Faux serveur Laz HTTP
# ---------------------------------------------------------------------------


class _FakeLazState:
    """État mutable du faux serveur Laz (codes, jetons, idempotence, log)."""

    def __init__(self, client_secret="test-secret"):
        self.client_secret = client_secret
        self.codes = {}        # code -> {scopes, company_id, user_id, expires_in, used}
        self.tokens = {}       # raw_token -> {scopes, company_id, user_id, expires_at, revoked}
        self.idempotency = {}  # (method, path, key) -> {request_hash, status, body}
        self.requests_log = []  # {method, path, authorization, idempotency_key, body}
        self._counter = 0

    def make_code(self, scopes, company_id="cmp_test", user_id="usr_test",
                  expires_in=3600):
        code = f"code-{uuid.uuid4().hex}"
        self.codes[code] = {
            "scopes": list(scopes),
            "company_id": company_id,
            "user_id": user_id,
            "expires_in": expires_in,
            "used": False,
        }
        return code

    def make_handler(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silencieux
                pass

            # -- utilitaires HTTP ------------------------------------------
            def _send_json(self, status, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    return json.loads(raw) if raw else {}
                except ValueError:
                    return {}

            def _log_request(self, body):
                state.requests_log.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "idempotency_key": self.headers.get("Idempotency-Key"),
                    "body": body,
                })

            def _auth(self, required_scope=None):
                """Vérifie Bearer + expiration + révocation + scope."""
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"detail": {
                        "code": "UNAUTHORIZED", "message": "Jeton requis."}})
                    return None
                info = state.tokens.get(auth[7:].strip())
                if info is None or info["revoked"]:
                    self._send_json(401, {"detail": {
                        "code": "INVALID_TOKEN",
                        "message": "Jeton délégué invalide ou révoqué."}})
                    return None
                if info["expires_at"] <= time.time():
                    self._send_json(401, {"detail": {
                        "code": "EXPIRED_TOKEN",
                        "message": "Jeton délégué expiré."}})
                    return None
                if required_scope and required_scope not in info["scopes"] \
                        and "admin" not in info["scopes"]:
                    self._send_json(403, {"detail": {
                        "code": "FORBIDDEN",
                        "message": f"Scope requis : {required_scope}."}})
                    return None
                return info

            def _write(self, path, required_scope, handler):
                """Route d'écriture avec idempotence Idempotency-Key."""
                if self._auth(required_scope) is None:
                    return
                body = self._read_body()
                self._log_request(body)
                idem_key = self.headers.get("Idempotency-Key")
                if idem_key:
                    entry_key = (self.command, path, idem_key)
                    request_hash = hashlib.sha256(
                        json.dumps(body, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                    existing = state.idempotency.get(entry_key)
                    if existing is not None:
                        if existing["request_hash"] != request_hash:
                            self._send_json(409, {"detail": {
                                "code": "IDEMPOTENCY_CONFLICT",
                                "message": "Clé d'idempotence utilisée avec "
                                           "une requête différente."}})
                        else:
                            self._send_json(existing["status"], existing["body"])
                        return
                    status, payload = handler(body)
                    state.idempotency[entry_key] = {
                        "request_hash": request_hash,
                        "status": status,
                        "body": payload,
                    }
                    self._send_json(status, payload)
                else:
                    status, payload = handler(body)
                    self._send_json(status, payload)

            def _read(self, path, required_scope, payload):
                if self._auth(required_scope) is None:
                    return
                self._log_request({})
                self._send_json(200, payload)

            # -- routes ------------------------------------------------------
            def do_POST(self):
                if self.path == "/api/v1/integrations/pro/token":
                    self._exchange_token()
                    return
                routes = {
                    "/api/v1/tasks": ("tasks:write", self._create_task),
                    "/api/v1/quotes": ("quotes:write", self._create_quote),
                    "/api/v1/expenses": ("finance:write", self._create_expense),
                    "/api/v1/projects": ("projects:write", self._create_project),
                    "/api/v1/purchases": ("purchases:write", self._create_purchase),
                    "/api/v1/invoices": ("invoices:write", self._create_invoice),
                    "/api/v1/contacts": ("contacts:write", self._create_contact),
                }
                route = routes.get(self.path)
                if route is not None:
                    self._write(self.path, route[0], route[1])
                    return
                self._send_json(404, {"detail": {"code": "NOT_FOUND",
                                                 "message": "Route inconnue."}})

            def do_GET(self):
                routes = {
                    "/api/v1/projects": ("projects:read", [
                        {"id": "proj_1", "name": "Chantier test",
                         "status": "en_cours"},
                    ]),
                    "/api/v1/dashboard/summary": ("dashboard:read", {
                        "projects_count": 1, "quotes_count": 0,
                    }),
                    "/api/v1/quotes": ("quotes:read", []),
                    "/api/v1/contacts": ("contacts:read", []),
                    "/api/v1/expenses": ("finance:read", []),
                    "/api/v1/tasks": ("tasks:read", []),
                    "/api/v1/purchases": ("purchases:read", []),
                    "/api/v1/invoices": ("invoices:read", []),
                }
                route = routes.get(self.path)
                if route is None:
                    self._send_json(404, {"detail": {"code": "NOT_FOUND",
                                                     "message": "Route inconnue."}})
                    return
                self._read(self.path, route[0], route[1])

            def do_PATCH(self):
                if self.path.startswith("/api/v1/projects/"):
                    self._write(self.path, "projects:write", self._update_project)
                    return
                self._send_json(404, {"detail": {"code": "NOT_FOUND",
                                                 "message": "Route inconnue."}})

            # -- handlers métier ---------------------------------------------
            def _exchange_token(self):
                body = self._read_body()
                self._log_request(body)
                if body.get("client_secret") != state.client_secret:
                    self._send_json(401, {"detail": {
                        "code": "INVALID_CLIENT", "message": "Client secret invalide."}})
                    return
                code_info = state.codes.get(body.get("code", ""))
                if code_info is None or code_info["used"]:
                    self._send_json(400, {"detail": {
                        "code": "INVALID_CODE",
                        "message": "Code d'autorisation invalide ou déjà utilisé."}})
                    return
                code_info["used"] = True
                state._counter += 1
                raw_token = f"laz-delegated-token-{state._counter}"
                state.tokens[raw_token] = {
                    "scopes": list(code_info["scopes"]),
                    "company_id": code_info["company_id"],
                    "user_id": code_info["user_id"],
                    "expires_at": time.time() + code_info["expires_in"],
                    "revoked": False,
                }
                self._send_json(200, {
                    "access_token": raw_token,
                    "token_type": "Bearer",
                    "expires_in": code_info["expires_in"],
                    "scopes": list(code_info["scopes"]),
                    "company_id": code_info["company_id"],
                    "user_id": code_info["user_id"],
                })

            def _create_task(self, body):
                return 201, {"id": "task_1", **body}

            def _create_quote(self, body):
                return 201, {"id": "quote_1", **body}

            def _create_expense(self, body):
                return 201, {"id": "expense_1", **body}

            def _create_project(self, body):
                return 201, {"id": "proj_new", **body}

            def _create_purchase(self, body):
                return 201, {"id": "purchase_1", **body}

            def _create_invoice(self, body):
                return 201, {"id": "invoice_1", **body}

            def _create_contact(self, body):
                return 201, {"id": "contact_1", **body}

            def _update_project(self, body):
                return 200, {"id": self.path.rsplit("/", 1)[-1], **body}

        return Handler


class FakeLazServer:
    """Serveur Laz factice local, démarré dans un thread daemon."""

    def __init__(self):
        self.state = _FakeLazState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.state.make_handler())
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def requests_to(self, method, path):
        return [
            r for r in self.state.requests_log
            if r["method"] == method and r["path"] == path
        ]


# Scopes nécessaires au chat Pro : la route exchange le code puis consulte
# projects + dashboard pour construire le contexte Laz.
CHAT_READ_SCOPES = ["projects:read", "dashboard:read"]


class ProLazFlowTests(unittest.TestCase):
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
            ProPendingAction.query.delete()
            LazConnection.query.delete()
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
        # Vrais entitlements Pro actifs en base de test (aucun mock de
        # require_pro_agent) : artisan plan pro + ProSubscription active.
        self.artisan_id = self.create_artisan(is_pro=True)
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

    def headers(self):
        return {"Authorization": "Bearer " + agent.create_token(self.artisan_id)}

    def chat(self, plan, laz_code=None, laz_company="cmp_test"):
        """Appelle /api/pro/v1/chat avec le plan IA stubbé."""
        body = {"message": "Test flux Laz", "mode": "plan"}
        if laz_code is not None:
            body["laz_auth_code"] = laz_code
            body["laz_company_id"] = laz_company
        with patch.object(pro_routes, "run_json", return_value=plan), \
                patch.object(pro_routes, "run_text", return_value="Synthèse de test."):
            return self.client.post(
                "/api/pro/v1/chat", json=body, headers=self.headers()
            )

    def pending_actions(self):
        with agent.app.app_context():
            return ProPendingAction.query.all()

    # -- tests ---------------------------------------------------------------

    def test_code_exchange_then_laz_query_with_scopes(self):
        """Échange code → jeton délégué, puis laz_query avec les scopes."""
        code = self.laz.state.make_code(
            CHAT_READ_SCOPES + ["quotes:read", "contacts:read"]
        )
        response = self.chat(
            {
                "action": "laz_query",
                "reply": "Voici tes données Laz.",
                "laz_scopes": ["projects", "dashboard", "quotes", "contacts"],
            },
            laz_code=code,
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["action"], "laz_query")
        self.assertIn("projects", data["laz_data"])
        self.assertIn("dashboard", data["laz_data"])
        self.assertIn("laz:projects", data["context_used"])
        # Le code a bien été échangé contre un jeton côté faux serveur Laz.
        token_calls = self.laz.requests_to("POST", "/api/v1/integrations/pro/token")
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(token_calls[0]["body"]["grant_type"], "authorization_code")
        self.assertEqual(token_calls[0]["body"]["client_secret"], "test-secret")
        # Les appels de données portent le jeton délégué Bearer.
        projects_calls = self.laz.requests_to("GET", "/api/v1/projects")
        self.assertTrue(projects_calls)
        self.assertTrue(
            projects_calls[0]["authorization"].startswith("Bearer laz-delegated-token-")
        )
        # Le code à usage unique ne peut pas être rejoué.
        replay = self.client.post(
            "/api/pro/v1/integrations/laz/test",
            json={"laz_auth_code": code, "laz_company_id": "cmp_test"},
            headers=self.headers(),
        )
        self.assertEqual(replay.status_code, 502)
        self.assertFalse(replay.get_json()["success"])

    def test_laz_action_pending_confirm_executed_only_once(self):
        """laz_action → pending → confirm → exécuté UNE SEULE fois."""
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat(
            {
                "action": "laz_action",
                "reply": "Je prépare la tâche.",
                "laz_operation": "create_task",
                "laz_params": {"title": "Tâche test flux"},
            },
            laz_code=code,
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["action"], "confirm_needed")
        pending_id = data["pending_action"]["id"]
        # L'action en attente stocke la VRAIE expiration du jeton (lot D).
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            self.assertEqual(pending.status, "pending")
            self.assertIsNotNone(pending.delegated_expires_at)
            self.assertGreater(pending.delegated_expires_at, pending.created_at)
        # Double confirmation : la 2e retourne le résultat déjà exécuté.
        confirm_url = f"/api/pro/v1/actions/{pending_id}/confirm"
        first = self.client.post(confirm_url, headers=self.headers())
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.get_json()["success"])
        second = self.client.post(confirm_url, headers=self.headers())
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.get_json()["already_executed"])
        # Une seule requête POST /tasks a atteint le faux serveur Laz.
        task_calls = self.laz.requests_to("POST", "/api/v1/tasks")
        self.assertEqual(len(task_calls), 1)
        self.assertEqual(task_calls[0]["body"]["title"], "Tâche test flux")

    def test_idempotency_key_propagated_to_laz(self):
        """La Idempotency-Key de l'action en attente est propagée à Laz."""
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["quotes:write"])
        response = self.chat(
            {
                "action": "laz_action",
                "reply": "Je prépare le devis.",
                "laz_operation": "create_quote",
                "laz_params": {"client_id": "contact_1", "object": "Devis test"},
            },
            laz_code=code,
        )
        pending_id = response.get_json()["pending_action"]["id"]
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 200)
        quote_calls = self.laz.requests_to("POST", "/api/v1/quotes")
        self.assertEqual(len(quote_calls), 1)
        idem_key = quote_calls[0]["idempotency_key"]
        self.assertIsNotNone(idem_key)
        self.assertTrue(idem_key.startswith(f"pro-{self.artisan_id}-"))
        # La clé stockée en base est bien celle transmise à Laz.
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            self.assertEqual(pending.idempotency_key, idem_key)

    def test_revoked_token_confirm_returns_410_reconnection_required(self):
        """Jeton révoqué côté Laz → confirm renvoie 410 « reconnexion requise »."""
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat(
            {
                "action": "laz_action",
                "reply": "Je prépare la tâche.",
                "laz_operation": "create_task",
                "laz_params": {"title": "Tâche révoquée"},
            },
            laz_code=code,
        )
        pending_id = response.get_json()["pending_action"]["id"]
        # Révoquer le jeton délégué côté faux serveur Laz.
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            from laz_connector import decrypt_delegated_token
            raw_token = decrypt_delegated_token(pending.delegated_token)
        self.laz.state.tokens[raw_token]["revoked"] = True
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 410)
        self.assertIn("reconnexion Laz", confirm.get_json()["error"])
        # Aucune exécution côté Laz, action marquée expirée.
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])
        with agent.app.app_context():
            self.assertEqual(
                db.session.get(ProPendingAction, pending_id).status, "expired"
            )

    def test_expired_token_connector_error_is_clear(self):
        """Jeton expiré côté Laz → LazConnectorError EXPIRED_TOKEN (401)."""
        code = self.laz.state.make_code(["projects:read"])
        delegated = laz_connector.get_delegated_token_from_code(code, "cmp_test")
        # Faire expirer le jeton côté faux serveur Laz.
        self.laz.state.tokens[delegated.access_token]["expires_at"] = time.time() - 1
        with self.assertRaises(LazConnectorError) as ctx:
            laz_connector.laz_list_projects(delegated)
        self.assertEqual(ctx.exception.code, "EXPIRED_TOKEN")
        self.assertEqual(ctx.exception.status_code, 401)

    def test_add_project_note_rejected_not_supported(self):
        """add_project_note retiré de ACTION_MAP (lot D) : non proposé."""
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["projects:write"])
        response = self.chat(
            {
                "action": "laz_action",
                "reply": "Je prépare la note.",
                "laz_operation": "add_project_note",
                "laz_params": {"project_id": "proj_1", "note": "Note test"},
            },
            laz_code=code,
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        # Pas d'action en attente créée pour une opération non supportée.
        self.assertEqual(data["action"], "respond")
        self.assertIn("pas encore supportée", data["reply"])
        self.assertEqual(self.pending_actions(), [])
        # Aucune écriture n'a atteint le faux serveur Laz.
        for method, path in (
            ("POST", "/api/v1/tasks"),
            ("POST", "/api/v1/quotes"),
            ("POST", "/api/v1/expenses"),
        ):
            self.assertEqual(self.laz.requests_to(method, path), [])

    def test_confirm_respects_real_delegated_token_expiration(self):
        """Confirm refuse une action dont le jeton délégué a expiré (410)."""
        # expires_in=30s : le connecteur soustrait une marge de 60s, la
        # véritable expiration du jeton est donc DÉJÀ passée à la création.
        code = self.laz.state.make_code(
            CHAT_READ_SCOPES + ["tasks:write"], expires_in=30
        )
        response = self.chat(
            {
                "action": "laz_action",
                "reply": "Je prépare la tâche.",
                "laz_operation": "create_task",
                "laz_params": {"title": "Tâche jeton expiré"},
            },
            laz_code=code,
        )
        self.assertEqual(response.status_code, 200)
        pending_id = response.get_json()["pending_action"]["id"]
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            self.assertIsNotNone(pending.delegated_expires_at)
            self.assertLess(
                pending.delegated_expires_at,
                datetime_now_naive(),
            )
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 410)
        self.assertIn("reconnexion Laz", confirm.get_json()["error"])
        # Le jeton expiré n'a jamais été utilisé : aucune écriture Laz.
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])
        with agent.app.app_context():
            self.assertEqual(
                db.session.get(ProPendingAction, pending_id).status, "expired"
            )

    def test_laz_query_without_scope_returns_laz_error(self):
        """laz_query sans scope read suffisant → erreur Laz claire dans la reply."""
        # Jeton sans projects:read : la route Laz répond 403.
        code = self.laz.state.make_code(["dashboard:read"])
        response = self.chat(
            {
                "action": "laz_query",
                "reply": "Voici tes données.",
                "laz_scopes": ["projects"],
            },
            laz_code=code,
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertIn("laz_error", data)
        self.assertIn("Impossible de consulter Laz", data["reply"])

    def test_new_laz_actions_use_the_real_laz_contracts(self):
        cases = [
            ("create_expense", {"label": "Ciment", "amount": "125.50", "expense_date": "2026-01-15"}, "/api/v1/expenses", "finance:write"),
            ("create_project", {"name": "Chantier Martin"}, "/api/v1/projects", "projects:write"),
            ("create_purchase", {"description": "Sac de ciment", "amount": "80.00"}, "/api/v1/purchases", "purchases:write"),
            ("create_invoice", {"object": "Facture Martin", "lines": [{"description": "Main d’œuvre", "qty": "1", "unit_price": "500"}]}, "/api/v1/invoices", "invoices:write"),
            ("create_contact", {"name": "Client Martin", "contact_type": "client"}, "/api/v1/contacts", "contacts:write"),
        ]
        for operation, params, path, scope in cases:
            with self.subTest(operation=operation):
                code = self.laz.state.make_code(CHAT_READ_SCOPES + [scope])
                response = self.chat({
                    "action": "laz_action",
                    "reply": "Action préparée.",
                    "laz_operation": operation,
                    "laz_params": params,
                }, laz_code=code)
                self.assertEqual(response.status_code, 200, response.get_json())
                pending_id = response.get_json()["pending_action"]["id"]
                confirm = self.client.post(
                    f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
                )
                self.assertEqual(confirm.status_code, 200, confirm.get_json())
                calls = self.laz.requests_to("POST", path)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["body"], params)

    def test_laz_action_rejects_sensitive_status_and_unknown_fields(self):
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["invoices:write"])
        response = self.chat({
            "action": "laz_action",
            "reply": "Je prépare la facture.",
            "laz_operation": "create_invoice",
            "laz_params": {"object": "Facture", "status": "Envoyée"},
        }, laz_code=code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["action"], "respond")
        self.assertIn("brouillon", response.get_json()["reply"])
        self.assertEqual(self.pending_actions(), [])
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/invoices"), [])

        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat({
            "action": "laz_action",
            "reply": "Je prépare la tâche.",
            "laz_operation": "create_task",
            "laz_params": {"title": "Tâche", "amount_ht": 100},
        }, laz_code=code)
        self.assertEqual(response.get_json()["action"], "respond")
        self.assertIn("non supporté", response.get_json()["reply"])
        self.assertEqual(self.pending_actions(), [])

    def test_reconnection_rebinds_expired_action_without_automatic_execution(self):
        first_code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat({
            "action": "laz_action",
            "reply": "Je prépare la tâche.",
            "laz_operation": "create_task",
            "laz_params": {"title": "Action reprise"},
        }, laz_code=first_code)
        pending_id = response.get_json()["pending_action"]["id"]
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            old_token = pending.delegated_token
            pending.status = "expired"
            pending.delegated_expires_at = datetime_now_naive() - timedelta(minutes=1)
            db.session.commit()

        second_code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        reconnected = self.client.post(
            "/api/artisan/laz-sync/connection",
            json={"laz_auth_code": second_code, "laz_company_id": "cmp_test"},
            headers=self.headers(),
        )
        self.assertEqual(reconnected.status_code, 200, reconnected.get_json())
        with agent.app.app_context():
            pending = db.session.get(ProPendingAction, pending_id)
            self.assertEqual(pending.status, "pending")
            self.assertNotEqual(pending.delegated_token, old_token)
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 200, confirm.get_json())
        self.assertEqual(len(self.laz.requests_to("POST", "/api/v1/tasks")), 1)

    def test_reconnection_with_reduced_scopes_invalidates_pending_action(self):
        first_code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat({
            "action": "laz_action",
            "reply": "Je prépare la tâche.",
            "laz_operation": "create_task",
            "laz_params": {"title": "Action sans nouveau scope"},
        }, laz_code=first_code)
        pending_id = response.get_json()["pending_action"]["id"]
        second_code = self.laz.state.make_code(CHAT_READ_SCOPES)
        reconnected = self.client.post(
            "/api/artisan/laz-sync/connection",
            json={"laz_auth_code": second_code, "laz_company_id": "cmp_test"},
            headers=self.headers(),
        )
        self.assertEqual(reconnected.status_code, 200)
        with agent.app.app_context():
            self.assertEqual(db.session.get(ProPendingAction, pending_id).status, "failed")
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 409)
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])

    def test_revoke_connection_cancels_pending_actions(self):
        code = self.laz.state.make_code(CHAT_READ_SCOPES + ["tasks:write"])
        response = self.chat({
            "action": "laz_action",
            "reply": "Je prépare la tâche.",
            "laz_operation": "create_task",
            "laz_params": {"title": "Action à révoquer"},
        }, laz_code=code)
        pending_id = response.get_json()["pending_action"]["id"]
        with patch.object(pro_routes, "revoke_laz_delegated_token", return_value={"revoked": 1}) as revoke:
            revoked = self.client.post(
                "/api/artisan/laz-sync/revoke",
                json={"laz_company_id": "cmp_test"},
                headers=self.headers(),
            )
        self.assertEqual(revoked.status_code, 200, revoked.get_json())
        revoke.assert_called_once()
        self.assertNotIn("delegated_token", revoked.get_json())
        with agent.app.app_context():
            self.assertIsNone(LazConnection.query.filter_by(artisan_id=self.artisan_id).first())
            self.assertEqual(db.session.get(ProPendingAction, pending_id).status, "cancelled")
        confirm = self.client.post(
            f"/api/pro/v1/actions/{pending_id}/confirm", headers=self.headers()
        )
        self.assertEqual(confirm.status_code, 409)
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/tasks"), [])


def datetime_now_naive():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


if __name__ == "__main__":
    unittest.main()
