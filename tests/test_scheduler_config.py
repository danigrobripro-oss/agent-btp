"""
BâtiSwift — tests/test_scheduler_config.py
Tests du planificateur APScheduler : démarrage contrôlé par RUN_SCHEDULER,
idempotence de start_scheduler et stockage du limiteur de requêtes.
"""

import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from flask import Flask
from flask_limiter import Limiter

os.environ["DATABASE_URL"] = (
    "sqlite:///file:batiswift_agent_tests_sched?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["RUN_SCHEDULER"] = "false"

import agent

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _scheduler_state_with_env(run_scheduler_value):
    env = dict(os.environ)
    env["RUN_SCHEDULER"] = run_scheduler_value
    env["IS_TEST_MODE"] = "true"
    env["DATABASE_URL"] = (
        "sqlite:///file:batiswift_sched_sub?mode=memory&cache=shared&uri=true"
    )
    code = "import agent; print('RUNNING' if agent.scheduler.running else 'NOT_RUNNING')"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"import agent a échoué: {proc.stderr[-500:]}")
    for line in proc.stdout.splitlines():
        if line in ("RUNNING", "NOT_RUNNING"):
            return line
    raise AssertionError(f"sortie inattendue: {proc.stdout!r}")


class SchedulerConfigTests(unittest.TestCase):
    def test_scheduler_not_auto_started_when_run_scheduler_false(self):
        self.assertEqual(_scheduler_state_with_env("false"), "NOT_RUNNING")

    def test_scheduler_auto_started_when_run_scheduler_true(self):
        self.assertEqual(_scheduler_state_with_env("true"), "RUNNING")

    def test_start_scheduler_registers_expected_jobs(self):
        agent.stop_scheduler()
        try:
            agent.start_scheduler()
            self.assertTrue(agent.scheduler.running)
            job_ids = {job.id for job in agent.scheduler.get_jobs()}
            self.assertIn("relance_job", job_ids)
            self.assertIn("roi_monthly_job", job_ids)
            self.assertIn("marketplace_sync_retry", job_ids)
        finally:
            agent.stop_scheduler()
        self.assertFalse(agent.scheduler.running)

    def test_start_scheduler_is_idempotent(self):
        agent.stop_scheduler()
        try:
            agent.start_scheduler()
            agent.start_scheduler()
            agent.start_scheduler()
            jobs = agent.scheduler.get_jobs()
            ids = sorted(job.id for job in jobs)
            self.assertEqual(ids, ["marketplace_sync_retry", "relance_job", "roi_monthly_job"])
        finally:
            agent.stop_scheduler()

    def test_stop_scheduler_safe_when_not_running(self):
        agent.stop_scheduler()
        agent.stop_scheduler()
        self.assertFalse(agent.scheduler.running)

    def test_rate_limit_storage_defaults_to_memory(self):
        self.assertTrue(
            agent.RATE_LIMIT_STORAGE_URI.startswith("memory://"),
            "le repli par défaut du limiteur doit rester memory:// (aucune dépendance Redis imposée)",
        )

        self.assertEqual(
            agent.validate_rate_limit_storage_uri("memory://", production=False),
            "memory://",
        )
        self.assertFalse(agent.limiter._in_memory_fallback_enabled)
        self.assertFalse(agent.limiter._swallow_errors)

    def test_production_accepts_well_formed_redis_urls(self):
        for uri in (
            "redis://cache.internal:6379",
            "redis://cache.example.net:6379/0",
            "rediss://cache.example:6379/0",
            "REDIS://cache.internal:6379",
        ):
            self.assertEqual(
                agent.validate_rate_limit_storage_uri(uri, production=True), uri
            )

        for uri in (
            "memory://",
            "MEMORY://",
            "memory://cache.internal",
            "https://cache.internal",
            "redis://",
            "redis://cache.internal/path-not-a-database",
            "redis://cache.internal/#fragment",
            "redis://cache.internal/#",
            "redis://cache internal:6379",
            "redis://127.1:6379",
            "redis://localhost:6379",
            "redis://LOCALHOST.:6379",
            "redis://api.localhost:6379",
            "redis://localhost.localdomain:6379",
            "redis://127.0.0.1:6379",
            "redis://127.0.0.2:6379",
            "redis://127.42.8.9:6379",
            "redis://[::1]:6379",
            "redis://[0:0:0:0:0:0:0:1]:6379",
            "redis://[::ffff:127.0.0.1]:6379",
            "redis://[::ffff:127.0.0.2]:6379",
            "redis://cache.internal:99999",
            "",
        ):
            with self.subTest(uri=uri):
                with self.assertRaises(RuntimeError):
                    agent.validate_rate_limit_storage_uri(uri, production=True)

    def test_production_backend_error_fails_http_request_without_fallback(self):
        production_uri = agent.validate_rate_limit_storage_uri(
            "redis://rate-limit.example:6379/0", production=True
        )
        app = Flask(__name__)
        fake_storage = MagicMock(spec=type(agent.limiter._storage))

        # Substitute only the storage factory: the limiter receives a Redis URI
        # and production failure policy, while the fake backend is deterministic.
        with patch(
            "flask_limiter.extension.storage_from_string", return_value=fake_storage
        ):
            limiter = Limiter(
                lambda: "test-client",
                app=app,
                default_limits=["1 per minute"],
                storage_uri=production_uri,
                strategy="fixed-window",
                in_memory_fallback_enabled=False,
                swallow_errors=False,
            )

        def protected_route():
            return "request continued without backend", 200

        app.add_url_rule(
            "/limited-test",
            endpoint="limited_test",
            view_func=limiter.limit("1 per minute")(protected_route),
        )

        with patch.object(
            fake_storage, "incr", side_effect=ConnectionError("simulated backend outage")
        ) as backend_incr:
            response = app.test_client().get("/limited-test")

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(
            "request continued without backend", response.get_data(as_text=True)
        )
        backend_incr.assert_called_once()
        self.assertFalse(limiter._in_memory_fallback_enabled)
        self.assertFalse(limiter._swallow_errors)
        self.assertIsNone(limiter._fallback_limiter)

    def test_scheduled_jobs_take_and_release_postgresql_advisory_lock(self):
        connection = MagicMock()
        connection.execute.side_effect = [
            MagicMock(scalar=Mock(return_value=True)),
            MagicMock(),
        ]
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        engine.connect.return_value.__enter__.return_value = connection
        job = Mock(return_value="ran")

        result = agent._run_scheduled_job_once(
            "test_job", 68429999, job, engine_override=engine
        )

        self.assertEqual(result, "ran")
        job.assert_called_once_with()
        self.assertEqual(connection.execute.call_count, 2)
        self.assertIn(
            "pg_try_advisory_lock", connection.execute.call_args_list[0].args[0].text
        )
        self.assertIn(
            "pg_advisory_unlock", connection.execute.call_args_list[1].args[0].text
        )

    def test_scheduled_job_is_skipped_when_another_worker_owns_lock(self):
        connection = MagicMock()
        connection.execute.return_value.scalar.return_value = False
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        engine.connect.return_value.__enter__.return_value = connection
        job = Mock()

        result = agent._run_scheduled_job_once(
            "test_job", 68429999, job, engine_override=engine
        )

        self.assertIsNone(result)
        job.assert_not_called()
        connection.execute.assert_called_once()

    def test_production_rejects_process_local_rate_limit_storage(self):
        env = dict(os.environ)
        env.update(
            {
                "FLASK_ENV": "production",
                "RATELIMIT_STORAGE_URI": "memory://",
                "DATABASE_URL": "sqlite://",
                "IS_TEST_MODE": "true",
                # Exigence de config production : le connecteur Laz doit
                # utiliser HTTPS (sinon l'import agent échoue sur ce point
                # avant d'atteindre la validation du rate limit).
                "LAZ_API_URL": "https://laz.example.com",
            }
        )
        proc = subprocess.run(
            [sys.executable, "-c", "import agent"],
            env=env,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("well-formed Redis URL", proc.stderr)


if __name__ == "__main__":
    unittest.main()
