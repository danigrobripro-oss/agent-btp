"""Targeted tests for fixes A, B, and F (no reconstruction)."""

import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import MagicMock, patch

import requests

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_targeted_fixes_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["LEAD_PAYMENTS_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = "sk_test_targeted_mock"
os.environ["AI_PROVIDER"] = "gemini"

import agent
import ai_module_routes
import ai_services
import laz_connector
import pro_laz_sync
from database import Artisan, ArtisanAISubscription, Lead, db
from laz_connector import LazConnectorError, LazDelegatedToken, encrypt_delegated_token
from pro_models import LazConnection, MarketplaceSyncJob, ProSubscription


def _make_artisan(is_pro=True):
    artisan = Artisan(
        nom="Artisan Fix",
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
    if is_pro:
        db.session.add(ProSubscription(
            artisan_id=artisan.id,
            stripe_checkout_session_id=f"cs_{artisan.id}_{uuid.uuid4().hex[:8]}",
            stripe_subscription_id=f"sub_{artisan.id}_{uuid.uuid4().hex[:8]}",
            status="active",
        ))
        db.session.commit()
    return artisan


def _make_expired_connection(artisan_id, scopes=("contacts:write", "quotes:read"), refresh=True):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn = LazConnection(
        artisan_id=artisan_id,
        laz_company_id="cmp_refresh",
        delegated_token=encrypt_delegated_token("old-access-token"),
        delegated_scopes_json=json.dumps(list(scopes)),
        expires_at=now - timedelta(minutes=5),
        refresh_token=encrypt_delegated_token("old-refresh-token") if refresh else None,
        refresh_expires_at=(now + timedelta(days=10)) if refresh else None,
        sync_enabled=True,
    )
    db.session.add(conn)
    db.session.commit()
    return conn


class TargetedFixesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")

    def setUp(self):
        self.app = agent.app
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            MarketplaceSyncJob.query.delete()
            LazConnection.query.delete()
            ProSubscription.query.delete()
            Lead.query.delete()
            ArtisanAISubscription.query.delete()
            Artisan.query.delete()
            db.session.commit()

    def _headers(self, artisan_id):
        return {"Authorization": "Bearer " + agent.create_token(artisan_id)}

    def test_to_dict_never_leaks_refresh_token(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id)
            data = conn.to_dict()
            self.assertTrue(data["can_refresh"])
            self.assertNotIn("refresh_token", data)
            self.assertNotIn("old-refresh-token", json.dumps(data))

    def test_resolve_or_refresh_rotates_tokens(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id)
            rotated = LazDelegatedToken(
                access_token="new-access-token",
                company_id="cmp_refresh",
                user_id="usr_1",
                scopes=["quotes:read"],
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                refresh_token="new-refresh-token",
                refresh_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            )
            with patch.object(pro_laz_sync, "refresh_laz_token", return_value=rotated) as mock_ref:
                delegated, err = pro_laz_sync.resolve_or_refresh_laz_connection(conn)
            self.assertIsNone(err)
            self.assertEqual(delegated.access_token, "new-access-token")
            mock_ref.assert_called_once_with("old-refresh-token", "cmp_refresh")
            reloaded = db.session.get(LazConnection, conn.id)
            self.assertEqual(laz_connector.decrypt_delegated_token(reloaded.delegated_token), "new-access-token")
            self.assertEqual(laz_connector.decrypt_delegated_token(reloaded.refresh_token), "new-refresh-token")
            self.assertEqual(reloaded.scopes(), ["quotes:read"])

    def test_resolve_or_refresh_fails_closed_and_clears_refused_refresh(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id)
            with patch.object(
                pro_laz_sync,
                "refresh_laz_token",
                side_effect=LazConnectorError("refused", code="EXPIRED_TOKEN", status_code=401),
            ):
                delegated, err = pro_laz_sync.resolve_or_refresh_laz_connection(conn)
            self.assertIsNone(delegated)
            self.assertEqual(err, "TOKEN_EXPIRED")
            reloaded = db.session.get(LazConnection, conn.id)
            self.assertIsNone(reloaded.refresh_token)
            self.assertIsNone(reloaded.refresh_expires_at)

    def test_refresh_outage_preserves_credentials_and_reports_temporary_error(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id)
            encrypted_refresh = conn.refresh_token
            with patch.object(
                pro_laz_sync,
                "refresh_laz_token",
                side_effect=LazConnectorError(
                    "Laz timeout", status_code=503, code="TEMPORARY_UNAVAILABLE"
                ),
            ):
                delegated, err = pro_laz_sync.resolve_or_refresh_laz_connection(conn)
            self.assertIsNone(delegated)
            self.assertEqual(err, "TOKEN_REFRESH_UNAVAILABLE")
            reloaded = db.session.get(LazConnection, conn.id)
            self.assertEqual(reloaded.refresh_token, encrypted_refresh)
            self.assertIsNotNone(reloaded.refresh_expires_at)

    def test_laz_post_distinguishes_expired_rejected_and_temporary_failures(self):
        delegated = LazDelegatedToken(
            access_token="test-token",
            company_id="cmp_test",
            user_id="usr_test",
            scopes=["tasks:write"],
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

        expired = LazDelegatedToken(
            access_token="expired-token",
            company_id="cmp_test",
            user_id="usr_test",
            scopes=["tasks:write"],
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        with patch.object(laz_connector.requests, "post") as post:
            with self.assertRaises(LazConnectorError) as raised:
                laz_connector._laz_post(expired, "/tasks", {}, "expired-idem")
        self.assertEqual(raised.exception.code, "EXPIRED_TOKEN")
        post.assert_not_called()

        for status, upstream_code, expected_code in (
            (401, "INVALID_TOKEN", "TOKEN_REJECTED"),
            (401, "EXPIRED_TOKEN", "EXPIRED_TOKEN"),
            (503, "SERVICE_UNAVAILABLE", "TEMPORARY_UNAVAILABLE"),
            (429, "RATE_LIMITED", "TEMPORARY_UNAVAILABLE"),
            (403, "FORBIDDEN", "FORBIDDEN"),
        ):
            response = MagicMock()
            response.status_code = status
            response.json.return_value = {
                "detail": {"code": upstream_code, "message": "Laz response"}
            }
            with self.subTest(status=status, upstream_code=upstream_code), patch.object(
                laz_connector.requests, "post", return_value=response
            ):
                with self.assertRaises(LazConnectorError) as raised:
                    laz_connector._laz_post(delegated, "/tasks", {}, "test-idem")
            self.assertEqual(raised.exception.status_code, status)
            self.assertEqual(raised.exception.code, expected_code)
            self.assertEqual(str(raised.exception), "Laz response")

    def test_laz_post_network_failures_are_retryable(self):
        delegated = LazDelegatedToken(
            access_token="test-token",
            company_id="cmp_test",
            user_id="usr_test",
            scopes=["tasks:write"],
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        for failure in (requests.Timeout("timeout"), requests.ConnectionError("offline")):
            with self.subTest(failure=type(failure).__name__), patch.object(
                laz_connector.requests, "post", side_effect=failure
            ):
                with self.assertRaises(LazConnectorError) as raised:
                    laz_connector._laz_post(delegated, "/tasks", {}, "test-idem")
            self.assertEqual(raised.exception.status_code, 503)
            self.assertEqual(raised.exception.code, "TEMPORARY_UNAVAILABLE")

    def test_sync_lead_caps_attempts_and_marks_failed(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id, scopes=("contacts:write",), refresh=False)
            lead = Lead(
                client_nom="Client Test",
                client_telephone="0611223344",
                client_ville="Lyon",
                type_travaux="Plomberie",
                statut="acheté",
                artisan_id=artisan.id,
                consentement_coordonnees=True,
            )
            db.session.add(lead)
            db.session.commit()
            job = MarketplaceSyncJob(
                lead_id=lead.id,
                artisan_id=artisan.id,
                laz_company_id=conn.laz_company_id,
                status="pending",
                attempts=agent.MAX_MARKETPLACE_SYNC_ATTEMPTS - 1,
            )
            db.session.add(job)
            db.session.commit()
            agent._sync_lead_to_laz(lead, artisan)
            reloaded = db.session.get(MarketplaceSyncJob, job.id)
            self.assertEqual(reloaded.status, "failed")
            self.assertEqual(reloaded.attempts, agent.MAX_MARKETPLACE_SYNC_ATTEMPTS)
            self.assertIsNone(reloaded.next_attempt_at)

    def test_marketplace_temporary_refresh_uses_backoff_then_stops(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id)
            lead = Lead(
                client_nom="Client Retry",
                client_telephone="0611223344",
                client_ville="Lyon",
                type_travaux="Plomberie",
                statut="acheté",
                artisan_id=artisan.id,
                consentement_coordonnees=True,
            )
            db.session.add(lead)
            db.session.commit()
            with patch.object(
                pro_laz_sync,
                "refresh_laz_token",
                side_effect=LazConnectorError(
                    "Laz temporairement indisponible",
                    status_code=503,
                    code="TEMPORARY_UNAVAILABLE",
                ),
            ):
                agent._sync_lead_to_laz(lead, artisan)
                job = MarketplaceSyncJob.query.filter_by(lead_id=lead.id).one()
                self.assertEqual(job.status, "pending")
                self.assertEqual(job.attempts, 1)
                self.assertGreaterEqual(
                    job.next_attempt_at,
                    datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=14),
                )
                job.attempts = agent.MAX_MARKETPLACE_SYNC_ATTEMPTS - 1
                db.session.commit()
                agent._sync_lead_to_laz(lead, artisan)
            job = db.session.get(MarketplaceSyncJob, job.id)
            self.assertEqual(job.status, "failed")
            self.assertEqual(job.attempts, agent.MAX_MARKETPLACE_SYNC_ATTEMPTS)
            self.assertIsNone(job.next_attempt_at)

    def test_marketplace_retry_backoff_is_progressive_and_bounded(self):
        fixed_now = datetime(2026, 12, 31, 12, 0)
        cases = (
            (1, 15, "pending"),
            (2, 30, "pending"),
            (6, agent.MARKETPLACE_SYNC_RETRY_MAX_MINUTES, "pending"),
            (agent.MAX_MARKETPLACE_SYNC_ATTEMPTS, None, "failed"),
        )
        with patch.object(agent, "_utcnow", return_value=fixed_now):
            for attempts, delay_minutes, status in cases:
                with self.subTest(attempts=attempts):
                    job = MarketplaceSyncJob(
                        artisan_id=1,
                        lead_id=1,
                        laz_company_id="cmp_test",
                        attempts=attempts,
                        status="pending",
                    )
                    agent._schedule_marketplace_sync_retry(job, "temporary error")
                    self.assertEqual(job.status, status)
                    if delay_minutes is None:
                        self.assertIsNone(job.next_attempt_at)
                    else:
                        self.assertEqual(
                            job.next_attempt_at,
                            fixed_now + timedelta(minutes=delay_minutes),
                        )

    def test_manual_retry_resets_attempts(self):
        with self.app.app_context():
            artisan = _make_artisan()
            conn = _make_expired_connection(artisan.id, scopes=("contacts:write",), refresh=False)
            lead = Lead(
                client_nom="Client Retry",
                client_telephone="0699887766",
                client_ville="Marseille",
                type_travaux="Électricité",
                statut="acheté",
                artisan_id=artisan.id,
                consentement_coordonnees=True,
            )
            db.session.add(lead)
            db.session.commit()
            job = MarketplaceSyncJob(
                lead_id=lead.id,
                artisan_id=artisan.id,
                laz_company_id=conn.laz_company_id,
                status="failed",
                attempts=agent.MAX_MARKETPLACE_SYNC_ATTEMPTS,
            )
            db.session.add(job)
            db.session.commit()
            resp = self.client.post("/api/artisan/laz-sync/retry", headers=self._headers(artisan.id))
            self.assertEqual(resp.status_code, 200, resp.get_json())
            reloaded = db.session.get(MarketplaceSyncJob, job.id)
            self.assertEqual(reloaded.attempts, 1)

    def test_start_marketplace_sync_scheduler_registers_only_retry_job(self):
        fake_scheduler = MagicMock()
        fake_scheduler.running = False
        with patch.object(agent, "scheduler", fake_scheduler):
            agent.start_marketplace_sync_scheduler()
        self.assertEqual(fake_scheduler.add_job.call_count, 1)
        self.assertEqual(fake_scheduler.add_job.call_args.kwargs["id"], "marketplace_sync_retry")
        fake_scheduler.start.assert_called_once()

    def test_ai_provider_constants_separate_text_and_multimodal(self):
        self.assertEqual(ai_services.PRO_AI_PROVIDER, "cloudflare")
        self.assertIsNone(ai_services.PRO_MULTIMODAL_AI_PROVIDER)

    def test_qualification_routes_text_to_pro_provider_and_file_to_multimodal(self):
        with self.app.app_context():
            artisan = _make_artisan()
            db.session.add(ArtisanAISubscription(
                artisan_id=artisan.id,
                module_id="qualification",
                status="active",
                stripe_subscription_id=f"sub_ai_{artisan.id}",
            ))
            db.session.commit()
            headers = self._headers(artisan.id)
            captured = []

            def fake_run_json(prompt, files=None, provider=None):
                captured.append((bool(files), provider))
                return {
                    "type_travaux": "Peinture",
                    "resume": "Test",
                    "items": [],
                    "anomalies": [],
                    "recommandations": [],
                    "questions": [],
                    "niveau_confiance": "moyen",
                }

            with patch.object(ai_module_routes, "run_json", side_effect=fake_run_json), \
                 patch.object(ai_module_routes, "_quota_ok", return_value=True):
                r1 = self.client.post(
                    "/api/ai/qualification/analyze",
                    data={"texte": "Peinture salon 45m2 à refaire"},
                    headers=headers,
                )
                self.assertEqual(r1.status_code, 201, r1.get_json())
                r2 = self.client.post(
                    "/api/ai/qualification/analyze",
                    data={
                        "texte": "Devis joint",
                        "fichier": (BytesIO(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"), "devis.pdf"),
                    },
                    content_type="multipart/form-data",
                    headers=headers,
                )
                self.assertEqual(r2.status_code, 201, r2.get_json())

            self.assertEqual(captured, [
                (False, ai_services.PRO_AI_PROVIDER),
                (True, ai_services.PRO_MULTIMODAL_AI_PROVIDER),
            ])


if __name__ == "__main__":
    unittest.main()
