"""Orchestrator shutdown: jobs already claimed still start, and it waits for workers."""
import queue
import sys
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

sys.modules.setdefault("docker", types.SimpleNamespace(models=MagicMock(), from_env=MagicMock()))

import orchestrator  # noqa: E402


class DrainTests(unittest.TestCase):
    def setUp(self):
        self.orch = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
        self.orch._active = {"worker-1": MagicMock()}
        self.orch._lock = threading.Lock()
        self.orch._job_queue = queue.Queue()
        self.orch._job_queue.put({"job_id": "queued-1"})
        self.spawned = []

        def spawn(job):
            self.spawned.append(job["job_id"])
            self.orch._active[f"worker-{job['job_id']}"] = MagicMock()

        self.orch._spawn_worker = spawn

    def test_queued_job_is_started_and_drain_waits_for_workers(self):
        ticks = []

        def finish_workers(_seconds):
            ticks.append(_seconds)
            with self.orch._lock:  # what the monitor thread does when containers exit
                self.orch._active.clear()

        with patch.object(orchestrator, "MAX_REPLICAS", 1), \
                patch("orchestrator.time.sleep", side_effect=finish_workers):
            self.orch._drain()
        self.assertEqual(self.spawned, ["queued-1"])
        self.assertEqual(self.orch._active, {})
        self.assertTrue(self.orch._job_queue.empty())
        self.assertGreaterEqual(len(ticks), 1)
