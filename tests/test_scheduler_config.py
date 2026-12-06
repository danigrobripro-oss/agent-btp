"""
BâtiSwift — tests/test_scheduler_config.py
Tests du planificateur APScheduler : démarrage contrôlé par RUN_SCHEDULER,
idempotence de start_scheduler et stockage du limiteur de requêtes.
"""

import os
import subprocess
import sys
import unittest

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
            self.assertEqual(ids, ["relance_job", "roi_monthly_job"])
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


if __name__ == "__main__":
    unittest.main()
