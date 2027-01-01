import os
import time
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_company_ecosystem_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["AI_PROVIDER"] = "gemini"

import agent
from company_ecosystem_routes import get_combined_rights_for_artisan
from database import Artisan, db
from ecosystem_models import (
    CompanyEntity,
    CompanyIdentifier,
    CompanyMembership,
    CompanyMergeAudit,
    CompanySourceRecord,
    EcosystemAuditEvent,
    SubscriptionTeam,
    TeamInvitation,
    TeamMembership,
    Workspace,
)
from entitlements import Entitlement
from pro_models import ProSubscription


class CompanyEcosystemRouteTests(unittest.TestCase):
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
            for model in (
                TeamInvitation,
                TeamMembership,
                SubscriptionTeam,
                CompanyMembership,
                CompanyIdentifier,
                CompanySourceRecord,
                CompanyMergeAudit,
                Workspace,
                CompanyEntity,
                EcosystemAuditEvent,
                Entitlement,
                ProSubscription,
                Artisan,
            ):
                model.query.delete()
            db.session.commit()
        self.owner_id = self.create_artisan("owner")

    @staticmethod
    def create_artisan(label):
        with agent.app.app_context():
            artisan = Artisan(
                nom=f"Test {label}",
                email=f"{label}-{uuid.uuid4()}@example.test",
                password_hash="synthetic-test-hash",
                telephone="0600000000",
                ville="Paris",
                latitude=48.8566,
                longitude=2.3522,
                rayon=30,
                role="artisan",
                confirmed=True,
                plan="standard",
                subscription_active=False,
            )
            db.session.add(artisan)
            db.session.commit()
            return artisan.id

    @staticmethod
    def headers(artisan_id):
        return {"Authorization": "Bearer " + agent.create_token(artisan_id)}

    def activate_team_subscription(self, artisan_id):
        with agent.app.app_context():
            subscription = ProSubscription(
                artisan_id=artisan_id,
                stripe_checkout_session_id=f"cs_test_{uuid.uuid4()}",
                stripe_subscription_id=f"sub_test_{uuid.uuid4()}",
                status="active",
                plan_code="pro_equipe",
                current_period_end=(
                    datetime.now(UTC) + timedelta(days=30)
                ).replace(tzinfo=None),
            )
            db.session.add(subscription)
            db.session.flush()
            agent._sync_commercial_entitlement(
                subscription,
                "active",
                "evt_test_team",
                {},
            )
            db.session.commit()
            return subscription.stripe_subscription_id

    def test_client_cannot_assert_official_company_verification(self):
        response = self.client.post(
            "/api/companies/register-or-claim",
            headers=self.headers(self.owner_id),
            json={
                "legal_name": "Example Construction SARL",
                "country_code": "FR",
                "official_confirmation": True,
                "identifiers": [{
                    "id_type": "SIREN",
                    "value": "572015246",
                    "verified_official": True,
                    "source_provider": "fr_recherche_entreprises",
                }],
                "sources": [{
                    "provider_id": "fr_recherche_entreprises",
                    "source_tier": "official_registry",
                    "official_confirmation": True,
                    "source_url": "https://example.test/forged",
                }],
                "officers": [{"name": "Test Owner"}],
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["verification_status"], "manual_review_required")
        with agent.app.app_context():
            company = CompanyEntity.query.one()
            identifier = CompanyIdentifier.query.one()
            membership = CompanyMembership.query.one()
            self.assertEqual(company.verification_status, "manual_review_required")
            self.assertFalse(identifier.verified_official)
            self.assertNotEqual(membership.verification_status, "verified")
            self.assertEqual(CompanySourceRecord.query.count(), 0)

    def test_workspace_cannot_be_attached_to_an_unrelated_company(self):
        with agent.app.app_context():
            company = CompanyEntity(
                legal_name="Unrelated Company",
                normalized_name="unrelated company",
                verification_status="manual_review_required",
            )
            db.session.add(company)
            db.session.commit()
            company_id = company.id

        denied = self.client.post(
            "/api/workspaces",
            headers=self.headers(self.owner_id),
            json={"name": "Unauthorized", "company_id": company_id},
        )
        self.assertEqual(denied.status_code, 403)

        personal = self.client.post(
            "/api/workspaces",
            headers=self.headers(self.owner_id),
            json={"name": "Personal workspace"},
        )
        self.assertEqual(personal.status_code, 201)

    def test_stripe_entitlement_sync_creates_team_and_enforces_central_seats(self):
        self.activate_team_subscription(self.owner_id)
        with agent.app.app_context():
            team = SubscriptionTeam.query.one()
            TeamMembership.query.filter_by(
                team_id=team.id,
                artisan_id=self.owner_id,
                role="owner",
                status="active",
            ).one()
            owner_rights = get_combined_rights_for_artisan(self.owner_id)
            self.assertEqual(team.seat_limit, owner_rights["max_users"])
            self.assertTrue(owner_rights["team_pro_active"])
            team.seat_limit = 1
            db.session.commit()
            team_id = team.id

        no_seat = self.client.post(
            f"/api/teams/{team_id}/invitations",
            headers=self.headers(self.owner_id),
            json={"email": "collaborator@example.test"},
        )
        self.assertEqual(no_seat.status_code, 403)

    def test_team_invitation_acceptance_and_subscription_expiration(self):
        self.activate_team_subscription(self.owner_id)
        with agent.app.app_context():
            team = SubscriptionTeam.query.one()
            team_id = team.id
        invite = self.client.post(
            f"/api/teams/{team_id}/invitations",
            headers=self.headers(self.owner_id),
            json={"email": "member@example.test"},
        )
        self.assertEqual(invite.status_code, 201)
        self.assertTrue(invite.json["invite_token_once"])

        member_id = self.create_artisan("member")
        with agent.app.app_context():
            member = db.session.get(Artisan, member_id)
            member.email = "member@example.test"
            db.session.commit()
        accepted = self.client.post(
            "/api/teams/invitations/accept",
            headers=self.headers(member_id),
            json={"token": invite.json["invite_token_once"]},
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.json["entitlements"]["team_pro_active"])

        with agent.app.app_context():
            subscription = ProSubscription.query.one()
            subscription.status = "past_due"
            agent._sync_commercial_entitlement(
                subscription,
                "past_due",
                "evt_test_past_due",
                {},
            )
            db.session.commit()
            self.assertEqual(SubscriptionTeam.query.one().status, "inactive")
            self.assertFalse(
                get_combined_rights_for_artisan(member_id)["team_pro_active"]
            )

    def test_removed_member_loses_team_rights_and_cannot_manage_members(self):
        self.activate_team_subscription(self.owner_id)
        with agent.app.app_context():
            team = SubscriptionTeam.query.one()
            team_id = team.id
        invite = self.client.post(
            f"/api/teams/{team_id}/invitations",
            headers=self.headers(self.owner_id),
            json={"email": "member@example.test"},
        )
        member_id = self.create_artisan("member")
        with agent.app.app_context():
            member = db.session.get(Artisan, member_id)
            member.email = "member@example.test"
            db.session.commit()
        accepted = self.client.post(
            "/api/teams/invitations/accept",
            headers=self.headers(member_id),
            json={"token": invite.json["invite_token_once"]},
        )
        self.assertEqual(accepted.status_code, 200)

        with agent.app.app_context():
            membership = TeamMembership.query.filter_by(
                team_id=team_id,
                artisan_id=member_id,
            ).one()
            membership_id = membership.id
        denied = self.client.delete(
            f"/api/teams/{team_id}/members/{membership_id}",
            headers=self.headers(member_id),
        )
        self.assertEqual(denied.status_code, 403)

        removed = self.client.delete(
            f"/api/teams/{team_id}/members/{membership_id}",
            headers=self.headers(self.owner_id),
        )
        self.assertEqual(removed.status_code, 200)
        with agent.app.app_context():
            self.assertFalse(
                get_combined_rights_for_artisan(member_id)["team_pro_active"]
            )

    def test_production_invitation_uses_email_and_never_returns_raw_token(self):
        self.activate_team_subscription(self.owner_id)
        with agent.app.app_context():
            team_id = SubscriptionTeam.query.one().id
        sent = []

        def fake_sender(email, subject, html):
            sent.append((email, subject, html))
            return True

        with patch.dict(os.environ, {"IS_TEST_MODE": "false"}), patch(
            "agent.send_brevo_email", side_effect=fake_sender
        ):
            response = self.client.post(
                f"/api/teams/{team_id}/invitations",
                headers=self.headers(self.owner_id),
                json={"email": "member@example.test"},
            )

        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.json["invite_token_once"])
        self.assertEqual(len(sent), 1)
        self.assertIn("#token=", sent[0][2])
        self.assertNotIn("token=", response.get_data(as_text=True))

    def test_email_delivery_failure_does_not_expose_invitation_token(self):
        self.activate_team_subscription(self.owner_id)
        with agent.app.app_context():
            team_id = SubscriptionTeam.query.one().id

        with patch.dict(os.environ, {"IS_TEST_MODE": "false"}), patch(
            "agent.send_brevo_email",
            return_value=False,
        ):
            response = self.client.post(
                f"/api/teams/{team_id}/invitations",
                headers=self.headers(self.owner_id),
                json={"email": "member@example.test"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("invite_token_once", response.json)
        with agent.app.app_context():
            invitation = TeamInvitation.query.one()
            self.assertEqual(invitation.status, "delivery_failed")


if __name__ == "__main__":
    unittest.main()
