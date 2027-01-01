import json
import io
import os
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_pro_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["BILLING_CHECKOUT_ENABLED"] = "false"
os.environ["STRIPE_PRICE_LAZ_SOLO"] = ""
os.environ["STRIPE_PRICE_LAZ_EQUIPE"] = ""
os.environ["LAZ_SOLO_PRICE_CENTS"] = ""
os.environ["LAZ_EQUIPE_PRICE_CENTS"] = ""
os.environ["STRIPE_PRICE_PRO_INDEPENDANT"] = ""
os.environ["STRIPE_PRICE_PRO_EQUIPE"] = ""
os.environ["STRIPE_SECRET_KEY"] = "sk_test_pro_routes_mock"
# Le helper e-mail legacy doit passer par l'adaptateur (FakeProvider gemini).
os.environ["AI_PROVIDER"] = "gemini"

import agent
from ai_models import (
    AIChantier,
    AIChantierEntry,
    AIExtraWork,
    AIUsageEvent,
    AIInvoice,
    AIQuoteAnalysis,
    AIFollowUp,
    AIFollowUpLog,
)
from database import Artisan, ArtisanAISubscription, Lead, db
from entitlements import Entitlement, SubscriptionEvent
from ai_providers import ProviderResponse
from pro_models import (
    MarketplaceSearchPreference,
    ProAgentSettings,
    ProAgentTask,
    ProConversation,
    ProDocument,
    ProSubscription,
)
from pro_routes import _search_marketplace


