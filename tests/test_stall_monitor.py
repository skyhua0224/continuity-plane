"""The stall sweep: lost jobs end and wake the controller; silent or long-waiting jobs wake it once."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
import unittest
from datetime import UTC, datetime, timedelta

from continuity_plane import stall_monitor
from continuity_plane.collaboration_registry import list_changes, project_data_dir
from continuity_plane.worker_dispatch import configure, list_jobs, stop_job

try:
    from tests.test_worker_stop import slow_code
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
except ImportError:  # run from the tests directory
    from test_worker_stop import slow_code
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase


class StallSweepTest(EmptyRoundGuardBase):
    def setUp(self):
        super().setUp()
        self.pid_file = self.tmp / "slow.pid"
        argv = [sys.executable, "-c", slow_code(self.pid_file), "{prompt}"]
        configure(self.data, model="slow", provider="custom", argv=argv,
                  resume_argv=[*argv, "{thread_id}"])

    def start(self):
        value = self.dispatch(model="slow", reassign=True, reassign_actor="worker", assignee="slow",
                              background=True)
        self.assertEqual(value["status"], "dispatched", value)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = list_jobs(self.data, project_id="sample", status="running")["items"]
            row = next((r for r in rows if r["job_id"] == value["job_id"]), None)
            if row and (row.get("liveness") or {}).get("worker") == "alive":
                return value, row
            time.sleep(0.2)
        self.fail("the job never started")

    def stop(self):
        try:
            stop_job(self.data, project_id="sample", task_id="task", reason="test cleanup", wait_seconds=60)
        except ValueError:
            pass

    def events(self, name):
        return [row for row in list_changes(self.data, project_id="sample", max_results=500)["changes"]
                if row.get("event") == name]

    def job_dir(self, job_id):
        return project_data_dir(self.data, "sample") / "worker-jobs" / job_id

    def test_a_silent_job_wakes_the_controller_once(self):
        value, row = self.start()
        self.addCleanup(self.stop)
        output = self.job_dir(value["job_id"]) / "output.jsonl"
        later = datetime.fromtimestamp(output.stat().st_mtime, UTC) + timedelta(minutes=31)
        # The worker keeps printing, so pin the output time the sweep sees.
        stamp = output.stat().st_mtime
        os.utime(output, (stamp, stamp))
        first = stall_monitor.sweep(self.data, now=later, silent_seconds=1800)
        os.utime(output, (stamp, stamp))
        second = stall_monitor.sweep(self.data, now=later, silent_seconds=1800)
        self.assertEqual([s["kind"] for s in first["stalled"]], ["silent"], first)
        self.assertEqual(second["stalled"], [])
        wakes = [w for w in self.events("controller.wake-requested") if w.get("status") == "running"]
        self.assertEqual(len(wakes), 1, wakes)
        self.assertIn("no output", wakes[0]["headline"])
        self.assertEqual(wakes[0]["next_tool"], "continuity_worker_jobs")
        self.assertNotEqual(wakes[0]["event_id"], f"controller-wake:sample:{value['job_id']}")
        self.assertEqual(len(self.events("job.stalled")), 1)

    def test_a_long_auto_resume_wait_wakes_the_controller(self):
        value, _ = self.start()
        self.addCleanup(self.stop)
        path = self.job_dir(value["job_id"]) / "job.json"
        job = json.loads(path.read_text(encoding="utf-8"))
        resume_at = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        job["auto_resume_waiting"] = {"reason": "rate-limit", "resume_at": resume_at, "attempt": 1}
        path.write_text(json.dumps(job), encoding="utf-8")
        result = stall_monitor.sweep(self.data, long_wait_seconds=1800)
        self.assertEqual([s["kind"] for s in result["stalled"]], ["long-wait"], result)
        self.assertIn("rate-limit", self.events("job.stalled")[0]["message"])

    def test_a_lost_supervisor_is_ended_and_wakes_the_controller(self):
        value, row = self.start()
        runner = row["liveness"]["runner_pid"]
        worker = row["liveness"]["worker_pid"]
        for pid in (runner, worker):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(runner, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        result = stall_monitor.sweep(self.data, now=datetime.now(UTC) + timedelta(minutes=5))
        self.assertEqual([r["job_id"] for r in result["lost"]], [value["job_id"]], result)
        ended = next(r for r in list_jobs(self.data, project_id="sample")["items"] if r["job_id"] == value["job_id"])
        self.assertEqual(ended["status"], "lost")
        wakes = [w for w in self.events("controller.wake-requested") if w.get("job_id") == value["job_id"]]
        self.assertTrue(any(w.get("status") == "lost" for w in wakes), wakes)

    def test_a_job_that_keeps_reconnecting_is_reported_as_crawling(self):
        value, _ = self.start()
        self.addCleanup(self.stop)
        output = self.job_dir(value["job_id"]) / "output.jsonl"
        with output.open("a", encoding="utf-8") as stream:
            for attempt in range(12):
                stream.write(json.dumps({"type": "error", "message": f"Reconnecting... {attempt % 5 + 1}/5 "
                                         "(Selected model is at capacity. Please try a different model.)"}) + "\n")
        later = datetime.now(UTC) + timedelta(minutes=61)
        result = stall_monitor.sweep(self.data, now=later, silent_seconds=10 ** 6)
        self.assertIn("crawling", [s["kind"] for s in result["stalled"]], result)
        again = stall_monitor.sweep(self.data, now=later, silent_seconds=10 ** 6)
        self.assertNotIn("crawling", [s["kind"] for s in again["stalled"]])

    def test_a_job_that_only_prints_connection_noise_is_reported(self):
        value, _ = self.start()
        self.addCleanup(self.stop)
        output = self.job_dir(value["job_id"]) / "output.jsonl"
        later = datetime.now(UTC) + timedelta(minutes=61)
        self.assertNotIn("no-model-output",
                         [s["kind"] for s in stall_monitor.sweep(self.data, now=later, silent_seconds=10 ** 6)["stalled"]])
        # The fake worker printed one JSON event; replace the output with noise only.
        output.write_text("** WARNING: connection is not using a post-quantum key exchange.\n" * 50, encoding="utf-8")
        result = stall_monitor.sweep(self.data, now=later, silent_seconds=10 ** 6)
        self.assertIn("no-model-output", [s["kind"] for s in result["stalled"]], result)

    def test_nothing_running_is_a_cheap_no_op(self):
        result = stall_monitor.sweep(self.data)
        self.assertEqual((result["projects"], result["running"], result["lost"], result["stalled"]), (0, 0, [], []))


class StoppedJobLimitTest(EmptyRoundGuardBase):
    """A job stopped while its model was at capacity still tells the quota report."""

    def test_the_capacity_signal_survives_the_stop(self):
        import threading

        from continuity_plane.subscription_quota import model_status
        from continuity_plane.supervisor import STOP_FILE, run_attempt

        stop_file = self.tmp / STOP_FILE
        code = (
            "import json,time;"
            "print(json.dumps({'type':'thread.started','thread_id':'t'}),flush=True);"
            "[(print(json.dumps({'type':'error','message':"
            "'Reconnecting... 1/5 (Selected model is at capacity. Please try a different model.)'}),"
            "flush=True),time.sleep(0.3)) for _ in range(200)]"
        )
        timer = threading.Timer(1.5, lambda: stop_file.write_text("{}"))
        timer.start()
        self.addCleanup(timer.cancel)
        result = run_attempt(self.data, project_id="sample", task_id="task", assignee="worker",
                             command=[sys.executable, "-c", code], model="busy",
                             heartbeat_seconds=0.2, stop_file=str(stop_file))
        self.assertEqual(result["failure_class"], "stopped")
        self.assertEqual(result["observed_limit"]["failure_class"], "capacity", result)
        self.assertIn("at capacity", result["observed_limit"]["excerpt"])
        # The quota report reads it from the stopped job's result.
        folder = project_data_dir(self.data, "sample")
        job_dir = folder / "worker-jobs" / "job-0123456789abcdef"
        job_dir.mkdir(parents=True)
        (job_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (folder / "worker-jobs.json").write_text(json.dumps({"task": {
            "job_id": "job-0123456789abcdef", "model": "busy", "status": "interrupted",
            "job_status": "interrupted", "failure_class": "stopped",
            "finished_at": datetime.now(UTC).isoformat()}}), encoding="utf-8")
        configure(self.data, model="busy", provider="custom", argv=[sys.executable, "-c", "pass", "{prompt}"])
        rows = model_status(self.data, "sample", {})
        text = json.dumps(rows, default=str)
        self.assertIn("capacity", text)
        self.assertIn("stopped-job", text)


class OwnerChannelSweepTest(unittest.TestCase):
    def test_stalled_jobs_are_alerts_and_the_sweep_is_throttled(self):
        from unittest import mock

        from continuity_plane import owner_channel

        self.assertIn("job.stalled", owner_channel.ALERT_EVENTS)
        state = {}
        with mock.patch.object(stall_monitor, "sweep", return_value={"lost": [], "stalled": []}) as sweep:
            owner_channel._sweep_if_due("/nonexistent", state, lambda line: None)
            owner_channel._sweep_if_due("/nonexistent", state, lambda line: None)
        self.assertEqual(sweep.call_count, 1)


if __name__ == "__main__":
    unittest.main()
