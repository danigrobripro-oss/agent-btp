import os
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import yaml

os.environ["DATABASE_URL"] = (
    "sqlite:///file:health_pool_render_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["RUN_SCHEDULER"] = "false"

import agent
from database import db

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StrictUniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_mapping_unique(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise AssertionError(f"Duplicate YAML mapping key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictUniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_unique,
)


class HealthReadyPoolAndRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.time() + 30
        while not agent._db_init_done and time.time() < deadline:
            time.sleep(0.05)
        if not agent._db_init_done:
            raise RuntimeError("The isolated SQLite test database did not initialize.")

    def setUp(self):
        agent.app.config.update(TESTING=True, RATELIMIT_ENABLED=False)
        self.client = agent.app.test_client()

    def test_health_returns_200_without_db_init_when_postgres_unavailable(self):
        with patch.object(agent, "_db_init_done", False), patch.object(
            agent, "_run_init_db", side_effect=RuntimeError("postgres down")
        ) as init_db_mock:
            response = self.client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["service"], "BâtiSwift API")
        init_db_mock.assert_not_called()

    def test_ready_returns_503_when_db_not_initialized_without_blocking_init(self):
        with patch.object(agent, "_db_init_done", False), patch.object(
            agent, "_run_init_db", side_effect=AssertionError("must not init db")
        ) as init_db_mock:
            response = self.client.get("/api/ready")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json(),
            {"status": "not_ready", "database": "initializing"},
        )
        init_db_mock.assert_not_called()

    def test_ready_returns_503_when_select_1_fails(self):
        with agent.app.app_context():
            with patch.object(agent, "_db_init_done", True), patch.object(
                db.engine, "connect", side_effect=RuntimeError("SSL connection closed")
            ):
                response = self.client.get("/api/ready")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json(),
            {"status": "not_ready", "database": "unavailable"},
        )

    def test_ready_returns_200_when_initialized_and_select_1_succeeds(self):
        with patch.object(agent, "_db_init_done", True):
            response = self.client.get("/api/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"status": "ready", "database": "ok"},
        )

    def test_postgres_engine_options_enable_pre_ping_and_recycle(self):
        for url in (
            "postgres://user:pass@db.internal:5432/app",
            "postgresql://user:pass@db.internal:5432/app",
            "postgresql+psycopg2://user:pass@db.internal:5432/app",
            "  POSTGRESQL://user:pass@db.internal:5432/app  ",
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    agent._build_engine_options(url),
                    {"pool_pre_ping": True, "pool_recycle": 300},
                )

    def test_sqlite_engine_options_and_execution_remain_compatible(self):
        self.assertEqual(agent._build_engine_options("sqlite:///batiswift.db"), {})
        self.assertEqual(
            agent._build_engine_options(
                "sqlite:///file:test?mode=memory&cache=shared&uri=true"
            ),
            {},
        )
        self.assertEqual(agent._build_engine_options(""), {})
        self.assertEqual(agent.app.config["SQLALCHEMY_ENGINE_OPTIONS"], {})

        with agent.app.app_context():
            value = db.session.execute(agent.text("SELECT 1")).scalar()
        self.assertEqual(value, 1)

    def test_advisory_lock_unlock_error_invalidates_and_cleans_up_without_masking(self):
        # 1) _run_scheduled_job_once: job error is preserved while unlock SSL error is handled.
        connection_once = MagicMock()
        connection_once.execute.side_effect = [
            MagicMock(scalar=Mock(return_value=True)),
            RuntimeError("SSL SYSCALL error: EOF detected"),
        ]
        engine_once = MagicMock()
        engine_once.dialect.name = "postgresql"
        engine_once.connect.return_value.__enter__.return_value = connection_once

        def failing_job():
            raise ValueError("real business error")

        with agent.app.app_context():
            with patch.object(agent.db.session, "remove") as remove_mock:
                with self.assertRaisesRegex(ValueError, "real business error"):
                    agent._run_scheduled_job_once(
                        "test_once_unlock_err", 42, failing_job, engine_override=engine_once
                    )
                self.assertGreaterEqual(remove_mock.call_count, 1)

        connection_once.invalidate.assert_called_once_with()

        # 2) run_scheduled_job: unlock SSL error still invalidates, closes, and removes session.
        connection_slot = MagicMock()
        connection_slot.execute.side_effect = [
            MagicMock(scalar=Mock(return_value=True)),
            RuntimeError("SSL SYSCALL error: EOF detected"),
        ]
        with agent.app.app_context():
            with patch.object(agent.db.engine.dialect, "name", "postgresql"), patch.object(
                agent.db.engine, "connect", return_value=connection_slot
            ), patch.object(agent.db.session, "get", return_value=None), patch.object(
                agent.db.session, "add"
            ), patch.object(
                agent.db.session, "commit"
            ), patch.object(
                agent.db.session, "remove"
            ) as remove_slot_mock:
                result = agent.run_scheduled_job(
                    "test_slot_unlock_err", "2042-09-01T01", lambda: None
                )
                self.assertGreaterEqual(remove_slot_mock.call_count, 1)

        self.assertTrue(result)
        connection_slot.invalidate.assert_called_once_with()
        connection_slot.close.assert_called_once_with()

    def test_scheduled_job_can_be_retried_after_error_and_rollback_failure(self):
        slot = "2042-09-01T02"
        job_name = "test_retry_after_ssl_error"

        with patch.object(
            agent.db.session, "rollback", side_effect=RuntimeError("rollback SSL drop")
        ) as rollback_mock, patch.object(agent.db.session, "remove") as remove_mock:
            first = agent.run_scheduled_job(
                job_name, slot, lambda: (_ for _ in ()).throw(RuntimeError("job boom"))
            )

        self.assertFalse(first)
        rollback_mock.assert_called_once_with()
        remove_mock.assert_called()

        # Also simulate connect() failing transiently before lock acquisition.
        with agent.app.app_context():
            with patch.object(
                agent.db.engine, "connect", side_effect=RuntimeError("connect SSL drop")
            ):
                connect_fail = agent.run_scheduled_job(job_name, slot, lambda: None)
        self.assertFalse(connect_fail)

        ran = []
        second = agent.run_scheduled_job(job_name, slot, lambda: ran.append("ok"))
        self.assertTrue(second)
        self.assertEqual(ran, ["ok"])

    def test_render_yaml_has_no_duplicate_keys_and_preserves_redis_and_laz_config(self):
        render_path = REPO_ROOT / "render.yaml"
        data = yaml.load(render_path.read_text(encoding="utf-8"), Loader=_StrictUniqueKeyLoader)

        services = data.get("services", [])
        kv_services = [s for s in services if s.get("type") == "keyvalue"]
        self.assertEqual(len(kv_services), 1)
        self.assertEqual(kv_services[0]["name"], "agent-btp-ratelimit-cache")

        web_services = [s for s in services if s.get("type") == "web" and s.get("name") == "agent-btp"]
        self.assertEqual(len(web_services), 1)
        env_vars = web_services[0]["envVars"]
        keys = [item["key"] for item in env_vars]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        self.assertEqual(duplicates, [], f"Duplicate envVars in render.yaml: {duplicates}")

        by_key = {item["key"]: item for item in env_vars}
        self.assertEqual(
            by_key["RATELIMIT_STORAGE_URI"],
            {
                "key": "RATELIMIT_STORAGE_URI",
                "fromService": {
                    "name": "agent-btp-ratelimit-cache",
                    "type": "keyvalue",
                    "property": "connectionString",
                },
            },
        )
        self.assertEqual(by_key["LAZ_API_URL"], {"key": "LAZ_API_URL", "sync": False})


if __name__ == "__main__":
    unittest.main()
