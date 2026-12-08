"""`worker stop`: the controller ends a running job; the card can be handed off at once."""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest

from continuity_plane.collaboration_registry import _load_ledger, project_data_dir
from continuity_plane.controller_lease import acquire
from continuity_plane.supervisor import STOP_FILE, process_state, run_attempt
from continuity_plane.worker_dispatch import NOT_WORKER_ROUNDS, configure, stop_job

try:
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
except ImportError:  # run from the tests directory
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase

TOKEN = "stop-test-token-0123456789"


def slow_code(pid_file):
    """An executor that keeps printing for two minutes and records its pid."""
    return (
        "import json,os,time;"
        f"open({str(pid_file)!r},'w').write(str(os.getpid()));"
        "print(json.dumps({'type':'thread.started','thread_id':'slow-thread'}),flush=True);"
        "[(print('working',flush=True),time.sleep(0.3)) for _ in range(400)]"
    )


class SupervisorStopTest(EmptyRoundGuardBase):
    def test_a_stop_file_ends_the_attempt_without_retrying(self):
        pid_file = self.tmp / "pid"
        stop_file = self.tmp / STOP_FILE
        timer = threading.Timer(1.5, lambda: stop_file.write_text("{}"))
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        result = run_attempt(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            command=[sys.executable, "-c", slow_code(pid_file)],
            retry=2,
            restart_on_retry=True,
            heartbeat_seconds=0.2,
            stop_file=str(stop_file),
        )
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["reason"], "stopped-by-controller")
        self.assertEqual(result["failure_class"], "stopped")
        self.assertFalse(result.get("retryable"))
        pid = int(pid_file.read_text())
        self.assertEqual(process_state(pid), "gone")

    def test_stopped_attempts_are_not_worker_rounds_and_skip_verification(self):
        from continuity_plane.worker_dispatch import _verification_after_job

        self.assertIn("stopped", NOT_WORKER_ROUNDS)
        out = _verification_after_job({"data_root": str(self.data), "project_id": "sample",
                                       "task_id": "task"}, {"failure_class": "stopped"}, None)
        self.assertEqual(out["dispatcher_verify"]["status"], "skipped")


class WorkerStopTest(EmptyRoundGuardBase):
    def setUp(self):
        super().setUp()
        self.pid_file = self.tmp / "slow.pid"
        argv = [sys.executable, "-c", slow_code(self.pid_file), "{prompt}"]
        configure(self.data, model="slow", provider="custom", argv=argv,
                  resume_argv=[*argv, "{thread_id}"])

    def binding(self):
        return _load_ledger(self.data, "sample").get("execution_bindings", {}).get("task") or {}

    def start(self):
        value = self.dispatch(model="slow", reassign=True, reassign_actor="worker", assignee="slow",
                              background=True)
        self.assertEqual(value["status"], "dispatched", value)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.binding().get("status") == "running" and self.pid_file.exists():
                return value
            time.sleep(0.2)
        self.fail(f"the job never started: {self.binding()}")

    def test_stop_ends_the_job_and_records_why(self):
        value = self.start()
        stopped = stop_job(self.data, project_id="sample", task_id="task",
                           reason="the model is at capacity", wait_seconds=60)
        self.assertEqual(stopped["status"], "stopped", stopped)
        self.assertEqual(stopped["job_id"], value["job_id"])
        job_dir = project_data_dir(self.data, "sample") / "worker-jobs" / value["job_id"]
        request = json.loads((job_dir / STOP_FILE).read_text())
        self.assertEqual(request["reason"], "the model is at capacity")
        deadline = time.monotonic() + 30
        result = {}
        while time.monotonic() < deadline:
            path = job_dir / "result.json"
            if path.exists():
                result = json.loads(path.read_text())
                break
            time.sleep(0.2)
        self.assertEqual(result.get("failure_class"), "stopped", result)
        self.assertEqual(process_state(int(self.pid_file.read_text())), "gone")
        self.assertNotEqual(self.binding().get("status"), "running")

    def test_jobs_show_the_process_ids_and_whether_they_are_alive(self):
        from continuity_plane.planning_api import render
        from continuity_plane.worker_dispatch import list_jobs

        value = self.start()
        worker_pid = int(self.pid_file.read_text())
        deadline = time.monotonic() + 15
        row = {}
        while time.monotonic() < deadline:
            rows = list_jobs(self.data, project_id="sample", status="running")["items"]
            row = next((r for r in rows if r["job_id"] == value["job_id"]), {})
            if (row.get("liveness") or {}).get("worker_pid") == worker_pid:
                break
            time.sleep(0.2)
        live = row.get("liveness") or {}
        self.assertEqual(live.get("worker_pid"), worker_pid, row)
        self.assertEqual(live.get("worker"), "alive")
        self.assertEqual(live.get("runner"), "alive")
        self.assertIsInstance(live.get("runner_pid"), int)
        self.assertGreaterEqual(live.get("idle_seconds"), 0)
        brief = render({"items": [row]}, format="brief", max_output_bytes=8192)
        self.assertIn(f"worker=alive({worker_pid})", brief)
        stop_job(self.data, project_id="sample", task_id="task", reason="done looking", wait_seconds=60)
        ended = next(r for r in list_jobs(self.data, project_id="sample")["items"]
                     if r["job_id"] == value["job_id"])
        self.assertNotIn("liveness", ended)
        self.assertEqual(process_state(worker_pid), "gone")

    def test_a_card_without_a_running_job_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            stop_job(self.data, project_id="sample", task_id="task", reason="x")
        self.assertIn("no running job", str(caught.exception))

    def test_stop_needs_a_reason_and_the_controller_lease(self):
        self.start()
        try:
            with self.assertRaises(ValueError):
                stop_job(self.data, project_id="sample", task_id="task", reason="  ")
            acquire(self.data, "sample", owner="ctl", token=TOKEN, ttl_seconds=600)
            with self.assertRaises(ValueError):
                stop_job(self.data, project_id="sample", task_id="task", reason="stuck",
                         controller="ctl", controller_token="wrong-token-0000000000")
        finally:
            stopped = stop_job(self.data, project_id="sample", task_id="task", reason="cleanup",
                               controller="ctl", controller_token=TOKEN, wait_seconds=60)
            self.assertEqual(stopped["status"], "stopped", stopped)


if __name__ == "__main__":
    unittest.main()