class FakeStripeObject(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class FakeStripeCollection(list):
    def auto_paging_iter(self):
        return iter(self)


def monthly_stripe_price(amount_cents):
    return FakeStripeObject(
        active=True,
        unit_amount=amount_cents,
        currency="eur",
        recurring={"interval": "month", "interval_count": 1},
    )


class ProRoutesTests(unittest.TestCase):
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
        agent.limiter.reset()
        with agent.app.app_context():
            AIChantierEntry.query.delete()
            AIUsageEvent.query.delete()
            AIInvoice.query.delete()
            AIQuoteAnalysis.query.delete()
            AIExtraWork.query.delete()
            AIFollowUpLog.query.delete()
            AIFollowUp.query.delete()
            AIChantier.query.delete()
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
        self.pro_id = self.create_artisan(is_pro=True)
        self.other_pro_id = self.create_artisan(is_pro=True)
        self.activate_pro_agent(self.pro_id)
        self.activate_pro_agent(self.other_pro_id)

    def test_production_configuration_fails_closed_for_weak_secrets_and_payments(self):
        valid = {
            "FLASK_ENV": "production",
            "IS_TEST_MODE": "false",
            "SECRET_KEY": "s" * 40,
            "JWT_SECRET": "j" * 40,
            "ADMIN_SECRET": "a" * 40,
            "DATABASE_URL": "postgresql://db.example/batiswift",
            "LEAD_PAYMENTS_ENABLED": "false",
        }
        agent.validate_production_config(valid)

        with self.assertRaisesRegex(RuntimeError, "SECRET_KEY"):
            agent.validate_production_config({
                **valid,
                "SECRET_KEY": "dev-secret-key-change-in-prod",
            })
        with self.assertRaisesRegex(RuntimeError, "SECRET_KEY"):
            agent.validate_production_config({
                **valid,
                "SECRET_KEY": "short",
                "IS_TEST_MODE": "true",
            })
        with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
            agent.validate_production_config({
                **valid,
                "DATABASE_URL": "sqlite:///local.db",
            })
        with self.assertRaisesRegex(RuntimeError, "STRIPE_WEBHOOK_SECRET"):
            agent.validate_production_config({
                **valid,
                "LEAD_PAYMENTS_ENABLED": "true",
                "STRIPE_SECRET_KEY": "sk_test_never_called",
                "STRIPE_PUBLISHABLE_KEY": "pk_test_never_called",
            })
        with self.assertRaisesRegex(RuntimeError, "JWT_EXPIRATION_HOURS"):
            agent.validate_production_config({**valid, "JWT_EXPIRATION_HOURS": "0"})

    def test_stripe_admin_overview_keeps_currency_totals_separate(self):
        now = int(time.time())
        payment_intents = FakeStripeCollection([
            FakeStripeObject(
                status="succeeded", amount=1000, currency="eur", created=now
            ),
            FakeStripeObject(
                status="succeeded", amount=2500, currency="usd", created=now
            ),
        ])
        subscriptions = FakeStripeCollection([
            FakeStripeObject(items={"data": [
                FakeStripeObject(price={
                    "unit_amount": 1000,
                    "currency": "eur",
                    "recurring": {"interval": "month"},
                }),
                FakeStripeObject(price={
                    "unit_amount": 2500,
                    "currency": "usd",
                    "recurring": {"interval": "month"},
                }),
            ]}),
        ])
        with patch.object(agent, "ADMIN_SECRET", "admin-test-secret"), patch.object(
            agent.stripe, "api_key", "sk_test_currency"
        ), patch.object(
            agent.stripe.Balance,
            "retrieve",
            return_value=FakeStripeObject(
                available=[
                    {"amount": 500, "currency": "eur"},
                    {"amount": 750, "currency": "usd"},
                ],
                pending=[],
            ),
        ), patch.object(
            agent.stripe.PaymentIntent,
            "list",
            return_value=payment_intents,
        ), patch.object(
            agent.stripe.Subscription,
            "list",
            return_value=subscriptions,
        ):
            response = self.client.get(
                "/api/admin/stripe/overview",
                headers={"X-Admin-Secret": "admin-test-secret"},
            )

        self.assertEqual(response.status_code, 200)
        body = response.json
        self.assertEqual(body["revenue"]["ca_total_eur"], 10.0)
        self.assertEqual(body["revenue"]["mrr_eur"], 10.0)
        self.assertEqual(
            body["revenue"]["currency_totals"]["USD"]["revenue_total"],
            25.0,
        )
        self.assertEqual(body["balance"]["available_eur"], 5.0)
        self.assertEqual(body["daily_30d"][0]["amount_eur"], 10.0)
        self.assertEqual(
            {item["currency"] for item in body["daily_30d_by_currency"]},
            {"EUR", "USD"},
        )

    def test_stripe_finance_admin_endpoint_is_protected_and_json_safe(self):
        charge = FakeStripeObject(
            id="ch_1",
            amount=1200,
            currency="usd",
            status="succeeded",
            created=int(time.time()),
            customer="cus_1",
            billing_details={"email": "client@example.test"},
            description="Test charge",
        )
        price = FakeStripeObject(
            id="price_1",
            unit_amount=1200,
            currency="usd",
            nickname="Plan test",
            recurring={"interval": "month", "interval_count": 1},
            product="prod_1",
        )
        subscription = FakeStripeObject(
            id="sub_1",
            status="active",
            customer="cus_1",
            current_period_start=1,
            current_period_end=2,
            cancel_at_period_end=False,
            items={"data": [FakeStripeObject(id="si_1", quantity=1, price=price)]},
        )
        with patch.object(agent, "ADMIN_SECRET", "admin-test-secret"), patch.object(
            agent.stripe, "api_key", "sk_test_currency"
        ), patch.object(
            agent.stripe.Balance,
            "retrieve",
            return_value=FakeStripeObject(
                available=[{"amount": 100, "currency": "usd"}],
                pending=[],
            ),
        ), patch.object(
            agent.stripe.Charge,
            "list",
            return_value=FakeStripeCollection([charge]),
        ), patch.object(
            agent.stripe.Subscription,
            "list",
            return_value=FakeStripeCollection([subscription]),
        ), patch.object(
            agent.stripe.Invoice,
            "list",
            return_value=FakeStripeCollection([]),
        ), patch.object(
            agent.stripe.Refund,
            "list",
            return_value=FakeStripeCollection([]),
        ), patch.object(
            agent.stripe.BalanceTransaction,
            "list",
            return_value=FakeStripeCollection([]),
        ):
            denied = self.client.get("/api/admin/stripe/finance")
            response = self.client.get(
                "/api/admin/stripe/finance",
                headers={"X-Admin-Secret": "admin-test-secret"},
            )

        self.assertEqual(denied.status_code, 403)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["payments"][0]["currency"], "usd")
        self.assertEqual(response.json["subscriptions"][0]["amount"], 1200)
        self.assertEqual(response.json["subscriptions"][0]["interval"], "month")

    def activate_pro_agent(self, artisan_id):
        with agent.app.app_context():
            db.session.add(ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id=f"cs_active_{artisan_id}",
                stripe_subscription_id=f"sub_active_{artisan_id}",
                status="active",
            ))
            db.session.commit()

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
            return artisan.id

    @staticmethod
    def headers(artisan_id):
        return {"Authorization": "Bearer " + agent.create_token(artisan_id)}

    def post_stripe_webhook(self, event):
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test"}), patch(
            "agent.stripe.Webhook.construct_event", return_value=event
        ):
            return self.client.post(
                "/api/webhook/stripe",
                data=b"synthetic webhook",
                headers={"Stripe-Signature": "synthetic-signature"},
            )

    def create_lead(
        self,
        city="Paris",
        consent=True,
        latitude=48.8566,
        longitude=2.3522,
        lead_type="generale",
        direct_artisan_id=None,
    ):
        with agent.app.app_context():
            lead = Lead(
                client_nom="Client confidentiel",
                client_telephone="0612345678",
                client_ville=city,
                latitude=latitude,
                longitude=longitude,
                description="Adresse et coordonnées privées du client.",
                type_travaux="plomberie",
                statut="disponible",
                demande_type=lead_type,
                direct_artisan_id=direct_artisan_id,
                consentement_coordonnees=consent,
                budget_estime=5000,
            )
            db.session.add(lead)
            db.session.commit()
            return lead.id

    def test_marketplace_results_never_return_contacts_or_exact_distance(self):
        lead_id = self.create_lead()
        self.create_lead(
            consent=False,
            lead_type="directe",
            direct_artisan_id=self.pro_id,
        )

        response = self.client.post(
            "/api/pro/v1/marketplace/search",
            headers=self.headers(self.pro_id),
            json={"criteria": {"profession": "plomberie", "radius_km": 10}},
        )

        self.assertEqual(response.status_code, 200)
        lead = response.json["results"][0]
        self.assertEqual(lead["id"], lead_id)
        self.assertIn("sector", lead)
        self.assertIn("project_type", lead)
        self.assertIn("price_eur", lead)
        self.assertEqual(lead["distance_km"], 0)
        self.assertEqual(lead["distance_km"] % 5, 0)
        self.assertEqual(response.json["total"], 1)
        self.assertNotIn("description", lead)
        self.assertNotIn("client_nom", lead)
        self.assertNotIn("client_telephone", lead)
        self.assertNotIn("city", lead)
        self.assertNotIn("budget_estimate", lead)
        self.assertNotIn("project_details", lead)
        self.assertTrue(response.json["purchase_requires_confirmation"])

    def test_search_preferences_are_isolated_by_artisan(self):
        created = self.client.post(
            "/api/pro/v1/preferences",
            headers=self.headers(self.pro_id),
            json={
                "name": "Chantiers à Paris",
                "criteria": {"profession": "plomberie", "city": "Paris"},
            },
        )
        self.assertEqual(created.status_code, 201)
        preference_id = created.json["preference"]["id"]

        other_preferences = self.client.get(
            "/api/pro/v1/preferences",
            headers=self.headers(self.other_pro_id),
        )
        foreign_update = self.client.put(
            f"/api/pro/v1/preferences/{preference_id}",
            headers=self.headers(self.other_pro_id),
            json={"name": "Accès interdit"},
        )

        self.assertEqual(other_preferences.status_code, 200)
        self.assertEqual(other_preferences.json["preferences"], [])
        self.assertEqual(foreign_update.status_code, 404)

    def test_autonomy_setting_is_persistent_scoped_and_never_enables_auto_execution(self):
        default = self.client.get(
            "/api/pro/v1/settings",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(default.status_code, 200)
        self.assertEqual(default.json["settings"]["autonomy_level"], "supervised")
        self.assertTrue(default.json["settings"]["human_confirmation_required"])
        self.assertFalse(default.json["settings"]["autonomous_execution_enabled"])
        self.assertEqual(
            default.json["settings"]["execution_policy"]["execution"],
            "explicit_user_action",
        )
        self.assertIn(
            "lead_purchase",
            default.json["settings"]["execution_policy"][
                "forbidden_automated_operations"
            ],
        )

        invalid = self.client.put(
            "/api/pro/v1/settings",
            headers=self.headers(self.pro_id),
            json={"autonomy_level": []},
        )
        updated = self.client.put(
            "/api/pro/v1/settings",
            headers=self.headers(self.pro_id),
            json={"autonomy_level": "assisted"},
        )
        other = self.client.get(
            "/api/pro/v1/settings",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(updated.json["settings"]["autonomy_level"], "assisted")
        self.assertTrue(updated.json["settings"]["human_confirmation_required"])
        self.assertFalse(updated.json["settings"]["autonomous_execution_enabled"])
        self.assertEqual(
            updated.json["settings"]["execution_policy"]["planning_scope"],
            "proactive_suggestions",
        )
        self.assertEqual(
            updated.json["settings"]["execution_policy"]["execution"],
            "explicit_user_action",
        )
        self.assertEqual(other.json["settings"]["autonomy_level"], "supervised")

        with patch("pro_routes.run_json", return_value={
            "action": "respond",
            "reply": "Je peux préparer les étapes, sans les exécuter.",
        }) as planner:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Aidez-moi à préparer ce chantier."},
            )
        self.assertEqual(response.status_code, 200)
        prompt = planner.call_args.args[0]
        self.assertIn("Mode assisté", prompt)
        self.assertIn("n'exécute jamais d'action", prompt)

    def test_city_only_search_does_not_return_other_cities(self):
        paris_id = self.create_lead(city="Paris")
        self.create_lead(city="Lyon")

        with agent.app.app_context():
            artisan = db.session.get(Artisan, self.pro_id)
            result = _search_marketplace(
                {"city": "Paris"},
                artisan,
                lambda _city: (48.8566, 2.3522),
                agent.haversine,
            )

        self.assertEqual([item["id"] for item in result["results"]], [paris_id])

    def test_search_does_not_offer_leads_outside_marketplace_purchase_radius(self):
        self.create_lead(latitude=49.5)

        response = self.client.post(
            "/api/pro/v1/marketplace/search",
            headers=self.headers(self.pro_id),
            json={"criteria": {"profession": "plomberie", "radius_km": 100}},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["results"], [])
        self.assertIn("rayon Marketplace", response.json["notice"])

    def test_non_pro_cannot_use_marketplace_search(self):
        free_id = self.create_artisan()

        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(free_id),
        )
        search = self.client.post(
            "/api/pro/v1/marketplace/search",
            headers=self.headers(free_id),
            json={"criteria": {"profession": "plomberie", "radius_km": 10}},
        )

        self.assertEqual(status.status_code, 200)
        self.assertFalse(status.json["access"])
        self.assertEqual(search.status_code, 403)

    def test_legacy_fields_grant_no_pro_access(self):
        """Regle produit : Bat iSwift n'est pas commercialise, aucun
        abonnement historique n'est preserve. Sans entitlement dans le
        registre central, require_pro_agent refuse (403) meme si
        Artisan.plan='pro' et subscription_active=True : les champs legacy
        ne donnent aucun droit et ne sont pas derives."""
        legacy_id = self.create_artisan(is_pro=True)

        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(legacy_id),
        )
        search = self.client.post(
            "/api/pro/v1/marketplace/search",
            headers=self.headers(legacy_id),
            json={"criteria": {"profession": "plomberie", "radius_km": 10}},
        )

        self.assertFalse(status.json["access"])
        self.assertEqual(search.status_code, 403)
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=legacy_id).count(), 0
            )
            self.assertEqual(
                SubscriptionEvent.query.filter_by(
                    artisan_id=legacy_id, event_type="entitlement_derived"
                ).count(), 0,
            )

    def test_legacy_price_alone_cannot_open_new_checkout(self):
        """L'ancien Price ID ne doit pas rendre vendable un plan non confirmé."""
        legacy_id = self.create_artisan(is_pro=True)
        with patch.dict(os.environ, {"STRIPE_PRICE_BATISWIFT_PRO": "price_test_pro"}), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch("agent.stripe.checkout.Session.create") as create:
            response = self.client.post(
                "/api/pro/v1/checkout",
                headers=self.headers(legacy_id),
            )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json["active_for_sale"])
        create.assert_not_called()

    def test_new_checkout_stays_closed_without_approved_price_configuration(self):
        artisan_id = self.create_artisan()
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "false",
            "STRIPE_PRICE_BATISWIFT_PRO": "",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ):
            response = self.client.post(
                "/api/pro/v1/checkout",
                headers=self.headers(artisan_id),
            )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json["active_for_sale"])

    def test_new_checkout_uses_configured_price_and_remains_pending(self):
        artisan_id = self.create_artisan()
        checkout = SimpleNamespace(
            id="cs_new_pro_test",
            url="https://checkout.stripe.test/session",
            expires_at=int(time.time()) + 3600,
        )
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_testpro",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch.object(
            agent.stripe.Price,
            "retrieve",
            return_value=monthly_stripe_price(1999),
        ), patch("agent.stripe.checkout.Session.create", return_value=checkout) as create:
            response = self.client.post(
                "/api/pro/v1/checkout",
                headers=self.headers(artisan_id),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["checkout_url"], checkout.url)
        self.assertEqual(create.call_args.kwargs["line_items"], [
            {"price": "price_testpro", "quantity": 1}
        ])
        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(artisan_id),
        )
        self.assertFalse(status.json["access"])

    def test_checkout_rejects_stripe_price_that_differs_from_catalog(self):
        artisan_id = self.create_artisan()
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_wrongamount",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch.object(
            agent.stripe.Price,
            "retrieve",
            return_value=monthly_stripe_price(1900),
        ), patch("agent.stripe.checkout.Session.create") as create:
            response = self.client.post(
                "/api/billing/v1/checkout",
                headers=self.headers(artisan_id),
            )

        self.assertEqual(response.status_code, 503)
        self.assertTrue(response.json["checkout_not_configured"])
        create.assert_not_called()

    def test_laz_checkout_needs_explicit_monthly_amount(self):
        artisan_id = self.create_artisan()
        checkout = SimpleNamespace(
            id="cs_laz_solo_test",
            url="https://checkout.stripe.test/session",
            expires_at=int(time.time()) + 3600,
        )
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_LAZ_SOLO": "price_lazsolotest",
            "LAZ_SOLO_PRICE_CENTS": "1299",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch.object(
            agent.stripe.Price,
            "retrieve",
            return_value=monthly_stripe_price(1299),
        ), patch(
            "agent.stripe.checkout.Session.create",
            return_value=checkout,
        ) as create:
            response = self.client.post(
                "/api/billing/v1/checkout",
                headers=self.headers(artisan_id),
                json={"plan": "laz_solo"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            create.call_args.kwargs["line_items"],
            [{"price": "price_lazsolotest", "quantity": 1}],
        )
        with agent.app.app_context():
            saved = ProSubscription.query.filter_by(
                stripe_checkout_session_id="cs_laz_solo_test"
            ).one()
            self.assertEqual(saved.plan_code, "laz_solo")

    def test_checkout_status_is_scoped_to_the_authenticated_artisan(self):
        response = self.client.get(
            f"/api/pro/v1/checkout/cs_active_{self.pro_id}",
            headers=self.headers(self.other_pro_id),
        )

        self.assertEqual(response.status_code, 404)

    def test_signed_webhook_payment_status_controls_new_pro_access(self):
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            db.session.add(ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id="cs_webhook_test",
                status="checkout_pending",
            ))
            db.session.commit()

        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_webhook_test",
                    "mode": "subscription",
                    "metadata": {
                        "type": "ecosystem_subscription",
                        "artisan_id": str(artisan_id),
                    },
                    "subscription": "sub_webhook_test",
                    "customer": "cus_webhook_test",
                    "payment_status": "unpaid",
                }
            },
        }
        unpaid = self.post_stripe_webhook(event)

        self.assertEqual(unpaid.status_code, 200)
        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(artisan_id),
        )
        self.assertFalse(status.json["access"])

        invoice_event = {
            "type": "invoice.payment_succeeded",
            "data": {"object": {"subscription": "sub_webhook_test"}},
        }
        paid = self.post_stripe_webhook(invoice_event)

        self.assertEqual(paid.status_code, 200)
        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(artisan_id),
        )
        self.assertTrue(status.json["access"])
        self.assertNotIn("legacy_plan_access", status.json)

    def test_ecosystem_subscription_webhook_grants_laz_without_pro(self):
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            db.session.add(ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id="cs_laz_webhook",
                status="checkout_pending",
                plan_code="laz_solo",
            ))
            db.session.commit()

        response = self.post_stripe_webhook({
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_laz_webhook",
                    "mode": "subscription",
                    "metadata": {
                        "type": "ecosystem_subscription",
                        "artisan_id": str(artisan_id),
                        "plan": "laz_solo",
                    },
                    "subscription": "sub_laz_webhook",
                    "customer": "cus_laz_webhook",
                    "payment_status": "paid",
                }
            },
        })

        status = self.client.get(
            "/api/billing/v1/status",
            headers=self.headers(artisan_id),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(status.json["pro_active"])
        self.assertTrue(status.json["laz_active"])
        self.assertEqual(status.json["plan"], "laz_solo")
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(
                    artisan_id=artisan_id, right="pro", status="active"
                ).count(),
                0,
            )
            self.assertEqual(
                Entitlement.query.filter_by(
                    artisan_id=artisan_id, right="laz", status="active"
                ).count(),
                1,
            )

    def test_legacy_checkout_webhook_does_not_grant_new_pro_access(self):
        """Une session checkout de type legacy (offre retiree) est accusee sans
        effet : aucun champ legacy modifie, aucun entitlement, aucun acces."""
        artisan_id = self.create_artisan()
        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_legacy_paid",
                    "mode": "subscription",
                    "metadata": {
                        "type": "legacy_batiswift_pro",
                        "artisan_id": str(artisan_id),
                    },
                    "subscription": "sub_legacy_paid",
                    "customer": "cus_legacy_paid",
                    "payment_status": "paid",
                }
            },
        }

        response = self.post_stripe_webhook(event)
        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(artisan_id),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(status.json["access"])
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertNotEqual(artisan.plan, "pro")
            self.assertFalse(artisan.subscription_active)
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )

    def test_failed_unrelated_subscription_does_not_revoke_pro_access(self):
        """Un paiement échoué sur un abonnement sans rapport ne révoque pas
        le droit Pro du registre."""
        with agent.app.app_context():
            artisan = db.session.get(Artisan, self.pro_id)
            artisan.stripe_customer_id = "cus_shared"
            artisan.stripe_subscription_id = "sub_legacy_active"
            db.session.commit()

        event = {
            "type": "invoice.payment_failed",
            "data": {
                "object": {
                    "subscription": "sub_unrelated",
                    "customer": "cus_shared",
                }
            },
        }
        response = self.post_stripe_webhook(event)
        status = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(self.pro_id),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(status.json["access"])

    def test_new_subscription_webhooks_sync_past_due_renewal_and_cancellation(self):
        subscription_id = f"sub_active_{self.pro_id}"
        updated = self.post_stripe_webhook({
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": subscription_id,
                    "status": "past_due",
                    "cancel_at_period_end": False,
                    "current_period_end": int(time.time()) + 3600,
                    "metadata": {"type": "batiswift_pro"},
                }
            },
        })
        status_after_failure = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(self.pro_id),
        )
        renewed = self.post_stripe_webhook({
            "type": "invoice.payment_succeeded",
            "data": {"object": {"subscription": subscription_id}},
        })
        status_after_renewal = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(self.pro_id),
        )
        canceled = self.post_stripe_webhook({
            "type": "customer.subscription.deleted",
            "data": {"object": {"id": subscription_id}},
        })
        delayed_checkout = self.post_stripe_webhook({
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": f"cs_active_{self.pro_id}",
                    "mode": "subscription",
                    "metadata": {
                        "type": "batiswift_pro",
                        "artisan_id": str(self.pro_id),
                    },
                    "subscription": subscription_id,
                    "payment_status": "paid",
                }
            },
        })
        status_after_cancel = self.client.get(
            "/api/pro/v1/status",
            headers=self.headers(self.pro_id),
        )

        self.assertEqual(updated.status_code, 200)
        self.assertFalse(status_after_failure.json["access"])
        self.assertEqual(renewed.status_code, 200)
        self.assertTrue(status_after_renewal.json["access"])
        self.assertEqual(canceled.status_code, 200)
        self.assertEqual(delayed_checkout.status_code, 200)
        self.assertFalse(status_after_cancel.json["access"])

    def test_legacy_checkout_route_delegates_to_central_checkout(self):
        """/api/create-subscription (route de compatibilite conservee) delegue
        au checkout central : une seule logique de checkout, droits
        centralises. Corps JSON vide -> offre par defaut pro_independant."""
        artisan_id = self.create_artisan()
        checkout = SimpleNamespace(
            id="cs_legacy_delegated",
            url="https://checkout.stripe.test/session",
            expires_at=int(time.time()) + 3600,
        )
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_indeptest",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch.object(
            agent.stripe.Price,
            "retrieve",
            return_value=monthly_stripe_price(1999),
        ), patch("agent.stripe.checkout.Session.create", return_value=checkout) as create:
            response = self.client.post(
                "/api/create-subscription",
                headers=self.headers(artisan_id),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["checkout_url"], checkout.url)
        self.assertEqual(
            create.call_args.kwargs["line_items"],
            [{"price": "price_indeptest", "quantity": 1}],
        )
        with agent.app.app_context():
            subscription = ProSubscription.query.filter_by(
                stripe_checkout_session_id="cs_legacy_delegated"
            ).one()
            self.assertEqual(subscription.plan_code, "pro_independant")

    def test_legacy_checkout_route_forwards_plan_body(self):
        """La delegation transmet le corps JSON : plan pro_equipe demande et
        price ID specifique utilise."""
        artisan_id = self.create_artisan()
        checkout = SimpleNamespace(
            id="cs_legacy_equipe",
            url="https://checkout.stripe.test/session",
            expires_at=int(time.time()) + 3600,
        )
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_EQUIPE": "price_equipetest",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch.object(
            agent.stripe.Price,
            "retrieve",
            return_value=monthly_stripe_price(4999),
        ), patch("agent.stripe.checkout.Session.create", return_value=checkout) as create:
            response = self.client.post(
                "/api/create-subscription",
                headers=self.headers(artisan_id),
                json={"plan": "pro_equipe"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            create.call_args.kwargs["line_items"],
            [{"price": "price_equipetest", "quantity": 1}],
        )
        with agent.app.app_context():
            subscription = ProSubscription.query.filter_by(
                stripe_checkout_session_id="cs_legacy_equipe"
            ).one()
            self.assertEqual(subscription.plan_code, "pro_equipe")

    def test_legacy_checkout_route_503_if_central_view_missing(self):
        """Si la vue du checkout central est introuvable : 503 + pointeur."""
        artisan_id = self.create_artisan()
        view_functions = dict(agent.app.view_functions)
        view_functions.pop("pro_checkout_create", None)
        with patch.object(agent.app, "view_functions", view_functions):
            response = self.client.post(
                "/api/create-subscription",
                headers=self.headers(artisan_id),
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["use"], "/api/pro/v1/checkout")

    def test_new_checkout_blocks_double_billing_for_active_subscriber(self):
        """Double facturation impossible : un droit Pro actif dans le registre
        (derive d'un ProSubscription actif) bloque tout nouveau checkout."""
        artisan_id = self.create_artisan()
        self.activate_pro_agent(artisan_id)

        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_testpro",
        }), patch.object(
            agent.stripe, "api_key", "sk_test_placeholder"
        ), patch("agent.stripe.checkout.Session.create") as create:
            response = self.client.post(
                "/api/pro/v1/checkout",
                headers=self.headers(artisan_id),
            )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json["already_subscribed"])
        create.assert_not_called()

    def test_chat_dispatches_only_to_an_active_legacy_skill(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.commit()

        with patch("pro_routes.run_json", return_value={
            "action": "skill",
            "reply": "Analyse du devis",
            "skill_id": "qualification",
        }):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Aide-moi à analyser un devis"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["skill"]["available"])
        self.assertEqual(
            response.json["skill"]["workspace_url"],
            "/app-ai/modules/qualification.html",
        )
        self.assertEqual(response.json["skill"]["operation"], "analyze_quote")

    def test_document_import_stores_extracted_text_without_retaining_original(self):
        uploaded = self.client.post(
            "/api/pro/v1/documents",
            headers=self.headers(self.pro_id),
            data={
                "title": "Mon devis",
                "fichier": (io.BytesIO(b"Devis plomberie, total TTC 1200 EUR"), "devis.txt"),
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(uploaded.status_code, 201)
        document = uploaded.json["document"]
        self.assertEqual(document["title"], "Mon devis")
        self.assertEqual(document["extracted_text"], "Devis plomberie, total TTC 1200 EUR")
        self.assertEqual(document["extraction_method"], "text")
        self.assertNotIn("original", document)
        foreign = self.client.get(
            f"/api/pro/v1/documents/{document['id']}",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(foreign.status_code, 404)

    def test_image_import_uses_quota_and_records_ai_extraction_method(self):
        image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        with patch("pro_routes.check_quota", return_value=True) as quota, patch(
            "pro_routes.run_text",
            return_value="Texte visible : tableau électrique",
        ) as extract:
            response = self.client.post(
                "/api/pro/v1/documents",
                headers=self.headers(self.pro_id),
                data={
                    "fichier": (io.BytesIO(image_bytes), "photo.png"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["document"]["extraction_method"], "ai_vision")
        self.assertIn("tableau électrique", response.json["document"]["extracted_text"])
        quota.assert_called_once_with(self.pro_id)
        extract.assert_called_once()

    def test_context_query_can_use_only_the_artisans_saved_documents(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.add_all([
                ProDocument(
                    artisan_id=self.pro_id,
                    title="Devis cuisine",
                    filename="cuisine.txt",
                    mime_type="text/plain",
                    byte_size=40,
                    extraction_method="text",
                    extracted_text="Le devis comprend une pose de cuisine à 1200 euros.",
                ),
                AIQuoteAnalysis(
                    artisan_id=self.pro_id,
                    titre="Analyse du devis cuisine",
                    result_json='{"synthese":"Le devis inclut la pose et les fournitures."}',
                ),
                ProDocument(
                    artisan_id=self.other_pro_id,
                    title="Confidentiel",
                    filename="confidentiel.txt",
                    mime_type="text/plain",
                    byte_size=30,
                    extraction_method="text",
                    extracted_text="Donnée étrangère confidentielle.",
                ),
            ])
            db.session.commit()

        with patch("pro_routes.check_quota", return_value=True), patch(
            "pro_routes.run_json",
            side_effect=[
                {
                    "action": "context_query",
                    "reply": "Je consulte vos documents.",
                    "context_scopes": ["documents", "quotes"],
                },
                {
                    "reply": "Le devis comprend une pose de cuisine.",
                    "workspace_skill": "qualification",
                },
            ],
        ) as run_agent:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Que contient mon devis cuisine ?"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["context_used"], ["documents", "quotes"])
        context_prompt = run_agent.call_args_list[1].args[0]
        self.assertIn("Devis cuisine", context_prompt)
        self.assertIn("Analyse du devis cuisine", context_prompt)
        self.assertNotIn("Confidentiel", context_prompt)

    def test_ai_provider_usage_is_persisted_and_exposed_to_admin_without_cost_guessing(self):
        class FakeProvider:
            # L'agent central Pro est routé vers Cloudflare depuis la PR #10 :
            # _call_single(parts, want_json, "cloudflare") est le chemin réel.
            provider = "cloudflare"
            model = "test-model"

            def generate(self, _parts, _want_json):
                return ProviderResponse(
                    text='{"action":"respond","reply":"Réponse mesurée"}',
                    provider=self.provider,
                    model=self.model,
                    input_tokens=12,
                    output_tokens=7,
                    total_tokens=19,
                )

        with patch("ai_services.create_providers", return_value=[FakeProvider()]):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Test de télémétrie"},
            )
        self.assertEqual(response.status_code, 200)

        with patch("agent.ADMIN_SECRET", "test-admin-secret"):
            admin_response = self.client.get(
                "/api/admin/ai/usage",
                headers={"X-Admin-Secret": "test-admin-secret"},
            )

        self.assertEqual(admin_response.status_code, 200)
        usage = admin_response.json["providers"]["cloudflare"]
        self.assertEqual(usage["calls"], 1)
        self.assertEqual(usage["input_tokens"], 12)
        self.assertEqual(usage["output_tokens"], 7)
        self.assertEqual(usage["total_tokens"], 19)
        self.assertEqual(usage["usage_status"], "measured")
        self.assertIsNone(usage["cost_eur"])

    def test_admin_stripe_subscriptions_identifies_disabled_stripe(self):
        with patch.object(agent.stripe, "api_key", ""), patch(
            "agent.ADMIN_SECRET", "test-admin-secret"
        ):
            response = self.client.get(
                "/api/admin/stripe/subscriptions",
                headers={"X-Admin-Secret": "test-admin-secret"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["code"], "stripe_not_configured")

    def test_failed_ai_provider_calls_are_logged_without_invented_token_counts(self):
        class FailingProvider:
            provider = "gemini"
            model = "test-model"

            def generate(self, _parts, _want_json):
                raise RuntimeError("simulated provider outage")

        with patch("ai_services.create_providers", return_value=(FailingProvider(),)):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Test échec fournisseur"},
            )

        self.assertEqual(response.status_code, 503)
        with agent.app.app_context():
            event = AIUsageEvent.query.filter_by(artisan_id=self.pro_id).one()
            self.assertEqual(event.status, "failed")
            self.assertEqual(event.error_type, "RuntimeError")
            self.assertIsNone(event.total_tokens)

    def test_pro_chat_ne_replie_pas_sur_un_autre_fournisseur_quand_cloudflare_echoue(self):
        """Contrat Pro : fournisseur unique Cloudflare, aucun repli Gemini."""
        class FailingCloudflare:
            provider = "cloudflare"
            model = "test-model"

            def generate(self, _parts, _want_json):
                raise RuntimeError("simulated cloudflare outage")

        with patch("ai_services.create_providers", return_value=(FailingCloudflare(),)):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Test absence de repli Pro"},
            )
        self.assertEqual(response.status_code, 503)
        with agent.app.app_context():
            events = AIUsageEvent.query.filter_by(artisan_id=self.pro_id).all()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].provider, "cloudflare")
            self.assertEqual(events[0].status, "failed")

    def test_provider_chain_falls_back_from_invalid_output_and_records_attempts(self):
        """La chaîne par défaut (classique) replie sur le fournisseur suivant.

        L'agent Pro, lui, est contraint à Cloudflare sans repli (voir
        test_failed_ai_provider_calls_are_logged_without_invented_token_counts).
        """
        class InvalidResponseProvider:
            provider = "gemini"
            model = "first-model"

            def generate(self, _parts, _want_json):
                return ProviderResponse(
                    text="Not JSON",
                    provider=self.provider,
                    model=self.model,
                    input_tokens=2,
                    output_tokens=2,
                    total_tokens=4,
                )

        class FailingProvider:
            provider = "mistral"
            model = "second-model"

            def generate(self, _parts, _want_json):
                raise RuntimeError("simulated secondary outage")

        class SecondaryProvider:
            provider = "openai_compatible"
            model = "local-test-model"

            def generate(self, _parts, _want_json):
                return ProviderResponse(
                    text='{"action":"respond","reply":"Réponse de secours"}',
                    provider=self.provider,
                    model=self.model,
                    input_tokens=5,
                    output_tokens=6,
                    total_tokens=11,
                )

        with patch(
            "ai_services._get_providers",
            return_value=(
                InvalidResponseProvider(),
                FailingProvider(),
                SecondaryProvider(),
            ),
        ):
            result = agent.run_json("Vérifier le repli")

        self.assertEqual(result, {"action": "respond", "reply": "Réponse de secours"})
        with agent.app.app_context():
            events = (
                AIUsageEvent.query.filter_by(task="background")
                .order_by(AIUsageEvent.id)
                .all()
            )
            self.assertEqual(
                [(event.provider, event.status) for event in events],
                [
                    ("gemini", "failed"),
                    ("mistral", "failed"),
                    ("openai_compatible", "succeeded"),
                ],
            )
            self.assertEqual(events[0].error_type, "InvalidStructuredResponse")
            self.assertEqual(events[2].total_tokens, 11)

    def test_ai_usage_sink_records_calls_outside_http_requests(self):
        class FakeProvider:
            provider = "openai_compatible"
            model = "local-test-model"

            def generate(self, _parts, _want_json):
                return ProviderResponse(
                    text="Réponse hors requête",
                    provider=self.provider,
                    model=self.model,
                    input_tokens=2,
                    output_tokens=3,
                    total_tokens=5,
                )

        with patch("ai_services._get_providers", return_value=(FakeProvider(),)):
            result = agent.run_text("Traitement en arrière-plan")

        self.assertEqual(result, "Réponse hors requête")
        with agent.app.app_context():
            event = AIUsageEvent.query.filter_by(task="background").one()
            self.assertEqual(event.provider, "openai_compatible")
            self.assertEqual(event.total_tokens, 5)

    def test_synthesis_mode_combines_persisted_skill_results_without_replanning(self):
        with agent.app.app_context():
            db.session.add_all([
                ArtisanAISubscription(
                    artisan_id=self.pro_id,
                    module_id="qualification",
                    status="active",
                ),
                ArtisanAISubscription(
                    artisan_id=self.pro_id,
                    module_id="chantier",
                    status="active",
                ),
            ])
            db.session.commit()
        with agent.app.app_context():
            conversation = ProConversation(
                artisan_id=self.pro_id,
                title="Analyse combinée",
                messages_json="[]",
            )
            db.session.add(conversation)
            db.session.flush()
            task = ProAgentTask(
                artisan_id=self.pro_id,
                conversation_id=conversation.id,
                input_text="Analyser le devis et noter le chantier",
                skills_json=json.dumps([
                    {"id": "qualification", "operation": "analyze_quote"},
                    {"id": "chantier", "operation": "add_note"},
                ]),
            )
            db.session.add(task)
            db.session.commit()
            conversation_id = conversation.id
            task_id = task.id

        for skill_id, summary in (
            ("qualification", "Devis analysé."),
            ("chantier", "Note de chantier enregistrée."),
        ):
            saved = self.client.post(
                f"/api/pro/v1/conversations/{conversation_id}/results",
                headers=self.headers(self.pro_id),
                json={
                    "task_id": task_id,
                    "skill_id": skill_id,
                    "summary": summary,
                },
            )
            self.assertEqual(saved.status_code, 200)

        class FakeProvider:
            provider = "gemini"
            model = "test-model"

            def generate(self, _parts, want_json):
                self.want_json = want_json
                return ProviderResponse(
                    text="Faits rapportés : deux résultats. Prochaine étape : vérification humaine.",
                    provider=self.provider,
                    model=self.model,
                    input_tokens=8,
                    output_tokens=9,
                    total_tokens=17,
                )

        fake_provider = FakeProvider()
        with patch("ai_services.create_providers", return_value=(fake_provider,)), patch(
            "pro_routes.run_json",
            side_effect=AssertionError("synthesis must not call the planner"),
        ):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={
                    "message": "Synthétise les opérations réalisées.",
                    "conversation_id": conversation_id,
                    "mode": "synthesize_results",
                    "results": [
                        {
                            "skill_id": "qualification",
                            "summary": "Devis analysé.",
                            "task_id": task_id,
                        },
                        {
                            "skill_id": "chantier",
                            "summary": "Note de chantier enregistrée.",
                            "task_id": task_id,
                        },
                    ],
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["action"], "respond")
        self.assertNotIn("skills", response.json)
        self.assertEqual(fake_provider.want_json, False)
        self.assertIn("vérification humaine", response.json["reply"])
        with agent.app.app_context():
            event = AIUsageEvent.query.filter_by(artisan_id=self.pro_id).one()
            self.assertEqual(event.total_tokens, 17)
            conversation = db.session.get(ProConversation, conversation_id)
            self.assertIn(
                "Synthétise les opérations réalisées.",
                conversation.messages_json,
            )

        with patch("pro_routes.run_text") as run_text:
            forged = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={
                    "message": "Synthétise ces résultats.",
                    "conversation_id": conversation_id,
                    "mode": "synthesize_results",
                    "results": [
                        {
                            "skill_id": "qualification",
                            "summary": "Résumé altéré.",
                            "task_id": task_id,
                        },
                        {
                            "skill_id": "chantier",
                            "summary": "Note de chantier enregistrée.",
                            "task_id": task_id,
                        },
                    ],
                },
            )
        self.assertEqual(forged.status_code, 409)
        run_text.assert_not_called()

    def test_synthesis_mode_preserves_individual_skill_entitlements(self):
        with patch("pro_routes.run_text") as run_text:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={
                    "message": "Synthétise ces résultats.",
                    "mode": "synthesize_results",
                    "results": [
                        {"skill_id": "qualification", "summary": "Devis analysé."},
                        {"skill_id": "chantier", "summary": "Note enregistrée."},
                    ],
                },
            )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json["requires_subscription"])
        run_text.assert_not_called()

    def test_legacy_ai_routes_and_email_helper_use_the_provider_adapter(self):
        class FakeProvider:
            provider = "gemini"
            model = "test-model"

            def generate(self, _parts, _want_json):
                return ProviderResponse(
                    text="Réponse de test",
                    provider=self.provider,
                    model=self.model,
                    input_tokens=3,
                    output_tokens=4,
                    total_tokens=7,
                )

        lead_id = self.create_lead()
        with agent.app.app_context():
            lead = db.session.get(Lead, lead_id)
            lead.artisan_id = self.pro_id
            db.session.commit()

        with patch("ai_services._get_providers", return_value=(FakeProvider(),)):
            faq = self.client.post("/api/faq", json={"question": "Question de test"})
            qualification = self.client.post(
                "/api/client/request",
                json={"description": "Besoin de plomberie"},
            )
            quote = self.client.post(
                f"/api/leads/{lead_id}/generate-quote",
                headers=self.headers(self.pro_id),
            )
            with agent.app.test_request_context("/test/email"):
                email = agent.generate_json_email(
                    "Rédige un email de test",
                    "Sujet de secours",
                    "<p>Secours</p>",
                )
                self.assertEqual(len(agent.g.ai_usage_events), 1)

        self.assertEqual(faq.status_code, 200)
        self.assertEqual(faq.json["reponse"], "Réponse de test")
        self.assertEqual(qualification.status_code, 200)
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(quote.json["quote_draft"], "Réponse de test")
        self.assertEqual(
            email,
            {"subject": "Sujet de secours", "html": "Réponse de test"},
        )
        with agent.app.app_context():
            self.assertEqual(AIUsageEvent.query.count(), 3)

    def test_conversations_are_persistent_and_isolated_between_artisans(self):
        created = self.client.post(
            "/api/pro/v1/conversations",
            headers=self.headers(self.pro_id),
            json={},
        )
        self.assertEqual(created.status_code, 201)
        conversation_id = created.json["conversation"]["id"]
        with agent.app.app_context():
            row = db.session.get(ProConversation, conversation_id)
            row.messages_json = json.dumps([
                {"role": "user", "content": "Contexte déjà enregistré"},
                {"role": "assistant", "content": "Réponse précédente"},
            ])
            db.session.commit()

        message = "Poursuis " + "contexte " * 400
        with patch("pro_routes.run_json", return_value={
            "action": "respond",
            "reply": "Je reprends la conversation.",
        }) as run_agent:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={
                    "conversation_id": conversation_id,
                    "history": [{"role": "assistant", "content": "Historique falsifié du navigateur"}],
                    "message": message,
                },
            )

        self.assertEqual(response.status_code, 200)
        prompt = run_agent.call_args.args[0]
        self.assertIn("Contexte déjà enregistré", prompt)
        self.assertNotIn("Historique falsifié du navigateur", prompt)
        self.assertEqual(response.json["conversation_id"], conversation_id)

        resumed = self.client.get(
            f"/api/pro/v1/conversations/{conversation_id}",
            headers=self.headers(self.pro_id),
        )
        foreign = self.client.get(
            f"/api/pro/v1/conversations/{conversation_id}",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(len(resumed.json["conversation"]["messages"]), 4)
        self.assertEqual(resumed.json["conversation"]["messages"][2]["content"], message.strip())
        self.assertEqual(foreign.status_code, 404)

    def test_skill_results_are_marked_unverified_in_persistent_history(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.commit()
        created = self.client.post(
            "/api/pro/v1/conversations",
            headers=self.headers(self.pro_id),
            json={},
        )
        conversation_id = created.json["conversation"]["id"]

        saved = self.client.post(
            f"/api/pro/v1/conversations/{conversation_id}/results",
            headers=self.headers(self.pro_id),
            json={"skill_id": "qualification", "summary": "Devis analysé"},
        )
        denied = self.client.post(
            f"/api/pro/v1/conversations/{conversation_id}/results",
            headers=self.headers(self.other_pro_id),
            json={"skill_id": "qualification", "summary": "Résultat privé"},
        )

        self.assertEqual(saved.status_code, 200)
        self.assertIn("non vérifié par l'agent", saved.json["conversation"]["messages"][0]["content"])
        self.assertEqual(denied.status_code, 404)

    def test_chat_returns_ordered_multi_skill_plan_without_granting_rights(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.commit()

        with patch("pro_routes.run_json", return_value={
            "action": "skills",
            "reply": "Analyser puis comparer",
            "skills": [
                {"id": "qualification", "operation": "analyze_quote"},
                {"id": "travaux_sup", "operation": "compare_scope"},
            ],
        }):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Analyse ce devis et compare les travaux réalisés"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [skill["id"] for skill in response.json["skills"]],
            ["qualification", "travaux_sup"],
        )
        self.assertTrue(response.json["skills"][0]["available"])
        self.assertFalse(response.json["skills"][1]["available"])
        task = response.json["task"]
        self.assertEqual(task["status"], "planned")
        self.assertEqual(task["input_text"], "Analyse ce devis et compare les travaux réalisés")
        conversation_id = task["conversation_id"]
        tasks = self.client.get(
            f"/api/pro/v1/tasks?conversation_id={conversation_id}",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(tasks.status_code, 200)
        self.assertEqual(len(tasks.json["tasks"]), 1)
        self.assertFalse(tasks.json["tasks"][0]["skills"][1]["available"])

        saved = self.client.post(
            f"/api/pro/v1/conversations/{conversation_id}/results",
            headers=self.headers(self.pro_id),
            json={
                "task_id": task["id"],
                "skill_id": "qualification",
                "summary": "Devis analysé et enregistré.",
            },
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json["task"]["status"], "in_progress")
        self.assertEqual(
            saved.json["task"]["results"][0]["summary"],
            "Devis analysé et enregistré.",
        )
        self.assertEqual(saved.json["task"]["results"][0]["task_id"], task["id"])
        resumed_tasks = self.client.get(
            f"/api/pro/v1/tasks?conversation_id={conversation_id}",
            headers=self.headers(self.pro_id),
        )
        foreign_tasks = self.client.get(
            f"/api/pro/v1/tasks?conversation_id={conversation_id}",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(resumed_tasks.status_code, 200)
        self.assertEqual(resumed_tasks.json["tasks"][0]["results"][0]["task_id"], task["id"])
        self.assertEqual(foreign_tasks.status_code, 404)

    def test_multi_skill_plan_reuses_saved_quote_in_following_module(self):
        with agent.app.app_context():
            db.session.add_all([
                ArtisanAISubscription(
                    artisan_id=self.pro_id,
                    module_id="qualification",
                    status="active",
                ),
                ArtisanAISubscription(
                    artisan_id=self.pro_id,
                    module_id="travaux_sup",
                    status="active",
                ),
                ArtisanAISubscription(
                    artisan_id=self.other_pro_id,
                    module_id="travaux_sup",
                    status="active",
                ),
            ])
            db.session.commit()

        with patch("pro_routes.run_json", return_value={
            "action": "skills",
            "reply": "Analyser le devis puis comparer les travaux.",
            "skills": [
                {"id": "qualification", "operation": "analyze_quote"},
                {"id": "travaux_sup", "operation": "compare_scope"},
            ],
        }):
            planned = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Analyse ce devis et compare le constat de chantier."},
            )

        self.assertEqual(planned.status_code, 200)
        task = planned.json["task"]
        self.assertTrue(all(skill["available"] for skill in planned.json["skills"]))

        with patch("ai_module_routes.check_quota", return_value=True), patch(
            "ai_module_routes.run_json",
            return_value={
                "synthese": "Devis de plomberie analysé.",
                "type_travaux": "plomberie",
                "postes": [],
            },
        ):
            quote = self.client.post(
                "/api/ai/qualification/analyze",
                headers=self.headers(self.pro_id),
                data={"titre": "Devis test", "texte": "Remplacement d'un robinet"},
            )

        self.assertEqual(quote.status_code, 201)
        quote_id = quote.json["analysis"]["id"]
        sources = self.client.get(
            "/api/ai/travaux_sup/sources",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(sources.status_code, 200)
        self.assertEqual(sources.json["analyses"][0]["id"], quote_id)
        foreign_quote = self.client.post(
            "/api/ai/travaux_sup/analyze",
            headers=self.headers(self.other_pro_id),
            json={
                "quote_analysis_id": quote_id,
                "constat_text": "Lecture d'une analyse qui appartient à un autre artisan.",
            },
        )
        self.assertEqual(foreign_quote.status_code, 404)

        with patch("ai_module_routes.check_quota", return_value=True), patch(
            "ai_module_routes.run_json",
            return_value={
                "resume": "Le constat comprend une prestation à vérifier.",
                "elements": [],
            },
        ):
            comparison = self.client.post(
                "/api/ai/travaux_sup/analyze",
                headers=self.headers(self.pro_id),
                json={
                    "quote_analysis_id": quote_id,
                    "constat_text": "Une prestation supplémentaire est visible.",
                },
            )

        self.assertEqual(comparison.status_code, 201)
        self.assertEqual(
            comparison.json["analysis"]["devis_text"],
            "Remplacement d'un robinet",
        )
        saved = self.client.post(
            f"/api/pro/v1/conversations/{task['conversation_id']}/results",
            headers=self.headers(self.pro_id),
            json={
                "task_id": task["id"],
                "skill_id": "qualification",
                "summary": "Devis analysé et sauvegardé.",
            },
        )
        self.assertEqual(saved.status_code, 200)
        saved = self.client.post(
            f"/api/pro/v1/conversations/{task['conversation_id']}/results",
            headers=self.headers(self.pro_id),
            json={
                "task_id": task["id"],
                "skill_id": "travaux_sup",
                "summary": "Comparaison enregistrée.",
            },
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json["task"]["status"], "completed")

    def test_planned_task_can_be_edited_until_first_result_and_is_owner_scoped(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.commit()
        with patch("pro_routes.run_json", return_value={
            "action": "skill",
            "reply": "J'ai préparé l'analyse de devis.",
            "skill_id": "qualification",
            "operation": "analyze_quote",
        }):
            planned = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Analyse le devis du chantier"},
            )
        self.assertEqual(planned.status_code, 200)
        task = planned.json["task"]

        updated = self.client.put(
            f"/api/pro/v1/tasks/{task['id']}",
            headers=self.headers(self.pro_id),
            json={"input_text": "Analyse le devis du chantier de Lyon"},
        )
        foreign = self.client.put(
            f"/api/pro/v1/tasks/{task['id']}",
            headers=self.headers(self.other_pro_id),
            json={"input_text": "Tâche d'un autre artisan"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["task"]["input_text"], "Analyse le devis du chantier de Lyon")
        self.assertEqual(updated.json["task"]["skills"], task["skills"])
        self.assertEqual(foreign.status_code, 404)

        saved = self.client.post(
            f"/api/pro/v1/conversations/{task['conversation_id']}/results",
            headers=self.headers(self.pro_id),
            json={
                "task_id": task["id"],
                "skill_id": "qualification",
                "summary": "Analyse sauvegardée.",
            },
        )
        locked = self.client.put(
            f"/api/pro/v1/tasks/{task['id']}",
            headers=self.headers(self.pro_id),
            json={"input_text": "Ne pas écraser le résultat enregistré"},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(locked.status_code, 409)

    def test_chat_reads_only_owned_context_with_the_matching_module_entitlement(self):
        with agent.app.app_context():
            db.session.add(ArtisanAISubscription(
                artisan_id=self.pro_id,
                module_id="qualification",
                status="active",
            ))
            db.session.add_all([
                AIQuoteAnalysis(
                    artisan_id=self.pro_id,
                    titre="Devis salle de bains",
                    result_json='{"synthese":"Le devis prévoit une rénovation complète.","total_ht":1200}',
                ),
                AIQuoteAnalysis(
                    artisan_id=self.other_pro_id,
                    titre="Donnée étrangère confidentielle",
                    result_json='{"synthese":"Ne doit jamais être partagée."}',
                ),
            ])
            db.session.commit()

        with patch("pro_routes.check_quota", return_value=True), patch(
            "pro_routes.run_json",
            side_effect=[
                {
                    "action": "context_query",
                    "reply": "Analyse des devis enregistrés",
                    "context_scopes": ["quotes"],
                },
                {
                    "reply": "Le devis salle de bains prévoit une rénovation complète.",
                    "workspace_skill": "qualification",
                },
            ],
        ) as run_agent:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Que prévoit le dernier devis que j'ai analysé ?"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["context_used"], ["quotes"])
        self.assertEqual(response.json["workspace"]["id"], "qualification")
        self.assertIn("Devis salle de bains", run_agent.call_args_list[1].args[0])
        self.assertNotIn(
            "Donnée étrangère confidentielle",
            run_agent.call_args_list[1].args[0],
        )

    def test_chat_does_not_read_context_without_the_module_entitlement(self):
        with agent.app.app_context():
            db.session.add(AIQuoteAnalysis(
                artisan_id=self.pro_id,
                titre="Devis privé",
                result_json='{"synthese":"Contenu protégé."}',
            ))
            db.session.commit()

        with patch("pro_routes.check_quota", return_value=True), patch(
            "pro_routes.run_json",
            return_value={
                "action": "context_query",
                "reply": "Consultez les devis",
                "context_scopes": ["quotes"],
            },
        ) as run_agent:
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Résume mes devis"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["context_used"], [])
        self.assertEqual(response.json["context_unavailable"], ["quotes"])
        self.assertEqual(run_agent.call_count, 1)

    def test_chat_rejects_unknown_context_scopes(self):
        with patch("pro_routes.run_json", return_value={
            "action": "context_query",
            "reply": "Recherche",
            "context_scopes": ["contacts"],
        }):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Retrouve les informations de mes contacts"},
            )

        self.assertEqual(response.status_code, 502)
        self.assertIn("Périmètre de contexte invalide", response.json["error"])

    def test_chat_rejects_unlisted_skill_operation(self):
        with patch("pro_routes.run_json", return_value={
            "action": "skill",
            "reply": "Envoyer une relance",
            "skill_id": "coordination",
            "operation": "send_message",
        }):
            response = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Envoie une relance au client"},
            )

        self.assertEqual(response.status_code, 502)

    def test_pro_dashboard_aggregates_real_artisan_data_and_deterministic_alerts(self):
        with agent.app.app_context():
            site = AIChantier(
                artisan_id=self.pro_id,
                nom="Rénovation Toiture Lyon",
                statut="en_cours",
                budget_achats_cents=100_000,
                prix_vente_ht_cents=300_000,
            )
            db.session.add(site)
            db.session.flush()
            db.session.add(AIInvoice(
                artisan_id=self.pro_id,
                chantier_id=site.id,
                fournisseur="Point P",
                total_ht_cents=120_000,
                total_ttc_cents=144_000,
            ))
            db.session.add(AIFollowUp(
                artisan_id=self.pro_id,
                contact_nom="Mme Martin",
                sujet="Relance devis toiture",
                due_date=agent.datetime.strptime("2020-01-10", "%Y-%m-%d").date(),
                statut="a_faire",
            ))
            db.session.add(AIExtraWork(
                artisan_id=self.pro_id,
                titre="Reprise charpente",
                devis_text="Devis initial",
                constat_text="Poutre abîmée",
                result_json="{}",
            ))
            db.session.commit()

        response = self.client.get(
            "/api/pro/v1/dashboard",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(response.status_code, 200)
        data = response.json
        self.assertEqual(data["overview"]["active_sites"], 1)
        self.assertEqual(data["overview"]["invoices_count"], 1)
        self.assertEqual(data["overview"]["followups_todo"], 1)
        self.assertEqual(data["overview"]["extra_works_count"], 1)
        alert_kinds = {a["kind"] for a in data["alerts"]}
        self.assertIn("budget", alert_kinds)
        self.assertIn("followup", alert_kinds)
        self.assertIn("extra_work", alert_kinds)

        other_resp = self.client.get(
            "/api/pro/v1/dashboard",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(other_resp.status_code, 200)
        self.assertEqual(other_resp.json["overview"]["active_sites"], 0)
        self.assertEqual(other_resp.json["alerts"], [])

    def test_pro_tasks_crud_human_validation_and_completion_guard(self):
        created = self.client.post(
            "/api/pro/v1/tasks",
            headers=self.headers(self.pro_id),
            json={
                "title": "Analyser devis cuisine",
                "input_text": "Vérifier les postes et quantités du devis cuisine.",
                "priority": "high",
                "due_date": "2026-12-20",
                "status": "pending_validation",
                "skills": [{"id": "qualification", "operation": "analyze_quote"}],
            },
        )
        self.assertEqual(created.status_code, 201)
        task_id = created.json["task"]["id"]
        self.assertEqual(created.json["task"]["priority"], "high")
        self.assertEqual(created.json["task"]["status"], "pending_validation")

        # Liste globale sans conversation_id + filtre
        listed = self.client.get(
            "/api/pro/v1/tasks?status=pending_validation",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json["tasks"]), 1)

        # Isolation autre artisan
        other_list = self.client.get(
            "/api/pro/v1/tasks",
            headers=self.headers(self.other_pro_id),
        )
        self.assertEqual(len(other_list.json["tasks"]), 0)

        # Impossible de passer à completed sans exécution des skills
        blocked_complete = self.client.put(
            f"/api/pro/v1/tasks/{task_id}",
            headers=self.headers(self.pro_id),
            json={"status": "completed", "validated": True},
        )
        self.assertEqual(blocked_complete.status_code, 409)

        # Impossible de valider pending_validation -> planned sans validated=True
        blocked_val = self.client.put(
            f"/api/pro/v1/tasks/{task_id}",
            headers=self.headers(self.pro_id),
            json={"status": "planned"},
        )
        self.assertEqual(blocked_val.status_code, 409)

        # Validation explicite acceptée
        validated = self.client.put(
            f"/api/pro/v1/tasks/{task_id}",
            headers=self.headers(self.pro_id),
            json={"status": "planned", "validated": True, "priority": "urgent"},
        )
        self.assertEqual(validated.status_code, 200)
        self.assertEqual(validated.json["task"]["status"], "planned")
        self.assertEqual(validated.json["task"]["priority"], "urgent")
        self.assertGreaterEqual(len(validated.json["task"]["history"]), 2)

        # Suppression
        deleted = self.client.delete(
            f"/api/pro/v1/tasks/{task_id}",
            headers=self.headers(self.pro_id),
        )
        self.assertEqual(deleted.status_code, 200)

    def test_observer_autonomy_blocks_skill_planning_and_allows_attached_document_context(self):
        with agent.app.app_context():
            doc = ProDocument(
                artisan_id=self.pro_id,
                title="Devis PDF client",
                filename="devis.txt",
                mime_type="text/plain",
                byte_size=30,
                extraction_method="text",
                extracted_text="Poste 1 : Peinture 50 m2 à 30 EUR",
            )
            other_doc = ProDocument(
                artisan_id=self.other_pro_id,
                title="Secret autre artisan",
                filename="secret.txt",
                mime_type="text/plain",
                byte_size=20,
                extraction_method="text",
                extracted_text="Confidentiel",
            )
            db.session.add_all([doc, other_doc])
            db.session.commit()
            doc_id = doc.id
            other_doc_id = other_doc.id

        self.client.put(
            "/api/pro/v1/settings",
            headers=self.headers(self.pro_id),
            json={"autonomy_level": "observer", "sector": "btp"},
        )

        # Rejet d'un document appartenant à un autre artisan
        forbidden_doc = self.client.post(
            "/api/pro/v1/chat",
            headers=self.headers(self.pro_id),
            json={"message": "Analyse ce document", "document_ids": [other_doc_id]},
        )
        self.assertEqual(forbidden_doc.status_code, 404)

        # En mode observer, une tentative de planification skill est convertie en recommandation
        with patch("pro_routes.run_json", return_value={
            "action": "skill",
            "reply": "Je recommande d'analyser le devis.",
            "skill_id": "qualification",
            "operation": "analyze_quote",
        }) as planner:
            res = self.client.post(
                "/api/pro/v1/chat",
                headers=self.headers(self.pro_id),
                json={"message": "Peux-tu analyser ce devis ?", "document_ids": [doc_id]},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json["action"], "respond")
        self.assertNotIn("task", res.json)
        self.assertIn("Mode Observer", res.json["recommendations"][0])
        self.assertIn("Peinture 50 m2", planner.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
