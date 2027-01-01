"""Tests automatisés de la synchronisation Laz par module (chantier 3).

Réutilise le faux serveur Laz HTTP de tests/test_pro_laz_flow.py (fixture
existante, enrichie ici avec des payloads portant des montants en unités
EUR et une route de rentabilité) et de VRAIES routes Pro
(/api/pro/v1/laz/modules, /api/pro/v1/laz/sync/<module>) : require_pro_agent
n'est JAMAIS mocké. Seuls les appels IA ne sont pas nécessaires ici.

Couvre :
- les lectures par module avec les scopes Laz (devis, chantier, achats,
  travaux_sup, coordination, dashboard/profitability) ;
- le mapping centimes/unités (montants Laz en unités EUR -> centimes Pro,
  quantités inchangées) ;
- les écritures Laz : JAMAIS via la synchro (lecture seule), uniquement via
  ProPendingAction + confirmation ;
- le module « documents » en LECTURE (métadonnées uniquement via
  GET /api/v1/documents avec le scope documents:read, aucun binaire copié) ;
- les erreurs de connexion (absente, expirée) et l'absence d'abonnement Pro.
"""

import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_laz_sync_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_laz_sync_mock"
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
import pro_laz_sync
from pro_laz_sync import normalize_laz_item
import pro_routes
from test_pro_laz_flow import FakeLazServer, _FakeLazState


# ---------------------------------------------------------------------------
# Faux serveur Laz enrichi (heap de tests/test_pro_laz_flow.py)
# ---------------------------------------------------------------------------


class _SyncLazState(_FakeLazState):
    """État du faux serveur Laz avec payloads riches (montants en unités).

    Ajoute par rapport à la fixture de base :
    - des listes non vides pour quotes, purchases, expenses, invoices,
      tasks, contacts, avec des montants en unités EUR (ex. "125.50") ;
    - la route GET /api/v1/projects/<id>/profitability (scope
      profitability:read), absente de la fixture de base.
    """

    RICH_GETS = {
        "/api/v1/quotes": ("quotes:read", [
            {
                "id": "quote_1",
                "reference": "DEV-001",
                "object": "Rénovation salle de bain",
                "status": "Brouillon",
                "project_id": "proj_1",
                "total_ht": "1250.50",
                "total_ttc": "1500.60",
                "lines": [
                    {
                        "description": "Main d'œuvre",
                        "qty": "10",
                        "unit": "h",
                        "unit_price": "125.50",
                    }
                ],
            }
        ]),
        "/api/v1/purchases": ("purchases:read", [
            {
                "id": "purchase_1",
                "description": "Sac de ciment",
                "qty": "20",
                "unit": "sac",
                "amount": "80.00",
                "project_id": "proj_1",
            }
        ]),
        "/api/v1/expenses": ("finance:read", [
            {
                "id": "expense_1",
                "label": "Location nacelle",
                "amount": "125.50",
                "expense_date": "2026-01-15",
                "category": "location",
            }
        ]),
        "/api/v1/invoices": ("invoices:read", [
            {
                "id": "invoice_1",
                "object": "Facture ciment",
                "status": "Brouillon",
                "total_ht": "80.00",
                "total_ttc": "96.00",
            }
        ]),
        "/api/v1/tasks": ("tasks:read", [
            {
                "id": "task_1",
                "title": "Commander le ciment",
                "status": "todo",
                "project_id": "proj_1",
                "priority": "high",
            }
        ]),
        "/api/v1/contacts": ("contacts:read", [
            {
                "id": "contact_1",
                "name": "Client Martin",
                "contact_type": "client",
                "email": "martin@example.test",
            }
        ]),
        "/api/v1/documents": ("documents:read", [
            {
                "id": "doc_1",
                "name": "Plan-RDC.pdf",
                "doc_type": "PDF",
                "source": "upload",
                "mime_type": "application/pdf",
                "size_bytes": 102400,
                "external_url": None,
                "links": [{"entity_type": "project", "entity_id": "proj_1"}],
                "created_at": "2026-01-10T09:00:00Z",
                "updated_at": "2026-01-10T09:00:00Z",
            }
        ]),
    }

    def make_handler(self):
        base_handler = super().make_handler()
        state = self

        class Handler(base_handler):
            def do_GET(self):
                rich = state.RICH_GETS.get(self.path)
                if rich is not None:
                    if self._auth(rich[0]) is None:
                        return
                    self._log_request({})
                    self._send_json(200, rich[1])
                    return
                if self.path == "/api/v1/projects/proj_1/profitability":
                    if self._auth("profitability:read") is None:
                        return
                    self._log_request({})
                    self._send_json(200, {
                        "project_id": "proj_1",
                        "revenue": "3000.00",
                        "costs": "1800.50",
                        "margin": "1199.50",
                    })
                    return
                super().do_GET()

        return Handler


