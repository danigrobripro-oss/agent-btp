import os
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ["DATABASE_URL"] = (
    "sqlite:///file:scheduler_coordination_tests?mode=memory&cache=shared&uri=true"
)
os.environ["IS_TEST_MODE"] = "true"
os.environ["RUN_SCHEDULER"] = "false"

import agent
from database import SchedulerJobDelivery, SchedulerJobState, db


class SchedulerCoordinationTests(unittest.TestCase):
    def test_concurrent_workers_execute_a_slot_once(self):
        agent.app.config.update(TESTING=True, RATELIMIT_ENABLED=False)
        slot = "2042-06-07T08"
        start = threading.Barrier(6)
        calls = []
        calls_lock = threading.Lock()

        def job():
            with calls_lock:
                calls.append(True)
            time.sleep(0.05)

        def contender(_):
            start.wait(timeout=5)
            return agent.run_scheduled_job("test-concurrent", slot, job)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(contender, range(6)))

        self.assertEqual(sum(results), 1)
        self.assertEqual(len(calls), 1)
        with agent.app.app_context():
            state = db.session.get(SchedulerJobState, "test-concurrent")
            self.assertEqual(state.last_successful_slot, slot)

    def test_roi_delivery_is_deduplicated_when_monthly_report_runs_twice(self):
        recipient_id = uuid.uuid4().int % 2_000_000_000
        artisan = SimpleNamespace(id=recipient_id, email="artisan@example.test")
        query = Mock()
        query.filter_by.return_value.all.return_value = [artisan]
        with agent.app.app_context():
            with patch.object(agent.Artisan, "query", new=query), \
                 patch.object(agent, "build_roi_report", return_value={
                     "appels_recuperes": 1,
                     "devis_generes": 2,
                     "chiffre_affaires_estime": 300,
                 }), \
                 patch.object(agent, "send_brevo_email", return_value=True) as send_email, \
                 patch.object(agent, "datetime") as clock:
                clock.now.return_value = datetime(2042, 7, 1, tzinfo=timezone.utc)
                clock.side_effect = datetime
                agent.send_monthly_roi_reports()
                agent.send_monthly_roi_reports()

        send_email.assert_called_once()
        with agent.app.app_context():
            delivery = SchedulerJobDelivery.query.filter_by(
                job_name="roi_monthly_email",
                recipient_id=recipient_id,
                period_key="2042-06",
            ).one()
            self.assertEqual(delivery.status, "sent")

    def test_postgresql_advisory_lock_serializes_workers(self):
        database_lock = threading.Lock()
        barrier = threading.Barrier(5)
        calls = []
        calls_lock = threading.Lock()

        class FakeResult:
            def __init__(self, value=None):
                self.value = value

            def scalar(self):
                return self.value

        class FakeConnection:
            def execute(self, statement, params=None):
                if "pg_try_advisory_lock" in str(statement):
                    return FakeResult(database_lock.acquire(blocking=False))
                if "pg_advisory_unlock" in str(statement):
                    database_lock.release()
                    return FakeResult(True)
                raise AssertionError("Unexpected SQL in advisory lock test")

            def close(self):
                return None

        def job():
            with calls_lock:
                calls.append(True)
            time.sleep(0.05)

        def contender(_):
            barrier.wait(timeout=5)
            return agent.run_scheduled_job("test-postgres-lock", "2042-06-07T10", job)

        with agent.app.app_context():
            engine = agent.db.engine
            with patch.object(engine.dialect, "name", "postgresql"), \
                 patch.object(engine, "connect", side_effect=FakeConnection), \
                 patch.object(agent.db.session, "get", return_value=None), \
                 patch.object(agent.db.session, "add"), \
                 patch.object(agent.db.session, "commit"), \
                 patch.object(agent.db.session, "rollback"):
                with ThreadPoolExecutor(max_workers=5) as pool:
                    results = list(pool.map(contender, range(5)))

        self.assertEqual(sum(results), 1)
        self.assertEqual(len(calls), 1)

    def test_failed_job_does_not_mark_slot_complete(self):
        slot = "2042-06-07T09"

        def fail():
            raise RuntimeError("synthetic failure")

        self.assertFalse(agent.run_scheduled_job("test-retry", slot, fail))
        calls = []
        self.assertTrue(
            agent.run_scheduled_job("test-retry", slot, lambda: calls.append("retried"))
        )
        self.assertEqual(calls, ["retried"])


if __name__ == "__main__":
    unittest.main()
