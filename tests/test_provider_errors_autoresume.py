"""Provider errors are named, configuration errors are classed, and transient ones resume.

A failed job carries the provider's own last error as a bounded one-line
``error_excerpt``. A request the provider rejects because of the adapter's
wire API, model or parameters is ``provider-config``: not retried, not a
worker round. A rate limit, capacity error or near quota reset makes the job
wait and resume the same session itself, a bounded number of times, while
``worker stop`` can still end the wait.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from continuity_plane.collaboration_registry import (
    add_task,
    list_changes,
    project_data_dir,
    register_project,
)
from continuity_plane.controller_wake import _message, _wake_row
from continuity_plane.retry_policy import (
    ERROR_EXCERPT_BYTES,
    classify,
    error_line_excerpt,
)
from continuity_plane.supervisor import STOP_FILE, run_attempt
from continuity_plane.worker_dispatch import (
    NOT_WORKER_ROUNDS,
    _job_error_lines,
    configure,
    stop_job,
)

try:
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
except ImportError:  # run from the tests directory
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase

INNER = "model-x requires Responses for tool calls; this account only supports Chat Completions"
ENVELOPE = json.dumps(
    {
        "error": {
            "message": "Provider error 400: "
            + json.dumps({"error": {"message": INNER, "type": "invalid_request_error"}}),
            "type": "invalid_request_error",
            "code": "invalid_request_error",
        }
    }
)
CONFIG_LINES = [
    {"type": "thread.started", "thread_id": "thread-1"},
    {
        "type": "item.completed",
        "item": {
            "id": "item_0",
            "type": "error",
            "message": "Configured service tier `priority` is not advertised as supported "
            "for model `example/model-x` and will be omitted from requests.",
        },
    },
    {"type": "turn.started"},
    {"type": "error", "message": ENVELOPE},
    {"type": "turn.failed", "error": {"message": ENVELOPE}},
]
EXPECTED = "Provider error 400: " + INNER


def printer(lines, exit_code):
    """Python source for a fake adapter that prints JSONL or text lines and exits."""
    rows = [json.dumps(line) if isinstance(line, dict) else line for line in lines]
    return (
        "import sys\n"
        f"for line in {rows!r}:\n"
        "    print(line, flush=True)\n"
        f"sys.exit({exit_code})\n"
    )


class ExcerptAndClassificationTest(unittest.TestCase):
    def test_innermost_provider_message_is_the_excerpt(self):
        ranked = [error_line_excerpt(json.dumps(line)) for line in CONFIG_LINES]
        self.assertIsNone(ranked[0])
        self.assertEqual(ranked[1][0], 0)  # a configuration warning, not the failure
        self.assertEqual(ranked[3][:2], (3, EXPECTED))
        self.assertEqual(ranked[4][:2], (3, EXPECTED))

    def test_excerpt_is_one_bounded_line(self):
        long = "Provider error 400:\n" + "x" * 5000
        rank, excerpt, _raw = error_line_excerpt(json.dumps({"type": "error", "message": long}))
        self.assertEqual(rank, 3)
        self.assertNotIn("\n", excerpt)
        self.assertLessEqual(len(excerpt.encode("utf-8")), ERROR_EXCERPT_BYTES)
        self.assertIsNone(error_line_excerpt("Reading additional input from stdin..."))
        self.assertEqual(
            error_line_excerpt("adapter: error: unknown model example-y")[:2],
            (1, "adapter: error: unknown model example-y"),
        )

    def test_configuration_errors_are_provider_config(self):
        text = "\n".join(json.dumps(line) for line in CONFIG_LINES)
        for sample in (
            text,
            "Provider error 404: Model \"example-y\" is not available for this group",
            "error: unknown model example-y",
            "Unsupported parameter: 'max_tokens' is not supported with this model.",
            '{"error":{"type":"not_found_error","message":"model: example-z"}}',
        ):
            failure = classify(sample)
            self.assertEqual(failure["failure_class"], "provider-config", sample)
            self.assertFalse(failure["retryable"])
        self.assertIn("provider-config", NOT_WORKER_ROUNDS)

    def test_other_classes_keep_precedence(self):
        self.assertEqual(classify("HTTP 401 unauthorized model x")["failure_class"], "authentication")
        self.assertEqual(classify("HTTP 524 Cloudflare timeout")["failure_class"], "gateway")
        for refused in (
            "HTTP 401 unauthorized: invalid api key (524 input tokens)",
            "status 403 forbidden, request id 524",
        ):
            failure = classify(refused)
            self.assertEqual(failure["failure_class"], "authentication", refused)
            self.assertFalse(failure["retryable"])
        self.assertEqual(
            classify("model example-y is at capacity; Provider error 404: model not available")[
                "failure_class"
            ],
            "capacity",
        )
        self.assertEqual(classify("429 too many requests, unknown model")["failure_class"], "rate-limit")
        self.assertEqual(
            classify("invalid_request_error: maximum context length exceeded")["failure_class"],
            "permanent",
        )
        # A warning elsewhere in the output does not decide when the terminal error says otherwise.
        self.assertEqual(
            classify("unknown model in a warning\nboom", config_text="boom")["failure_class"],
            "permanent",
        )

    def test_relative_reset_becomes_available_at(self):
        failure = classify("RESOURCE_EXHAUSTED (code 429): quota reached. Resets in 2h5m10s.")
        self.assertEqual(failure["retry_after_seconds"], 2 * 3600 + 5 * 60 + 10)
        self.assertIsNotNone(failure["available_at"])

    def test_wake_message_carries_the_bounded_excerpt(self):
        row = _wake_row(
            "sample",
            {"job_id": "job-1", "status": "failed", "failure_class": "provider-config",
             "error_excerpt": EXPECTED},
        )
        message = _message("sample", row)
        self.assertIn("error_excerpt=" + EXPECTED, message)
        self.assertLessEqual(len(message.encode("utf-8")), 8192)

    def test_report_lines_name_the_error_and_the_way_forward(self):
        lines = _job_error_lines(
            {"job_status": "failed", "failure_class": "provider-config",
             "error_excerpt": EXPECTED, "model": "example"},
            "sample", "task",
        )
        self.assertIn(f"last_error failure_class=provider-config {EXPECTED}", lines)
        self.assertTrue(any("worker configure" in line and "worker handoff" in line for line in lines))
        waiting = _job_error_lines(
            {"job_status": "running",
             "auto_resume_waiting": {"reason": "rate-limit", "resume_at": "T", "attempt": 1}},
            "sample", "task",
        )
        self.assertEqual(waiting, ["auto_resume waiting reason=rate-limit resume_at=T attempt=1"])


class SupervisorAutoResumeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        register_project(self.data, project_id="sample", control_root=self.tmp, repository_roots=[])
        add_task(
            self.data, project_id="sample", task_id="task", lane_id="scope", mode="patch",
            priority="p1", title="Worker", objective="Run", next_action="Run",
            exit_criteria=["pass"], assignee="worker",
        )
        self.thread = self.tmp / "thread"
        self.thread.write_text("thread-1", encoding="utf-8")
        self.resumes = self.tmp / "resumes"

    def resume_code(self, lines, exit_code):
        """A resume adapter that counts its runs and then prints `lines`."""
        return (
            f"open({str(self.resumes)!r}, 'a').write('r\\n')\n" + printer(lines, exit_code)
        )

    def run_job(self, first, resume, **options):
        options.setdefault("auto_resume", 3)
        options.setdefault("auto_resume_backoff_seconds", 0.05)
        return run_attempt(
            self.data, project_id="sample", task_id="task", assignee="worker",
            command=[sys.executable, "-c", first],
            resume_command=[sys.executable, "-c", resume, "{thread_id}"],
            thread_file=str(self.thread), attempt_id="job-" + uuid.uuid4().hex[:16],
            heartbeat_seconds=0.05, idle_timeout_seconds=30, timeout_seconds=60,
            **options,
        )

    def events(self, name):
        return [c for c in list_changes(self.data, project_id="sample")["changes"] if c["event"] == name]

    def runs(self):
        return len(self.resumes.read_text(encoding="utf-8").splitlines()) if self.resumes.exists() else 0

    def test_provider_config_is_named_and_not_resumed(self):
        result = self.run_job(printer(CONFIG_LINES, 1), self.resume_code(["ok"], 0))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_class"], "provider-config")
        self.assertFalse(result["retryable"])
        self.assertEqual(result["error_excerpt"], EXPECTED)
        self.assertEqual([a["kind"] for a in result["next_actions"]], ["fix-adapter", "handoff"])
        self.assertEqual(self.runs(), 0)
        self.assertNotIn("auto_resume", result)
        job_event = self.events("job.failed")[-1]
        self.assertEqual(job_event["error_excerpt"], EXPECTED)
        wake = self.events("controller.wake-requested")[-1]
        self.assertEqual(wake["error_excerpt"], EXPECTED)

    def test_rate_limit_once_then_the_same_session_resumes(self):
        seen = []
        result = self.run_job(
            printer(['{"type":"thread.started","thread_id":"thread-1"}',
                     "429 too many requests retry-after: 0.2"], 1),
            self.resume_code(['{"type":"turn.completed"}'], 0),
            on_auto_resume=lambda entries, waiting: seen.append(waiting),
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.runs(), 1)
        [entry] = result["auto_resume"]
        self.assertEqual((entry["attempt"], entry["reason"]), (1, "rate-limit"))
        self.assertGreaterEqual(entry["waited_seconds"], 0.15)
        self.assertTrue(entry["at"] and entry["resume_at"])
        scheduled = self.events("attempt.retry-scheduled")[-1]
        self.assertEqual(scheduled["mode"], "auto-resume")
        self.assertIn("waiting for rate-limit; resuming the same session at", scheduled["message"])
        self.assertEqual(seen[0]["reason"], "rate-limit")
        self.assertIsNone(seen[-1])
        self.assertEqual(self.events("job.failed"), [])

    def test_capacity_once_then_the_same_session_resumes(self):
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([e["reason"] for e in result["auto_resume"]], ["capacity"])

    def test_disk_gate_refuses_auto_resume_without_stopping_a_running_attempt(self):
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
            before_auto_resume=lambda: "disk headroom: 8 GiB unallocated",
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["auto_resume_stopped"], "disk headroom: 8 GiB unallocated")
        self.assertEqual(self.runs(), 0)

    def test_in_place_retry_runs_without_a_gate(self):
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
            auto_resume=0, retry=2, retry_delay_seconds=0.01,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.runs(), 1)

    def test_disk_gate_refuses_in_place_retry(self):
        calls = []

        def gate():
            calls.append(1)
            return "disk headroom: 8 GiB unallocated"

        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
            auto_resume=3, retry=2, retry_delay_seconds=0.01, before_auto_resume=gate,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.runs(), 0)
        self.assertEqual(len(calls), 1)

    def test_persistent_capacity_stops_at_the_bound(self):
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["model example-y is at capacity"], 1),
            auto_resume=2,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_class"], "capacity")
        self.assertEqual(self.runs(), 2)
        self.assertEqual([e["attempt"] for e in result["auto_resume"]], [1, 2])
        self.assertEqual(result["auto_resume_stopped"], "auto-resume limit reached (2)")
        self.assertEqual(len(self.events("job.failed")), 1)

    def test_far_quota_reset_and_job_timeout_are_not_waited_for(self):
        result = self.run_job(
            printer(["Weekly Limit Exhausted. Your limit will reset at 2099-01-01 00:00:00 +00:00"], 1),
            self.resume_code(["done"], 0),
        )
        self.assertEqual(result["failure_class"], "quota-exhausted")
        self.assertIn("auto-resume horizon", result["auto_resume_stopped"])
        self.assertEqual(self.runs(), 0)
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
            auto_resume_backoff_seconds=120,
        )
        self.assertIn("job timeout", result["auto_resume_stopped"])
        self.assertEqual(self.runs(), 0)

    def test_a_stop_ends_the_wait(self):
        stop_file = self.tmp / STOP_FILE

        def stop_when_waiting(entries, waiting):
            if waiting:
                stop_file.write_text("{}", encoding="utf-8")

        started = time.monotonic()
        result = self.run_job(
            printer(["model example-y is at capacity"], 1),
            self.resume_code(["done"], 0),
            auto_resume_backoff_seconds=30,
            stop_file=str(stop_file),
            on_auto_resume=stop_when_waiting,
        )
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(result["failure_class"], "stopped")
        self.assertTrue(result["auto_resume"][0]["stopped"])
        self.assertEqual(self.runs(), 0)


class DispatchAutoResumeTest(EmptyRoundGuardBase):
    THREAD = '{"type":"thread.started","thread_id":"owned-thread"}'

    def flaky(self, model, first, resume):
        configure(
            self.data, model=model, provider="custom",
            argv=[sys.executable, "-c", printer([self.THREAD, *first[0]], first[1]), "{prompt}"],
            resume_argv=[sys.executable, "-c", printer(resume[0], resume[1]), "{prompt}", "{thread_id}"],
        )

    def test_a_dispatched_job_resumes_after_capacity_and_records_it(self):
        self.flaky("flaky", (["model example-y is at capacity"], 1), (["done"], 0))
        result = self.dispatch(
            model="flaky", reassign=True, reassign_actor="worker", assignee="flaky",
            rate_limit_retries=0, auto_resume_backoff_seconds=0.05,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([e["reason"] for e in result["auto_resume"]], ["capacity"])
        job_dir = project_data_dir(self.data, "sample") / "worker-jobs" / result["job_id"]
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(len(job["auto_resume"]), 1)
        self.assertIsNone(job["auto_resume_waiting"])

    def test_provider_config_reaches_the_job_index(self):
        configure(
            self.data, model="misrouted", provider="custom",
            argv=[sys.executable, "-c", printer(CONFIG_LINES, 1), "{prompt}"],
            resume_argv=[sys.executable, "-c", printer(["ok"], 0), "{prompt}", "{thread_id}"],
        )
        result = self.dispatch(
            model="misrouted", reassign=True, reassign_actor="worker", assignee="misrouted",
        )
        self.assertEqual(result["failure_class"], "provider-config")
        index = json.loads(
            (project_data_dir(self.data, "sample") / "worker-jobs.json").read_text(encoding="utf-8")
        )
        self.assertEqual(index["task"]["error_excerpt"], EXPECTED)
        self.assertEqual(index["task"]["failure_class"], "provider-config")

    def test_worker_stop_ends_a_job_waiting_to_resume(self):
        self.flaky("waiter", (["model example-y is at capacity"], 1), (["done"], 0))
        value = self.dispatch(
            model="waiter", reassign=True, reassign_actor="worker", assignee="waiter",
            rate_limit_retries=0, auto_resume_backoff_seconds=120, background=True,
        )
        job_dir = project_data_dir(self.data, "sample") / "worker-jobs" / value["job_id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            if job.get("auto_resume_waiting"):
                break
            time.sleep(0.2)
        else:
            self.fail("the job never started waiting")
        stopped = stop_job(self.data, project_id="sample", task_id="task",
                           reason="no longer needed", wait_seconds=60)
        self.assertEqual(stopped["status"], "stopped", stopped)
        result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["failure_class"], "stopped")
        self.assertTrue(result["auto_resume"][0]["stopped"])


if __name__ == "__main__":
    unittest.main()
