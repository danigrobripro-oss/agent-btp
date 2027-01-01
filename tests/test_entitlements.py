"""Lot C : registre central des abonnements et des droits.

Couvre le catalogue des offres, le report des jours Laz, l'expiration Pro,
l'unicité des entitlements Pro, la limite de membres, l'API interne
écosystème et le catalogue public.
"""

import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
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
os.environ["STRIPE_SECRET_KEY"] = "sk_test_entitlements_mock"
os.environ["AI_PROVIDER"] = "gemini"

import agent
import entitlements
from database import Artisan, db
from ecosystem_models import SubscriptionTeam, TeamInvitation, TeamMembership
from pro_models import (
    MarketplaceSearchPreference,
    ProAgentSettings,
    ProAgentTask,
    ProConversation,
    ProDocument,
    ProSubscription,
)
from entitlements import (
    Entitlement,
    PlanDefinition,
    SubscriptionEvent,
    can_add_member,
    catalogue_definitions,
    compute_deferred_laz_days,
    compute_deferred_until,
    compute_effective_rights,
    ensure_catalogue_seeded,
    get_effective_rights,
    resolve_stripe_price_id,
    upsert_laz_entitlement,
    upsert_pro_entitlement,
)


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class EntitlementRegistryTests(unittest.TestCase):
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
            TeamInvitation.query.delete()
            TeamMembership.query.delete()
            SubscriptionTeam.query.delete()
            Entitlement.query.delete()
            SubscriptionEvent.query.delete()
            ProSubscription.query.delete()
            ProAgentSettings.query.delete()
            ProAgentTask.query.delete()
            ProConversation.query.delete()
            ProDocument.query.delete()
            MarketplaceSearchPreference.query.delete()
            Artisan.query.delete()
            db.session.commit()

    # ─── Helpers ──────────────────────────────────────────────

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

    def add_pro_subscription(self, artisan_id, status="active"):
        with agent.app.app_context():
            subscription = ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id=f"cs_{uuid.uuid4().hex}",
                stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
                status=status,
                plan_code="pro_independant",
            )
            db.session.add(subscription)
            db.session.commit()
            return subscription.id

    def add_entitlement(self, artisan_id, right, status="active", plan_source=None,
                        period_start=None, period_end=None, deferred_until=None):
        with agent.app.app_context():
            entitlement = Entitlement(
                artisan_id=artisan_id,
                right=right,
                status=status,
                plan_source=plan_source,
                current_period_start=period_start,
                current_period_end=period_end,
                deferred_until=deferred_until,
            )
            db.session.add(entitlement)
            db.session.commit()
            return entitlement.id

    def post_stripe_webhook(self, event):
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test"}), patch(
            "agent.stripe.Webhook.construct_event", return_value=event
        ):
            return self.client.post(
                "/api/webhook/stripe",
                data=b"synthetic webhook",
                headers={"Stripe-Signature": "synthetic-signature"},
            )

    # ─── a) Catalogue des offres ──────────────────────────────

    def test_catalogue_contains_the_offers_with_exact_pro_prices(self):
        with agent.app.app_context():
            ensure_catalogue_seeded()
            plans = {plan.code: plan for plan in PlanDefinition.query.all()}

        for code in (
            "marketplace", "laz_solo", "laz_equipe", "pro_independant", "pro_equipe"
        ):
            self.assertIn(code, plans)

        self.assertEqual(plans["pro_independant"].price_cents, 1999)
        self.assertEqual(plans["pro_independant"].max_users, 1)
        self.assertTrue(plans["pro_independant"].includes_laz)
        self.assertTrue(plans["pro_independant"].includes_pro)
        self.assertFalse(plans["pro_independant"].active_for_sale)

        self.assertEqual(plans["pro_equipe"].price_cents, 4999)
        self.assertEqual(plans["pro_equipe"].max_users, 10)
        self.assertTrue(plans["pro_equipe"].includes_laz)
        self.assertTrue(plans["pro_equipe"].includes_pro)
        self.assertFalse(plans["pro_equipe"].active_for_sale)

        # Les offres Laz n'ont pas de prix fixe et ne sont pas vendables.
        for code in ("laz_solo", "laz_equipe", "marketplace"):
            self.assertIsNone(plans[code].price_cents)
            self.assertFalse(plans[code].active_for_sale)

        # Catalogue pur coherent avec la table.
        pure = {definition["code"]: definition for definition in catalogue_definitions()}
        self.assertEqual(pure["pro_independant"]["price_cents"], 1999)
        self.assertEqual(pure["pro_equipe"]["price_cents"], 4999)
        self.assertIsNone(pure["laz_solo"]["price_cents"])
        self.assertFalse(pure["laz_equipe"]["active_for_sale"])

    def test_public_catalogue_exposes_laz_without_invented_price(self):
        response = self.client.get("/api/public/v1/plans")
        self.assertEqual(response.status_code, 200)
        plans = {plan["code"]: plan for plan in response.json["plans"]}

        self.assertIsNone(plans["laz_solo"]["price_cents"])
        self.assertFalse(plans["laz_solo"]["active_for_sale"])
        self.assertIsNone(plans["laz_equipe"]["price_cents"])
        self.assertFalse(plans["laz_equipe"]["active_for_sale"])
        self.assertIsNone(plans["pro_independant"]["price_cents"])
        self.assertIsNone(plans["pro_equipe"]["price_cents"])
        # Aucun price ID Stripe n'est expose publiquement.
        for plan in response.json["plans"]:
            self.assertNotIn("stripe_price_id", plan)

    def test_public_catalogue_hides_amount_until_offer_is_approved(self):
        with patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_indep",
        }):
            response = self.client.get("/api/public/v1/plans")

        self.assertEqual(response.status_code, 200)
        plans = {plan["code"]: plan for plan in response.json["plans"]}
        self.assertTrue(plans["pro_independant"]["active_for_sale"])
        self.assertEqual(plans["pro_independant"]["price_cents"], 1999)
        self.assertFalse(plans["pro_equipe"]["active_for_sale"])
        self.assertIsNone(plans["pro_equipe"]["price_cents"])

    def test_laz_offers_cannot_be_subscribed_409(self):
        artisan_id = self.create_artisan()
        with agent.app.app_context(), patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_LAZ_SOLO": "price_lazsolo",
            "STRIPE_PRICE_LAZ_EQUIPE": "price_lazteam",
        }):
            ensure_catalogue_seeded()
            laz_plans = {
                plan.code: plan.active_for_sale
                for plan in PlanDefinition.query.all()
                if plan.code.startswith("laz_")
            }
        self.assertFalse(any(laz_plans.values()))
        for plan_code in ("laz_solo", "laz_equipe", "marketplace"):
            response = self.client.post(
                "/api/pro/v1/checkout",
                headers=self.headers(artisan_id),
                json={"plan": plan_code},
            )
            self.assertEqual(response.status_code, 409, plan_code)
            self.assertFalse(response.json["active_for_sale"])

    def test_checkout_rejects_unknown_plan_400(self):
        artisan_id = self.create_artisan()
        response = self.client.post(
            "/api/pro/v1/checkout",
            headers=self.headers(artisan_id),
            json={"plan": "offre_inconnue"},
        )
        self.assertEqual(response.status_code, 400)

    def test_checkout_uses_plan_specific_price_env(self):
        artisan_id = self.create_artisan()
        checkout = SimpleNamespace(
            id="cs_equipe_test",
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
            return_value={
                "active": True,
                "unit_amount": 4999,
                "currency": "eur",
                "recurring": {"interval": "month", "interval_count": 1},
            },
        ), patch("agent.stripe.checkout.Session.create", return_value=checkout) as create:
            response = self.client.post(
                "/api/pro/v1/checkout",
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
                stripe_checkout_session_id="cs_equipe_test"
            ).one()
            self.assertEqual(subscription.plan_code, "pro_equipe")

    def test_sale_requires_feature_gate_and_plan_specific_price_id(self):
        with agent.app.app_context(), patch.dict(os.environ, {
            "BILLING_CHECKOUT_ENABLED": "true",
            "STRIPE_PRICE_PRO_INDEPENDANT": "price_indep",
            "STRIPE_PRICE_PRO_EQUIPE": "",
        }):
            ensure_catalogue_seeded()
            plans = {
                plan.code: plan.active_for_sale
                for plan in PlanDefinition.query.all()
            }

        self.assertTrue(plans["pro_independant"])
        self.assertFalse(plans["pro_equipe"])
        self.assertFalse(plans["laz_solo"])
        self.assertFalse(plans["laz_equipe"])

    def test_resolve_stripe_price_id_requires_exact_plan_variable(self):
        with agent.app.app_context():
            with patch.dict(os.environ, {
                "BILLING_CHECKOUT_ENABLED": "true",
                "STRIPE_PRICE_PRO_INDEPENDANT": "price_indep",
                "STRIPE_PRICE_BATISWIFT_PRO": "price_legacy",
            }):
                self.assertEqual(resolve_stripe_price_id("pro_independant"), "price_indep")
                self.assertIsNone(resolve_stripe_price_id("pro_equipe"))
            with patch.dict(os.environ, {
                "STRIPE_PRICE_BATISWIFT_PRO": "price_legacy",
                "STRIPE_PRICE_LAZ_SOLO": "prices/price_candidate",
            }):
                self.assertIsNone(resolve_stripe_price_id("pro_independant"))
                self.assertIsNone(resolve_stripe_price_id("laz_solo"))
            # Les IDs Laz ne sont acceptés que sous forme littérale et
            # spécifique à l'offre ; sans prix mensuel confirmé, elles restent fermées.
            with patch.dict(os.environ, {
                "STRIPE_PRICE_LAZ_SOLO": "price_lazsolo",
                "STRIPE_PRICE_LAZ_EQUIPE": "price_lazteam",
            }):
                self.assertEqual(resolve_stripe_price_id("laz_solo"), "price_lazsolo")
                self.assertEqual(resolve_stripe_price_id("laz_equipe"), "price_lazteam")
                self.assertIsNone(resolve_stripe_price_id("marketplace"))

    def test_laz_subscription_derives_laz_without_pro_entitlement(self):
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            db.session.add(ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id=f"cs_{uuid.uuid4().hex}",
                stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
                status="active",
                plan_code="laz_solo",
            ))
            db.session.commit()

            rights = get_effective_rights(artisan_id)
            laz = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="laz", status="active"
            ).one()
            pro_count = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro", status="active"
            ).count()

        self.assertTrue(rights["laz_active"])
        self.assertFalse(rights["pro_active"])
        self.assertEqual(rights["plan"], "laz_solo")
        self.assertEqual(laz.plan_source, "laz_solo")
        self.assertEqual(pro_count, 0)

    def test_laz_entitlement_upsert_is_single_and_computes_laz_rights(self):
        artisan_id = self.create_artisan()
        period_end = _utcnow() + timedelta(days=30)
        with agent.app.app_context():
            first = upsert_laz_entitlement(
                artisan_id,
                status="active",
                plan_code="laz_solo",
                period_end=period_end,
                stripe_subscription_id="sub_laz_test",
            )
            duplicate = Entitlement(
                artisan_id=artisan_id,
                right="laz",
                status="active",
                plan_source="laz_equipe",
            )
            db.session.add(duplicate)
            db.session.commit()
            upsert_laz_entitlement(
                artisan_id,
                status="active",
                plan_code="laz_solo",
                period_end=period_end,
                stripe_subscription_id="sub_laz_test",
            )
            db.session.commit()
            laz_rows = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="laz", status="active"
            ).all()
            rights = get_effective_rights(artisan_id)

        self.assertEqual(len(laz_rows), 1)
        self.assertEqual(first.id, laz_rows[0].id)
        self.assertTrue(rights["laz_active"])
        self.assertFalse(rights["pro_active"])
        self.assertEqual(rights["plan"], "laz_solo")

    # ─── c) Report des jours Laz non utilises ─────────────────

    def test_compute_deferred_laz_days_pure(self):
        pro_start = _utcnow()
        laz_end = pro_start + timedelta(days=15)
        self.assertEqual(compute_deferred_laz_days(laz_end, pro_start), 15)
        # Déjà consommé ou dates manquantes : rien à reporter.
        self.assertEqual(
            compute_deferred_laz_days(pro_start - timedelta(days=1), pro_start), 0
        )
        self.assertEqual(compute_deferred_laz_days(None, pro_start), 0)
        self.assertEqual(compute_deferred_laz_days(laz_end, None), 0)

        pro_end = pro_start + timedelta(days=30)
        self.assertEqual(
            compute_deferred_until(laz_end, pro_start, pro_end),
            pro_end + timedelta(days=15),
        )
        self.assertIsNone(
            compute_deferred_until(pro_start - timedelta(days=1), pro_start, pro_end)
        )

    def test_pro_start_defers_remaining_laz_days_with_trace(self):
        """Scénario obligatoire : 15 jours Laz restants + 30 jours Pro →
        le droit Laz reprend 15 jours après la fin Pro, tracé dans
        SubscriptionEvent. Pas de remboursement ni prorata."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        pro_start = now
        pro_end = now + timedelta(days=30)
        laz_end = now + timedelta(days=15)
        laz_id = self.add_entitlement(
            artisan_id, "laz", plan_source="laz_solo",
            period_start=now - timedelta(days=15), period_end=laz_end,
        )

        with agent.app.app_context():
            upsert_pro_entitlement(
                artisan_id,
                status="active",
                plan_code="pro_independant",
                period_start=pro_start,
                period_end=pro_end,
                commit=True,
            )
            laz = db.session.get(Entitlement, laz_id)
            self.assertEqual(laz.deferred_until, pro_end + timedelta(days=15))
            events = SubscriptionEvent.query.filter_by(
                artisan_id=artisan_id, event_type="laz_deferred"
            ).all()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].details()["remaining_days"], 15)
            self.assertEqual(
                events[0].details()["deferred_until"],
                (pro_end + timedelta(days=15)).isoformat(),
            )
            self.assertEqual(
                SubscriptionEvent.query.filter_by(
                    artisan_id=artisan_id, event_type="pro_started"
                ).count(), 1,
            )

    def test_renewal_updates_periods_without_double_entitlement(self):
        """Renouvellement : les périodes sont mises à jour depuis les objets
        Stripe, sans double entitlement Pro actif, et le report Laz suit."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        laz_id = self.add_entitlement(
            artisan_id, "laz", plan_source="laz_solo",
            period_end=now + timedelta(days=15),
        )
        with agent.app.app_context():
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_independant",
                period_start=now, period_end=now + timedelta(days=30), commit=True,
            )
            # Renouvellement : nouvelle période Pro 30 → 60 jours.
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_independant",
                period_start=now + timedelta(days=30),
                period_end=now + timedelta(days=60), commit=True,
            )
            pro_entitlements = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro"
            ).all()
            self.assertEqual(len(pro_entitlements), 1)
            self.assertEqual(
                pro_entitlements[0].current_period_end, now + timedelta(days=60)
            )
            laz = db.session.get(Entitlement, laz_id)
            # Les 15 jours payés sont préservés : reprise 15 j après la nouvelle fin Pro.
            self.assertEqual(laz.deferred_until, now + timedelta(days=75))

    # ─── b) Expiration Pro et droits dérivés ──────────────────

    def test_require_pro_agent_gate_statuses(self):
        artisan_id = self.create_artisan()
        # Sans entitlement : 403.
        response = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(response.status_code, 403)

        now = _utcnow()
        # Entitlement actif non expiré : autorisé.
        self.add_entitlement(
            artisan_id, "pro", plan_source="pro_independant",
            period_start=now - timedelta(days=1), period_end=now + timedelta(days=30),
        )
        response = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(response.status_code, 200)

    def test_pro_expiration_refuses_ai_but_keeps_deferred_laz_and_data(self):
        """Expiration Pro à la date courante : les droits IA sont refusés,
        le droit Laz reporté reste valide, AUCUNE donnée n'est supprimée."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        subscription_id = self.add_pro_subscription(artisan_id, status="active")
        pro_id = self.add_entitlement(
            artisan_id, "pro", plan_source="pro_independant",
            period_start=now - timedelta(days=60),
            period_end=now - timedelta(days=1),  # expiré
        )
        deferred_until = now + timedelta(days=15)
        self.add_entitlement(
            artisan_id, "laz", plan_source="laz_solo",
            period_end=now - timedelta(days=30), deferred_until=deferred_until,
        )

        # require_pro_agent refuse (droit Pro expiré à la date courante).
        response = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(response.status_code, 403)

        # L'API interne expose les droits effectifs : Pro inactif, Laz reporté valide.
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            internal = self.client.get(
                f"/api/internal/v1/entitlements?artisan_id={artisan_id}",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(internal.status_code, 200)
        self.assertFalse(internal.json["pro_active"])
        self.assertTrue(internal.json["laz_active"])
        self.assertEqual(
            internal.json["laz_deferred_until"], deferred_until.isoformat()
        )

        # Aucune donnée n'est supprimée.
        with agent.app.app_context():
            self.assertIsNotNone(db.session.get(Artisan, artisan_id))
            self.assertIsNotNone(db.session.get(ProSubscription, subscription_id))
            self.assertIsNotNone(db.session.get(Entitlement, pro_id))

    def test_pro_includes_laz_rights(self):
        """Pro inclut Laz : un droit Pro actif dérive laz_active."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_entitlement(
            artisan_id, "pro", plan_source="pro_equipe",
            period_start=now - timedelta(days=1), period_end=now + timedelta(days=30),
        )
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            internal = self.client.get(
                f"/api/internal/v1/entitlements?artisan_id={artisan_id}",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(internal.status_code, 200)
        self.assertTrue(internal.json["pro_active"])
        self.assertTrue(internal.json["laz_active"])
        self.assertEqual(internal.json["plan"], "pro_equipe")
        self.assertEqual(internal.json["max_users"], 10)

    def test_derivation_pro_subscription_only(self):
        """Derivation a la lecture UNIQUEMENT depuis ProSubscription actif
        (systeme central). Les champs legacy Artisan (plan='pro' +
        subscription_active=True) ne derivent RIEN : aucun entitlement, acces
        refuse (403) — le registre central est l'unique reference."""
        artisan_id = self.create_artisan()
        self.add_pro_subscription(artisan_id, status="active")

        status = self.client.get(
            "/api/pro/v1/status", headers=self.headers(artisan_id)
        )
        self.assertTrue(status.json["access"])
        with agent.app.app_context():
            entitlements = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro"
            ).all()
            self.assertEqual(len(entitlements), 1)
            self.assertEqual(entitlements[0].status, "active")
            self.assertNotEqual(entitlements[0].plan_source, "legacy_pro")
            self.assertEqual(
                SubscriptionEvent.query.filter_by(
                    artisan_id=artisan_id, event_type="entitlement_derived"
                ).count(), 1,
            )

        # Champs legacy seuls : aucune derivation, acces refuse.
        legacy_id = self.create_artisan(is_pro=True)
        status = self.client.get(
            "/api/pro/v1/status", headers=self.headers(legacy_id)
        )
        self.assertFalse(status.json["access"])
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(legacy_id)
        )
        self.assertEqual(skills.status_code, 403)
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=legacy_id).count(), 0
            )
            self.assertEqual(
                SubscriptionEvent.query.filter_by(
                    artisan_id=legacy_id, event_type="entitlement_derived"
                ).count(), 0,
            )

    def test_legacy_fields_grant_no_require_pro_access(self):
        """require_pro (agent.py) refuse aussi sans entitlement registre,
        meme avec Artisan.plan='pro' + subscription_active=True."""
        legacy_id = self.create_artisan(is_pro=True)
        response = self.client.get(
            "/api/artisan/roi", headers=self.headers(legacy_id)
        )
        self.assertEqual(response.status_code, 403)

    def test_legacy_fields_never_derived_regardless_of_state(self):
        """Les champs legacy ne derivent jamais d'entitlement, quel que soit
        leur etat (actif puis inactif) : sans ProSubscription actif, aucun
        droit Pro n'existe dans le registre."""
        legacy_id = self.create_artisan(is_pro=True)
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(legacy_id)
        )
        self.assertEqual(skills.status_code, 403)

        with agent.app.app_context():
            artisan = db.session.get(Artisan, legacy_id)
            artisan.plan = "free"
            artisan.subscription_active = False
            db.session.commit()

        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(legacy_id)
        )
        self.assertEqual(skills.status_code, 403)
        with agent.app.app_context():
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=legacy_id).count(), 0
            )
            self.assertEqual(
                SubscriptionEvent.query.filter_by(
                    artisan_id=legacy_id, event_type="entitlement_derived"
                ).count(), 0,
            )

    # ─── Unicité / double facturation ─────────────────────────

    def test_no_double_active_pro_entitlement(self):
        """Unicité logique : les écritures successives mettent à jour
        l'unique entitlement Pro au lieu d'en créer un second actif."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        with agent.app.app_context():
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_independant",
                period_start=now, period_end=now + timedelta(days=30), commit=True,
            )
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_equipe",
                period_start=now, period_end=now + timedelta(days=60), commit=True,
            )
            pro_entitlements = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro"
            ).all()
            self.assertEqual(len(pro_entitlements), 1)
            self.assertEqual(pro_entitlements[0].status, "active")
            self.assertEqual(pro_entitlements[0].plan_source, "pro_equipe")

            # Anomalie défensive : un second entitlement Pro actif est annulé.
            db.session.add(Entitlement(
                artisan_id=artisan_id, right="pro", status="active",
                plan_source="pro_independant",
            ))
            db.session.commit()
            upsert_pro_entitlement(
                artisan_id, status="active", plan_code="pro_equipe", commit=True,
            )
            active = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro", status="active"
            ).all()
            self.assertEqual(len(active), 1)

    def test_webhook_feeds_registry_and_cancellation_revokes(self):
        """Webhooks Stripe → une seule écriture de droits dans le registre."""
        artisan_id = self.create_artisan()
        with agent.app.app_context():
            db.session.add(ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id="cs_ent_test",
                stripe_subscription_id="sub_ent_test",
                status="checkout_pending",
                plan_code="pro_independant",
            ))
            db.session.commit()

        completed = self.post_stripe_webhook({
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_ent_test",
                "mode": "subscription",
                "metadata": {"type": "batiswift_pro", "artisan_id": str(artisan_id)},
                "subscription": "sub_ent_test",
                "customer": "cus_ent_test",
                "payment_status": "paid",
            }},
        })
        self.assertEqual(completed.status_code, 200)
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 200)
        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro"
            ).one()
            self.assertEqual(entitlement.status, "active")
            self.assertEqual(entitlement.stripe_subscription_id, "sub_ent_test")

        deleted = self.post_stripe_webhook({
            "type": "customer.subscription.deleted",
            "data": {"object": {"id": "sub_ent_test"}},
        })
        self.assertEqual(deleted.status_code, 200)
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)
        with agent.app.app_context():
            entitlement = Entitlement.query.filter_by(
                artisan_id=artisan_id, right="pro"
            ).one()
            self.assertEqual(entitlement.status, "canceled")

    # ─── Webhooks sans correspondance : « unknown subscription », sans effet ───

    def test_legacy_webhook_deleted_has_no_effect(self):
        """customer.subscription.deleted sans ProSubscription ni
        ArtisanAISubscription correspondant : accuse sans effet — ni sur les
        droits (registre) ni sur les champs legacy Artisan, qui ne sont pas
        modifies par les webhooks."""
        artisan_id = self.create_artisan(is_pro=True)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.stripe_subscription_id = "sub_legacy_del"
            db.session.commit()

        # Sans entitlement registre : acces refuse AVANT le webhook.
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)

        deleted = self.post_stripe_webhook({
            "type": "customer.subscription.deleted",
            "data": {"object": {"id": "sub_legacy_del"}},
        })
        self.assertEqual(deleted.status_code, 200)

        with agent.app.app_context():
            # Champs legacy NON modifies par le webhook.
            artisan = db.session.get(Artisan, artisan_id)
            self.assertEqual(artisan.plan, "pro")
            self.assertTrue(artisan.subscription_active)
            # Aucun droit cree ou revoque dans le registre.
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )

        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)

    def test_legacy_webhook_updated_has_no_effect(self):
        """customer.subscription.updated sans correspondance : accuse sans
        effet sur les droits (registre) ni sur les champs legacy Artisan,
        meme avec des periods Stripe fournis."""
        artisan_id = self.create_artisan(is_pro=True)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.stripe_subscription_id = "sub_legacy_upd"
            db.session.commit()

        updated = self.post_stripe_webhook({
            "type": "customer.subscription.updated",
            "data": {"object": {
                "id": "sub_legacy_upd",
                "status": "active",
                "current_period_start": int(time.time()) - 3600,
                "current_period_end": int(time.time()) + 3600,
            }},
        })
        self.assertEqual(updated.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertEqual(artisan.plan, "pro")
            self.assertTrue(artisan.subscription_active)
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)

    def test_legacy_invoice_payment_failed_has_no_effect(self):
        """invoice.payment_failed sans correspondance : accuse sans effet sur
        les droits (registre) ni sur les champs legacy Artisan."""
        artisan_id = self.create_artisan(is_pro=True)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.stripe_subscription_id = "sub_legacy_inv_fail"
            db.session.commit()

        failed = self.post_stripe_webhook({
            "type": "invoice.payment_failed",
            "data": {"object": {
                "subscription": "sub_legacy_inv_fail",
                "customer": "cus_legacy_inv",
            }},
        })
        self.assertEqual(failed.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertEqual(artisan.plan, "pro")
            self.assertTrue(artisan.subscription_active)
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)

    def test_legacy_invoice_payment_succeeded_has_no_effect(self):
        """invoice.payment_succeeded sans correspondance : accuse sans effet
        sur les droits (registre) ni sur les champs legacy Artisan, meme avec
        des periods de facture fournis."""
        artisan_id = self.create_artisan(is_pro=True)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            artisan.stripe_subscription_id = "sub_legacy_inv_ok"
            db.session.commit()

        succeeded = self.post_stripe_webhook({
            "type": "invoice.payment_succeeded",
            "data": {"object": {
                "subscription": "sub_legacy_inv_ok",
                "customer": "cus_legacy_inv",
                "period_start": int(time.time()) - 3600,
                "period_end": int(time.time()) + 3600,
            }},
        })
        self.assertEqual(succeeded.status_code, 200)
        with agent.app.app_context():
            artisan = db.session.get(Artisan, artisan_id)
            self.assertEqual(artisan.plan, "pro")
            self.assertTrue(artisan.subscription_active)
            self.assertEqual(
                Entitlement.query.filter_by(artisan_id=artisan_id).count(), 0
            )
        skills = self.client.get(
            "/api/pro/v1/skills", headers=self.headers(artisan_id)
        )
        self.assertEqual(skills.status_code, 403)

    # ─── d) Limite de membres (fonction pure) ─────────────────

    def test_can_add_member_respects_plan_limits(self):
        now = _utcnow()
        pro_equipe = [{
            "right": "pro", "status": "active", "plan_source": "pro_equipe",
            "current_period_end": now + timedelta(days=30),
        }]
        # Pro Équipe : max 10 utilisateurs, propriétaire compris.
        self.assertTrue(can_add_member(pro_equipe, 9, now=now))
        self.assertFalse(can_add_member(pro_equipe, 10, now=now))

        pro_independant = [{
            "right": "pro", "status": "active", "plan_source": "pro_independant",
            "current_period_end": now + timedelta(days=30),
        }]
        self.assertTrue(can_add_member(pro_independant, 0, now=now))
        self.assertFalse(can_add_member(pro_independant, 1, now=now))

        # Sans droit actif : aucun membre.
        self.assertFalse(can_add_member([], 0, now=now))
        # Droit expiré : limite non applicable.
        expired = [{
            "right": "pro", "status": "active", "plan_source": "pro_equipe",
            "current_period_end": now - timedelta(days=1),
        }]
        self.assertFalse(can_add_member(expired, 0, now=now))
        # Droit Laz équipe (max_users configurable, défaut 5).
        laz_equipe = [{
            "right": "laz", "status": "active", "plan_source": "laz_equipe",
            "current_period_end": now + timedelta(days=30),
        }]
        self.assertTrue(can_add_member(laz_equipe, 4, now=now))
        self.assertFalse(can_add_member(laz_equipe, 5, now=now))

    # ─── e) API interne ecosysteme ────────────────────────────

    def test_internal_api_key_protection(self):
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_entitlement(
            artisan_id, "pro", plan_source="pro_independant",
            period_start=now - timedelta(days=1), period_end=now + timedelta(days=30),
        )
        url = f"/api/internal/v1/entitlements?artisan_id={artisan_id}"

        # Clé non configurée : 503 (fail-closed).
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": ""}):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 503)

        # Clé incorrecte ou absente : 401.
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(url, headers={"X-Ecosystem-Key": "wrong"})
            self.assertEqual(response.status_code, 401)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 401)

        # Clé correcte : droits effectifs.
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                url, headers={"X-Ecosystem-Key": "ecosystem_test_key"}
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json
        self.assertEqual(payload["artisan_id"], artisan_id)
        self.assertTrue(payload["pro_active"])
        self.assertTrue(payload["laz_active"])  # Pro inclut Laz
        self.assertEqual(payload["plan"], "pro_independant")
        self.assertEqual(payload["max_users"], 1)
        for key in (
            "laz_deferred_until", "current_period_end", "cancel_at_period_end"
        ):
            self.assertIn(key, payload)

        # Paramètres invalides.
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            response = self.client.get(
                "/api/internal/v1/entitlements",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(response.status_code, 400)
            response = self.client.get(
                "/api/internal/v1/entitlements?artisan_id=999999",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(response.status_code, 404)

            with agent.app.app_context():
                artisan = db.session.get(Artisan, artisan_id)
                artisan.auth0_issuer = "https://identity.example/"
                artisan.auth0_sub = "auth0|owner-123"
                db.session.commit()
            response = self.client.get(
                "/api/internal/v1/entitlements",
                query_string={
                    "auth0_issuer": "https://identity.example/",
                    "auth0_sub": "auth0|owner-123",
                },
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["artisan_id"], artisan_id)
            self.assertTrue(response.json["pro_active"])

            partial_identity = self.client.get(
                "/api/internal/v1/entitlements?auth0_sub=auth0%7Cowner-123",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
            self.assertEqual(partial_identity.status_code, 400)


    # ─── Cohérence des décisions (parcours a, c, e) ───────────

    def test_require_pro_refuses_expired_pro_entitlement_403(self):
        """Parcours a : require_pro (agent.py, ex. /api/artisan/roi) refuse
        apres current_period_end, sans webhook : le registre est l'unique
        reference des decisions."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_entitlement(
            artisan_id, "pro", plan_source="pro_independant",
            period_start=now - timedelta(days=60),
            period_end=now - timedelta(days=1),  # expiré
        )
        response = self.client.get(
            "/api/artisan/roi", headers=self.headers(artisan_id)
        )
        self.assertEqual(response.status_code, 403)

    def test_both_pro_guards_refuse_non_active_statuses(self):
        """Parcours a : require_pro ET require_pro_agent refusent (403) tout
        statut Pro different de « active » (past_due, unpaid, canceled),
        meme avec une periode non expiree."""
        now = _utcnow()
        for status in ("past_due", "unpaid", "canceled"):
            artisan_id = self.create_artisan()
            self.add_entitlement(
                artisan_id, "pro", status=status, plan_source="pro_equipe",
                period_start=now - timedelta(days=1),
                period_end=now + timedelta(days=30),
            )
            # require_pro (agent.py).
            response = self.client.get(
                "/api/artisan/roi", headers=self.headers(artisan_id)
            )
            self.assertEqual(response.status_code, 403, status)
            # require_pro_agent (pro_routes.py).
            response = self.client.get(
                "/api/pro/v1/skills", headers=self.headers(artisan_id)
            )
            self.assertEqual(response.status_code, 403, status)

    def test_compute_effective_rights_any_semantics_pro(self):
        """Parcours a (robustesse) : la decision Pro consider TOUS les
        entitlements (semantique « any », alignee sur les modules IA) : un
        second entitlement Pro actif non expire valide le droit meme si le
        premier est expire, quel que soit l'ordre de la liste."""
        now = _utcnow()
        expired_first = [
            {"right": "pro", "status": "active", "plan_source": "pro_independant",
             "current_period_end": now - timedelta(days=1)},
            {"right": "pro", "status": "active", "plan_source": "pro_equipe",
             "current_period_end": now + timedelta(days=30)},
        ]
        for entitlements in (expired_first, list(reversed(expired_first))):
            rights = compute_effective_rights(entitlements, now=now)
            self.assertTrue(rights["pro_active"])
            self.assertEqual(rights["plan"], "pro_equipe")
            self.assertEqual(rights["max_users"], 10)
        # Aucun entitlement actif non expire : refus.
        canceled = [{"right": "pro", "status": "canceled",
                     "plan_source": "pro_equipe",
                     "current_period_end": now + timedelta(days=30)}]
        self.assertFalse(compute_effective_rights(canceled, now=now)["pro_active"])

    def test_compute_effective_rights_laz_deferred_honored_on_any_laz_entitlement(self):
        """Parcours c : Pro expire, un deferred_until futur porte par
        N'IMPORTE QUEL entitlement Laz (meme non actif, ou un second
        entitlement) maintient laz_active — les jours Laz payes ne sont
        jamais perdus, quel que soit l'ordre de la liste."""
        now = _utcnow()
        deferred_until = now + timedelta(days=15)
        pro_expired = {"right": "pro", "status": "active",
                       "plan_source": "pro_independant",
                       "current_period_end": now - timedelta(days=1)}
        laz_canceled = {"right": "laz", "status": "canceled",
                        "plan_source": "laz_solo",
                        "current_period_end": now - timedelta(days=30),
                        "deferred_until": deferred_until}
        for entitlements in (
            [pro_expired, laz_canceled], [laz_canceled, pro_expired]
        ):
            rights = compute_effective_rights(entitlements, now=now)
            self.assertFalse(rights["pro_active"])
            self.assertTrue(rights["laz_active"])
            self.assertEqual(
                rights["laz_deferred_until"], deferred_until.isoformat()
            )
            self.assertEqual(rights["plan"], "laz_solo")
        # deferred_until passe : plus aucun droit Laz.
        lapsed = dict(laz_canceled, deferred_until=now - timedelta(days=1))
        rights = compute_effective_rights([pro_expired, lapsed], now=now)
        self.assertFalse(rights["laz_active"])
        # Plusieurs entitlements Laz : le deferred_until le plus lointain
        # l'emporte.
        multi = [
            {"right": "laz", "status": "active", "plan_source": "laz_solo",
             "current_period_end": now - timedelta(days=10),
             "deferred_until": now + timedelta(days=5)},
            {"right": "laz", "status": "canceled", "plan_source": "laz_equipe",
             "deferred_until": now + timedelta(days=20)},
        ]
        rights = compute_effective_rights(multi, now=now)
        self.assertTrue(rights["laz_active"])
        self.assertEqual(
            rights["laz_deferred_until"], (now + timedelta(days=20)).isoformat()
        )

    def test_internal_api_reflects_non_active_and_expired_rights(self):
        """Parcours e (coherence avec b) : l'API interne expose les memes
        statuts que compute_effective_rights — Pro past_due -> pro_active
        False, modules IA past_due ou expirés exclus d'ai_modules."""
        artisan_id = self.create_artisan()
        now = _utcnow()
        self.add_entitlement(
            artisan_id, "pro", status="past_due", plan_source="pro_equipe",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        self.add_entitlement(
            artisan_id, "ai_module:qualification", status="past_due",
            plan_source="qualification",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
        )
        self.add_entitlement(
            artisan_id, "ai_module:chantier", status="active",
            plan_source="chantier",
            period_start=now - timedelta(days=60),
            period_end=now - timedelta(days=1),  # expiré
        )
        with patch.dict(os.environ, {"ECOSYSTEM_API_KEY": "ecosystem_test_key"}):
            internal = self.client.get(
                f"/api/internal/v1/entitlements?artisan_id={artisan_id}",
                headers={"X-Ecosystem-Key": "ecosystem_test_key"},
            )
        self.assertEqual(internal.status_code, 200)
        self.assertFalse(internal.json["pro_active"])
        self.assertFalse(internal.json["laz_active"])
        self.assertEqual(internal.json["ai_modules"], [])
        self.assertIsNone(internal.json["plan"])
        self.assertIsNone(internal.json["max_users"])

    # ─── d) Cohérence du catalogue PlanDefinition ─────────────

    def test_ensure_catalogue_seeded_resyncs_diverged_plan_definition(self):
        """Parcours d : le catalogue en base (PlanDefinition, source de
        l'API publique /api/public/v1/plans) est resynchronise des qu'il
        diverge du catalogue pur utilise par l'API interne des droits
        (max_users) : pro_equipe reste a 10 utilisateurs."""
        with agent.app.app_context():
            ensure_catalogue_seeded()
            plan = PlanDefinition.query.filter_by(code="pro_equipe").one()
            plan.max_users = 99  # divergence simulee
            db.session.commit()
            ensure_catalogue_seeded()
            plan = PlanDefinition.query.filter_by(code="pro_equipe").one()
            self.assertEqual(plan.max_users, 10)
            pure = {d["code"]: d for d in catalogue_definitions()}
            self.assertEqual(plan.to_catalogue_dict(), pure["pro_equipe"])


if __name__ == "__main__":
    unittest.main()