class SyncFakeLazServer(FakeLazServer):
    """Serveur Laz factice local avec l'état enrichi _SyncLazState."""

    def __init__(self):
        self.state = _SyncLazState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.state.make_handler())
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        import threading
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()


# ---------------------------------------------------------------------------
# Tests des routes de synchronisation (vraies routes Pro)
# ---------------------------------------------------------------------------


class ProLazSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")
        agent.app.config.update(TESTING=True, RATELIMIT_ENABLED=False)

    @classmethod
    def tearDownClass(cls):
        # Le rate limiter de flask-limiter est lu une seule fois à l'init
        # (RATELIMIT_ENABLED inopérant en test) et ses buckets sont partagés
        # par session (clé user:{artisan_id}, les ids repartent à 1 après
        # purge des tables). On laisse les buckets vides pour les suites
        # exécutées après ce fichier.
        agent.limiter.reset()

    def setUp(self):
        self.client = agent.app.test_client()
        agent.limiter.reset()
        with agent.app.app_context():
            ProPendingAction.query.delete()
            ProMission.query.delete()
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
        self.laz = SyncFakeLazServer()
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
            "Authorization": "Bearer " + agent.create_token(
                artisan_id or self.artisan_id
            )
        }

    def connect_laz(self, scopes, company="cmp_test"):
        """Connecte Laz via la VRAIE route /api/artisan/laz-sync/connection."""
        code = self.laz.state.make_code(scopes, company_id=company)
        response = self.client.post(
            "/api/artisan/laz-sync/connection",
            json={"laz_auth_code": code, "laz_company_id": company},
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def sync(self, module, artisan_id=None, company=None):
        query = f"?laz_company_id={company}" if company else ""
        return self.client.get(
            f"/api/pro/v1/laz/sync/{module}{query}",
            headers=self.headers(artisan_id),
        )

    def pending_actions_count(self):
        with agent.app.app_context():
            return ProPendingAction.query.count()

    # -- liste des modules ----------------------------------------------------

    def test_modules_list_includes_documents_available(self):
        """La liste expose documents comme disponible (GET /api/v1/documents)."""
        response = self.client.get(
            "/api/pro/v1/laz/modules", headers=self.headers()
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertFalse(data["connected"])
        self.assertTrue(data["read_only"])
        modules = {m["key"]: m for m in data["modules"]}
        for key in ("devis", "chantier", "achats", "travaux_sup",
                    "coordination", "dashboard", "documents"):
            self.assertIn(key, modules)
            self.assertTrue(modules[key]["available"])

    def test_modules_list_reflects_connection_scopes(self):
        """Les scopes accordés par la connexion Laz sont reflétés par read."""
        self.connect_laz(["quotes:read", "tasks:read"])
        response = self.client.get(
            "/api/pro/v1/laz/modules", headers=self.headers()
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["connected"])
        modules = {m["key"]: m for m in data["modules"]}
        devis_reads = {r["name"]: r for r in modules["devis"]["reads"]}
        self.assertTrue(devis_reads["quotes"]["granted"])
        coordination = {r["name"]: r for r in modules["coordination"]["reads"]}
        self.assertTrue(coordination["tasks"]["granted"])
        self.assertFalse(coordination["contacts"]["granted"])
        achats = {r["name"]: r for r in modules["achats"]["reads"]}
        self.assertFalse(achats["purchases"]["granted"])

    # -- synchronisation par module -------------------------------------------

    def test_sync_devis_reads_quotes_and_maps_cents(self):
        """devis -> quotes : montants convertis en centimes, quantités intactes."""
        self.connect_laz(["quotes:read"])
        response = self.sync("devis")
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["read_only"])
        quotes = data["data"]["quotes"]
        self.assertEqual(quotes["count"], 1)
        item = quotes["items"][0]
        # Unité Laz d'origine conservée + variant centimes Pro.
        self.assertEqual(item["total_ht"], "1250.50")
        self.assertEqual(item["total_ht_cents"], 125050)
        self.assertEqual(item["total_ttc_cents"], 150060)
        line = item["lines"][0]
        self.assertEqual(line["unit_price"], "125.50")
        self.assertEqual(line["unit_price_cents"], 12550)
        self.assertEqual(line["qty"], "10")  # quantité en unités Laz inchangée
        # Lecture seule : aucune écriture Laz, aucune ProPendingAction.
        for path in ("/api/v1/quotes", "/api/v1/tasks", "/api/v1/expenses",
                     "/api/v1/projects", "/api/v1/purchases",
                     "/api/v1/invoices", "/api/v1/contacts"):
            self.assertEqual(self.laz.requests_to("POST", path), [])
        self.assertEqual(self.pending_actions_count(), 0)

    def test_sync_chantier_reads_projects(self):
        self.connect_laz(["projects:read"])
        response = self.sync("chantier")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        projects = data["data"]["projects"]
        self.assertEqual(projects["count"], 1)
        self.assertEqual(projects["items"][0]["id"], "proj_1")
        self.assertEqual(projects["items"][0]["name"], "Chantier test")

    def test_sync_achats_reads_purchases_expenses_invoices(self):
        """achats -> purchases + expenses + invoices avec mapping centimes."""
        self.connect_laz(["purchases:read", "finance:read", "invoices:read"])
        response = self.sync("achats")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(set(data), {"purchases", "expenses", "invoices"})
        self.assertEqual(data["purchases"]["items"][0]["amount_cents"], 8000)
        self.assertEqual(data["purchases"]["items"][0]["qty"], "20")
        self.assertEqual(data["expenses"]["items"][0]["amount_cents"], 12550)
        self.assertEqual(data["invoices"]["items"][0]["total_ttc_cents"], 9600)

    def test_sync_achats_partial_when_scope_missing(self):
        """Scope absent -> warning par read, les autres lectures aboutissent."""
        self.connect_laz(["purchases:read"])
        response = self.sync("achats")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(set(payload["data"]), {"purchases"})
        warned = {w["scope"] for w in payload["warnings"]}
        self.assertIn("finance:read", warned)
        self.assertIn("invoices:read", warned)

    def test_sync_travaux_sup_uses_laz_quotes(self):
        self.connect_laz(["quotes:read"])
        response = self.sync("travaux_sup")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["quotes"]["items"][0]["reference"], "DEV-001")

    def test_sync_coordination_reads_tasks_and_contacts(self):
        self.connect_laz(["tasks:read", "contacts:read"])
        response = self.sync("coordination")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["tasks"]["items"][0]["title"], "Commander le ciment")
        self.assertEqual(
            data["contacts"]["items"][0]["email"], "martin@example.test"
        )

    def test_sync_dashboard_includes_profitability(self):
        """dashboard -> summary + rentabilité par chantier (2 scopes requis)."""
        self.connect_laz(["dashboard:read", "projects:read", "profitability:read"])
        response = self.sync("dashboard")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["dashboard"]["items"][0]["projects_count"], 1)
        profitability = data["profitability"]
        self.assertEqual(profitability["count"], 1)
        item = profitability["items"][0]
        self.assertEqual(item["project_id"], "proj_1")
        self.assertEqual(item["revenue_cents"], 300000)
        self.assertEqual(item["margin_cents"], 119950)

    def test_sync_dashboard_without_profitability_scope_warns(self):
        self.connect_laz(["dashboard:read"])
        response = self.sync("dashboard")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("dashboard", payload["data"])
        self.assertNotIn("profitability", payload["data"])
        warned = {w["read"] for w in payload["warnings"]}
        self.assertIn("profitability", warned)

    # -- erreurs de connexion --------------------------------------------------

    def test_sync_multiple_companies_requires_explicit_company(self):
        self.connect_laz(["quotes:read"], company="cmp_test")
        self.connect_laz(["quotes:read"], company="cmp_other")

        ambiguous = self.sync("devis")
        self.assertEqual(ambiguous.status_code, 409, ambiguous.get_json())
        self.assertEqual(ambiguous.get_json()["error_code"], "COMPANY_REQUIRED")
        self.assertTrue(ambiguous.get_json()["requires_company_selection"])

        selected = self.sync("devis", company="cmp_other")
        self.assertEqual(selected.status_code, 200, selected.get_json())
        self.assertEqual(selected.get_json()["connection"]["company_id"], "cmp_other")

    def test_sync_without_connection_returns_409(self):
        response = self.sync("devis")
        self.assertEqual(response.status_code, 409)
        payload = response.get_json()
        self.assertEqual(payload["error_code"], "NO_CONNECTION")
        self.assertTrue(payload["requires_laz_reconnection"])

    def test_sync_expired_connection_token_returns_410(self):
        self.connect_laz(["quotes:read"])
        with agent.app.app_context():
            connection = LazConnection.query.filter_by(
                artisan_id=self.artisan_id
            ).first()
            connection.expires_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(hours=1)
            )
            db.session.commit()
        response = self.sync("devis")
        self.assertEqual(response.status_code, 410)
        payload = response.get_json()
        self.assertEqual(payload["error_code"], "TOKEN_EXPIRED")
        self.assertTrue(payload["requires_laz_reconnection"])
        # Aucun appel de donnée n'a été tentée auprès de Laz.
        self.assertEqual(self.laz.requests_to("GET", "/api/v1/quotes"), [])

    def test_sync_unknown_module_returns_404(self):
        self.connect_laz(["quotes:read"])
        response = self.sync("module_inconnu")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error_code"], "UNKNOWN_MODULE")

    # -- documents : lecture des métadonnées via GET /api/v1/documents ----------

    def test_sync_documents_reads_metadata_only(self):
        """documents -> GET /api/v1/documents (métadonnées seules, aucune écriture)."""
        self.connect_laz(["documents:read"])
        response = self.sync("documents")
        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        items = payload["data"]["documents"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "doc_1")
        self.assertEqual(items[0]["name"], "Plan-RDC.pdf")
        self.assertEqual(items[0]["size_bytes"], 102400)
        self.assertNotIn("content", items[0])
        self.assertEqual(len(self.laz.requests_to("GET", "/api/v1/documents")), 1)
        self.assertEqual(self.laz.requests_to("POST", "/api/v1/documents"), [])

    def test_sync_documents_without_scope_warns(self):
        """Sans documents:read, le module retourne un avertissement sans appeler Laz."""
        self.connect_laz(["quotes:read"])
        response = self.sync("documents")
        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["warnings"])
        self.assertEqual(self.laz.requests_to("GET", "/api/v1/documents"), [])

    # -- abonnement Pro requis --------------------------------------------------

    def test_sync_routes_require_pro_subscription(self):
        other_id = self.create_artisan(is_pro=False)
        for path in ("/api/pro/v1/laz/modules", "/api/pro/v1/laz/sync/devis"):
            response = self.client.get(path, headers=self.headers(other_id))
            self.assertEqual(response.status_code, 403)
            self.assertTrue(response.get_json()["requires_pro_subscription"])


