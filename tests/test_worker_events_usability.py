"""Durable worker event cursors on a project with real history."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import _record_change, register_project


class WorkerEventsUsabilityTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name) / "data"
        root = Path(scratch.name) / "work"
        root.mkdir()
        patcher = mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("CONTINUITY_PROJECT_ID", "CONTINUITY_TASK_ID", "CONTINUITY_ASSIGNEE"):
            os.environ.pop(key, None)
        register_project(self.data, project_id="sample", control_root=root)
        self.ended(40, prefix="old")

    def ended(self, count, *, prefix):
        for index in range(count):
            _record_change(
                self.data, "sample", "job.completed", f"{prefix}-task-{index}",
                job_id=f"job-{prefix}-{index}", model="worker", status="completed",
            )

    def events(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = entrypoint([
                "worker", "events", "--data-root", str(self.data), "--project-id", "sample", *extra,
            ])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_a_new_consumer_starts_at_the_present_and_then_misses_nothing(self):
        first = self.events("--consumer", "controller", "--wait", "0")
        self.assertEqual(first["events"], [])
        self.ended(3, prefix="new")
        second = self.events("--consumer", "controller", "--wait", "0")
        self.assertEqual([e["task_id"] for e in second["events"]], [f"new-task-{i}" for i in range(3)])
        self.assertEqual(self.events("--consumer", "controller", "--wait", "0")["events"], [])

    def test_a_waiter_killed_on_first_use_resumes_from_its_start(self):
        from continuity_plane.collaboration_stream import load_worker_consumer

        # First use registers the start before waiting; simulate the kill by
        # reading the registration and never acknowledging a batch.
        self.events("--consumer", "fresh", "--wait", "0")
        state = load_worker_consumer(self.data, "fresh")
        start = state["cursors"]["sample"]
        self.ended(2, prefix="gap")
        resumed = self.events("--consumer", "fresh", "--wait", "0")
        self.assertEqual([e["task_id"] for e in resumed["events"]], ["gap-task-0", "gap-task-1"])
        self.assertGreater(load_worker_consumer(self.data, "fresh")["cursors"]["sample"], start)

    def failing(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint([
                "worker", "events", "--data-root", str(self.data), "--project-id", "sample", *extra,
            ])
        self.assertNotEqual(code, 0)
        return json.loads(out.getvalue() or err.getvalue())

    def test_since_head_returns_the_present_cursor_at_once(self):
        head = self.events("--since", "head", "--wait", "0")
        self.assertEqual(head["events"], [])
        self.ended(1, prefix="after")
        later = self.events("--since", str(head["next_cursor"]), "--wait", "0")
        self.assertEqual([e["task_id"] for e in later["events"]], ["after-task-0"])

    def test_a_cursor_beyond_the_newest_event_is_refused_with_the_head(self):
        head = self.events("--since", "head", "--wait", "0")["next_cursor"]
        error = self.failing("--since", "999999", "--wait", "0")
        self.assertEqual(error["failed_gate"], "cursor_ahead")
        self.assertIn(f"(cursor {head})", error["message"])
        self.assertIn("--since head", error["message"])

    def test_a_consumer_ahead_of_a_replaced_log_restarts_at_the_head(self):
        from continuity_plane.collaboration_stream import load_worker_consumer, save_worker_consumer

        self.events("--consumer", "watcher", "--wait", "0")
        state = load_worker_consumer(self.data, "watcher")
        state["cursors"]["sample"] = 999999
        save_worker_consumer(self.data, state)
        reset = self.events("--consumer", "watcher", "--wait", "0")
        head = reset["next_cursor"]
        self.assertEqual(reset["cursor_reset"], {"sample": {"from": 999999, "to": head}})
        self.assertEqual(load_worker_consumer(self.data, "watcher")["cursors"]["sample"], head)
        self.ended(1, prefix="fresh")
        resumed = self.events("--consumer", "watcher", "--wait", "0")
        self.assertEqual([e["task_id"] for e in resumed["events"]], ["fresh-task-0"])

    def test_since_zero_reads_the_history_on_purpose(self):
        self.assertEqual(len(self.events("--since", "0", "--wait", "0", "--max-output-bytes", "60000")["events"]), 40)

    def test_a_large_backlog_is_delivered_in_pieces_without_loss(self):
        self.events("--consumer", "reader", "--since", "0", "--wait", "0", "--max-output-bytes", "2000")
        seen = []
        state = self.events("--since", "0", "--wait", "0", "--max-output-bytes", "2000")
        self.assertTrue(state["truncated"])
        seen += [e["task_id"] for e in state["events"]]
        while state.get("truncated"):
            state = self.events("--since", str(state["next_cursor"]), "--wait", "0", "--max-output-bytes", "2000")
            seen += [e["task_id"] for e in state["events"]]
        self.assertEqual(seen, [f"old-task-{i}" for i in range(40)])


if __name__ == "__main__":
    unittest.main()
