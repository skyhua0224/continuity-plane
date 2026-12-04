"""The background supervisor runs this package's code and reports a crash at start."""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from unittest import mock

from continuity_plane import worker_dispatch
from continuity_plane.collaboration_registry import CollaborationRegistryError, _load_ledger

try:
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
except ImportError:  # run from the tests directory
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase


class RunnerLaunchTest(EmptyRoundGuardBase):
    def wait_ended(self, job_id, seconds=60):
        path = self.data / "projects" / "sample" / "worker-jobs" / job_id / "result.json"
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return json.loads(path.read_text())
            time.sleep(0.2)
        self.fail("the background job never finished")

    def test_an_old_checkout_in_the_callers_cwd_cannot_shadow_the_package(self):
        stale = self.tmp / "stale-checkout"
        (stale / "continuity_plane").mkdir(parents=True)
        (stale / "continuity_plane" / "__init__.py").write_text("")
        previous = os.getcwd()
        os.chdir(stale)
        self.addCleanup(os.chdir, previous)
        value = self.dispatch(background=True)
        self.assertEqual(value["status"], "dispatched", value)
        self.assertEqual(self.wait_ended(value["job_id"])["status"], "completed")

    def test_a_supervisor_that_dies_at_start_is_reported_and_frees_the_card(self):
        crash = [sys.executable, "-c", "import sys; print('ImportError: boom'); sys.exit(1)"]
        with mock.patch.object(worker_dispatch, "_runner_argv", lambda job_file: crash):
            with self.assertRaises(CollaborationRegistryError) as caught:
                self.dispatch(background=True)
        self.assertEqual(caught.exception.details["failed_gate"], "runner_start")
        self.assertIn("ImportError: boom", str(caught.exception))
        job_id = caught.exception.details["job_id"]
        job = json.loads((self.data / "projects" / "sample" / "worker-jobs" / job_id / "job.json").read_text())
        self.assertEqual(job.get("status"), "failed")
        binding = _load_ledger(self.data, "sample").get("execution_bindings", {}).get("task") or {}
        self.assertNotIn(binding.get("status"), {"running", "dispatched"})
        # The card can be dispatched again at once.
        value = self.dispatch(background=True)
        self.assertEqual(self.wait_ended(value["job_id"])["status"], "completed")


if __name__ == "__main__":
    unittest.main()