# ---------------------------------------------------------------------------
# Tests unitaires du mapping centimes / unités
# ---------------------------------------------------------------------------


class LazSyncMappingTests(unittest.TestCase):
    def test_money_fields_get_cents_variant(self):
        mapped = normalize_laz_item({"amount": "125.50", "label": "Ciment"})
        self.assertEqual(mapped["amount"], "125.50")  # unité d'origine conservée
        self.assertEqual(mapped["amount_cents"], 12550)
        self.assertEqual(mapped["label"], "Ciment")

    def test_french_locale_amounts_are_converted(self):
        mapped = normalize_laz_item({"total_ht": "1 234,56 €"})
        self.assertEqual(mapped["total_ht_cents"], 123456)
        mapped = normalize_laz_item({"total_ttc": "12,5"})
        self.assertEqual(mapped["total_ttc_cents"], 1250)

    def test_quantities_stay_in_units(self):
        mapped = normalize_laz_item({"qty": "10", "unit": "h"})
        self.assertEqual(mapped, {"qty": "10", "unit": "h"})

    def test_uninterpretable_amount_has_no_cents_variant(self):
        mapped = normalize_laz_item({"amount": "pas un montant"})
        self.assertNotIn("amount_cents", mapped)

    def test_non_dict_item_is_wrapped(self):
        self.assertEqual(
            normalize_laz_item("brut"), {"value": "brut"}
        )

    def test_field_projection(self):
        mapped = normalize_laz_item(
            {"id": "q1", "secret": "x", "total_ht": "10.00"},
            ("id", "total_ht"),
        )
        self.assertEqual(mapped, {"id": "q1", "total_ht": "10.00",
                                  "total_ht_cents": 1000})

    def test_documents_module_is_declared_available(self):
        self.assertIn("documents", pro_laz_sync.LAZ_SYNC_MODULES)
        self.assertNotIn("documents", pro_laz_sync.LAZ_SYNC_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
