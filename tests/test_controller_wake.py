"""Controller wake target, terminal hook, relay, service and --remote coverage."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from continuity_plane import cli, controller_wake
from continuity_plane.collaboration_registry import (
    add_task,
    list_changes,
    register_project,
)
from continuity_plane.controller_wake import (
    set_host_policy,
    WakeRelayError,
    claim,
    relay_once,
    report,
    set_target,
    setup,
    show_target,
)
from continuity_plane.execution_lifecycle import record_job_outcome
from continuity_plane.supervisor import run_attempt


def _recording_script(path: Path, *, exit_code: int = 0) -> Path:
    """A fake t3/send command: records argv and stdin, then exits with a code."""

    path.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys, time\n"
        "if sys.argv[1:3] == ['thread', 'show'] and '--messages' in sys.argv:\n"
        "    print(json.dumps({'thread': {'status': 'idle'}, 'messages': []}))\n"
        f"    raise SystemExit({exit_code})\n"
        "record = os.environ.get('WAKE_RECORD')\n"
        "if record:\n"
        "    with open(record + '.jsonl', 'a', encoding='utf-8') as stream:\n"
        "        stream.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read(),"
        "                                  'at': time.time()}) + '\\n')\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _records(path: Path) -> list[dict]:
    source = path.with_name(path.name + ".jsonl")
    if not source.exists():
        return []
    return [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line]


class WakeFixture(unittest.TestCase):
    project_id = "demo"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.record = self.root / "wake-record"
        self.environment = patch.dict(
            os.environ,
            # The relay's per-user locks must not land in the real data root.
            {"WAKE_RECORD": str(self.record), "CONTINUITY_DATA_ROOT": str(self.data)},
        )
        self.environment.start()
        for name in ("CONTINUITY_CONTROLLER", "CONTINUITY_CONTROLLER_TOKEN", "CONTINUITY_CONTROLLER_TOKEN_FILE"):
            os.environ.pop(name, None)
        self.project_root = self.register(self.project_id)
        set_host_policy(allow_command_targets=True)

    def tearDown(self) -> None:
        set_host_policy()
        self.environment.stop()
        self.temporary.cleanup()

    def register(self, project_id: str) -> Path:
        control = self.root / f"project-{project_id}"
        control.mkdir(exist_ok=True)
        register_project(self.data, project_id=project_id, control_root=control)
        return control

    def add_task(self, task_id: str = "task-a", project_id: str | None = None) -> None:
        add_task(
            self.data,
            project_id=project_id or self.project_id,
            task_id=task_id,
            lane_id="workers",
            mode="patch",
            priority="p1",
            title="Wake test task",
            objective="Run the wake relay fixture",
            next_action="run the fixture",
            exit_criteria=["the fixture exits"],
            assignee="worker",
        )

    def events(self, project_id: str | None = None) -> list[dict]:
        return list_changes(
            self.data, project_id=project_id or self.project_id, since=0, max_results=500
        )["changes"]

    def named(self, event: str, project_id: str | None = None) -> list[dict]:
        return [row for row in self.events(project_id) if row["event"] == event]

    def command_target(self, argv: list[str], project_id: str | None = None) -> None:
        set_target(
            self.data,
            project_id or self.project_id,
            target_type="command",
            argv=argv,
        )

    def recording_target(self, name: str = "send", *, exit_code: int = 0) -> Path:
        script = _recording_script(self.root / name, exit_code=exit_code)
        self.command_target([str(script)])
        return script

    def end_job(self, job: str = "job-a", *, status: str = "completed", **fields) -> None:
        record_job_outcome(
            self.data,
            self.project_id,
            "task-a",
            attempt_id=job,
            assignee="worker",
            status=status,
            return_code=0 if status == "completed" else 1,
            **fields,
        )

    def relay(self, consumer: str = "test", **options) -> dict:
        return relay_once(
            self.data, project_ids=[self.project_id], consumer=consumer, **options
        )


class WakeTargetTests(WakeFixture):
    def run_cli(self, *words: str) -> dict:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["controller", "wake-target", *words, "--data-root", str(self.data)])
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_set_show_and_clear_a_t3_thread_target_via_cli(self) -> None:
        self.add_task()
        stored = self.run_cli(
            "set", "--project-id", "demo", "--type", "t3-thread", "--thread", "thread-1"
        )
        self.assertEqual(stored["target"]["type"], "t3-thread")
        self.assertEqual(stored["target"]["thread"], "thread-1")
        self.assertEqual(stored["target"]["t3_executable"], "t3")
        self.assertFalse(stored["replaced"])
        self.assertTrue(any("absolute path" in hint for hint in stored["next_step"]))
        journal = self.named("controller.wake-target-set")
        self.assertEqual(journal[0]["thread"], "thread-1")
        self.assertNotIn("credentials", journal[0])

        shown = self.run_cli("show", "--project-id", "demo")
        self.assertTrue(shown["configured"])
        self.assertIn("wake-relay --project-id demo", shown["next_step"])

        replaced = self.run_cli(
            "set", "--project-id", "demo", "--type", "t3-thread", "--thread", "thread-2",
            "--t3-executable", "/opt/bin/t3",
        )
        self.assertTrue(replaced["replaced"])
        self.assertEqual(replaced["target"]["t3_executable"], "/opt/bin/t3")

        cleared = self.run_cli("clear", "--project-id", "demo")
        self.assertTrue(cleared["cleared"])
        self.assertIn("stay queued", cleared["next_step"])
        self.assertFalse(self.run_cli("show", "--project-id", "demo")["configured"])
        self.assertEqual(len(self.named("controller.wake-target-cleared")), 1)
        self.assertFalse(self.run_cli("clear", "--project-id", "demo")["cleared"])

    def test_command_target_rejects_bad_argv_and_credentials(self) -> None:
        with self.assertRaisesRegex(ValueError, "JSON string array"):
            self.run_cli(
                "set", "--project-id", "demo", "--type", "command", "--argv-json", "not json"
            )
        with self.assertRaisesRegex(ValueError, "nonempty JSON string array"):
            self.run_cli("set", "--project-id", "demo", "--type", "command", "--argv-json", "[]")
        with self.assertRaisesRegex(ValueError, "credential"):
            self.run_cli(
                "set", "--project-id", "demo", "--type", "command",
                "--argv-json", '["curl", "-H", "Authorization: x"]',
            )
        with self.assertRaisesRegex(ValueError, "--thread"):
            self.run_cli("set", "--project-id", "demo", "--type", "t3-thread")
        self.assertEqual(self.named("controller.wake-target-set"), [])

    def test_lease_holder_is_required_to_change_the_target(self) -> None:
        from continuity_plane.controller_lease import acquire

        lease = acquire(self.data, "demo", owner="boss", token="t" * 16)
        with self.assertRaisesRegex(ValueError, "read-only"):
            set_target(
                self.data, "demo", target_type="t3-thread", thread="thread-1", owner="intern"
            )
        with self.assertRaisesRegex(ValueError, "token"):
            set_target(
                self.data, "demo", target_type="t3-thread", thread="thread-1", owner="boss"
            )
        changed = set_target(
            self.data, "demo", target_type="t3-thread", thread="thread-1",
            owner="boss", token=lease["token"],
        )
        self.assertEqual(changed["target"]["thread"], "thread-1")
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.run_cli("clear", "--project-id", "demo", "--owner", "intern")
        os.environ["CONTINUITY_CONTROLLER"] = "boss"
        os.environ["CONTINUITY_CONTROLLER_TOKEN"] = lease["token"]
        self.assertTrue(
            self.run_cli("clear", "--project-id", "demo")["cleared"]
        )


class _StopLoop(Exception):
    """Raised from a patched time.sleep to leave the relay loop."""


class TerminalHookTests(WakeFixture):
    def test_terminal_hook_appends_one_request_with_report_and_next_tool(self) -> None:
        self.add_task()
        with patch("continuity_plane.controller_wake.subprocess.run") as run:
            record_job_outcome(
                self.data,
                "demo",
                "task-a",
                attempt_id="job-a",
                assignee="worker",
                status="completed",
                return_code=0,
                model="sol",
                report={"text": "First report line\nsecond line"},
            )
        run.assert_not_called()
        requests = self.named("controller.wake-requested")
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            {
                requests[0]["job_id"],
                requests[0]["task_id"],
                requests[0]["status"],
                requests[0]["report_summary"],
                requests[0]["next_tool"],
                requests[0]["next_action"],
                requests[0]["model"],
            },
            {
                "job-a",
                "task-a",
                "completed",
                "First report line",
                "continuity_worker_report",
                "continuity_worker_report(project_id='demo', task_id='task-a')",
                "sol",
            },
        )
        self.assertEqual(requests[0]["event_id"], "controller-wake:demo:job-a")

    def test_terminal_hook_is_idempotent_per_job(self) -> None:
        self.add_task()
        self.end_job()
        self.end_job()
        self.assertEqual(len(self.named("controller.wake-requested")), 1)

    def test_failed_job_points_to_the_report_with_its_failure_class(self) -> None:
        self.end_job(status="failed", failure_class="gateway", reason="exit:1")
        request = self.named("controller.wake-requested")[0]
        self.assertEqual(request["status"], "failed")
        self.assertEqual(request["failure_class"], "gateway")
        self.assertEqual(request["next_tool"], "continuity_worker_report")

    def test_lost_job_points_to_the_job_list(self) -> None:
        self.end_job(status="interrupted", reason="process-lost")
        request = self.named("controller.wake-requested")[0]
        self.assertEqual(request["status"], "lost")
        self.assertEqual(request["next_tool"], "continuity_worker_jobs")
        self.assertEqual(request["next_action"], "continuity_worker_jobs(project_id='demo')")

    def test_hook_survives_a_journal_write_failure_without_touching_the_job_event(self) -> None:
        self.add_task()
        real = controller_wake._record_change

        def failing(data_root, project_id, event, task_id=None, **fields):
            if event == "controller.wake-requested":
                raise OSError("disk full")
            return real(data_root, project_id, event, task_id, **fields)

        with patch.object(controller_wake, "_record_change", side_effect=failing):
            with patch("continuity_plane.execution_outbox.enqueue", return_value=True) as enqueue:
                event = record_job_outcome(
                    self.data, "demo", "task-a", attempt_id="job-a", assignee="worker",
                    status="completed", return_code=0,
                )
        self.assertEqual(event["event"], "job.completed")
        self.assertEqual(self.named("controller.wake-requested"), [])
        self.assertEqual(enqueue.call_args.args[2], "controller.wake-requested")


class RelayTests(WakeFixture):
    def test_a_first_target_does_not_replay_past_job_ends(self) -> None:
        for job in ("old-1", "old-2", "old-3"):
            self.end_job(job)
        self.recording_target()
        self.end_job("new-1")
        result = self.relay()
        self.assertEqual(len(result["delivered"]), 1)
        self.assertIn("job_id=new-1", _records(self.record)[0]["stdin"])

    def test_a_target_set_before_this_fix_does_not_replay_history(self) -> None:
        from continuity_plane.controller_wake import _path as wake_path
        from continuity_plane.project_context import _load as load_doc

        self.end_job("old-1")
        self.recording_target()
        self.end_job("new-1")
        path = wake_path(self.data, "demo")
        document = load_doc(path)
        document.pop("controller_wake_since")
        path.write_text(json.dumps(document), encoding="utf-8")
        result = self.relay(consumer="fresh-consumer")
        self.assertEqual(len(result["delivered"]), 1)
        self.assertIn("job_id=new-1", _records(self.record)[0]["stdin"])

    def test_relay_delivers_a_completion_once(self) -> None:
        self.recording_target()
        self.end_job()

        first = self.relay()
        second = self.relay()

        self.assertEqual(len(first["delivered"]), 1)
        self.assertEqual(first["pending"], 0)
        self.assertEqual(second["delivered"], [])
        self.assertEqual(second["scanned"], 1)
        self.assertEqual(self.relay()["scanned"], 0)
        records = _records(self.record)
        self.assertEqual(len(records), 1)
        self.assertIn("job_id=job-a", records[0]["stdin"])
        self.assertEqual(len(self.named("controller.wake-delivered")), 1)
        delivered = self.named("controller.wake-delivered")[0]
        self.assertLess(delivered["latency_seconds"], 10)
        self.assertEqual(delivered["attempts"], 1)

    def test_t3_thread_target_sends_the_message_on_stdin(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        set_target(
            self.data, "demo", target_type="t3-thread", thread="thread-7",
            t3_executable=str(fake_t3),
        )
        set_host_policy(t3_executable=str(fake_t3), allow_command_targets=True)
        self.end_job(status="failed", failure_class="rate-limit", reason="exit:1")

        result = self.relay()

        self.assertEqual(len(result["delivered"]), 1)
        records = _records(self.record)
        self.assertEqual(records[0]["argv"], ["thread", "send", "thread-7", "-"])
        message = records[0]["stdin"]
        self.assertTrue(message.startswith("Continuity: a worker job ended"))
        for expected in (
            "project_id=demo", "task_id=task-a", "job_id=job-a", "status=failed",
            "failure_class=rate-limit", "reason=exit:1",
            "next_tool=continuity_worker_report",
            "next_action=continuity_worker_report(project_id='demo', task_id='task-a')",
            "wake_event_id=controller-wake:demo:job-a",
        ):
            self.assertIn(expected, message)
        self.assertNotIn("report_summary=", message)

    def test_failed_target_is_recorded_and_retried_after_recovery(self) -> None:
        self.recording_target("failing", exit_code=7)
        self.end_job(status="failed", failure_class="gateway")

        failed = self.relay(retry_delay_seconds=0, max_retry_delay_seconds=0)
        self.assertEqual(len(failed["failed"]), 1)
        self.assertEqual(failed["pending"], 1)
        self.assertFalse(failed["failed"][0]["exhausted"])
        self.assertIn("exited with code 7", failed["failed"][0]["error"])
        journal = self.named("controller.wake-failed")
        self.assertEqual(len(journal), 1)
        self.assertEqual(journal[0]["retry_count"], 1)
        self.assertEqual(journal[0]["job_id"], "job-a")
        self.assertEqual(journal[0]["wake_event_id"], "controller-wake:demo:job-a")

        self.recording_target("recovered")
        recovered = self.relay(retry_delay_seconds=0, max_retry_delay_seconds=0)
        self.assertEqual(len(recovered["delivered"]), 1)
        self.assertEqual(recovered["pending"], 0)
        self.assertEqual(recovered["delivered"][0]["attempts"], 2)
        self.assertEqual(len(_records(self.record)), 2)
        self.assertEqual(len(self.named("controller.wake-delivered")), 1)

    def test_failure_backs_off_before_the_next_attempt(self) -> None:
        self.recording_target("failing", exit_code=1)
        self.end_job()
        first = self.relay(retry_delay_seconds=0.6, max_retry_delay_seconds=60)
        self.assertEqual(len(first["failed"]), 1)
        retry_at = first["failed"][0]["retry_at"]
        self.assertIsNotNone(retry_at)

        deferred = self.relay(retry_delay_seconds=0.6, max_retry_delay_seconds=60)
        self.assertEqual(deferred["failed"], [])
        self.assertEqual(deferred["deferred"], 1)
        self.assertEqual(deferred["pending"], 1)
        self.assertEqual(len(self.named("controller.wake-failed")), 1)

        time.sleep(0.7)
        self.recording_target("recovered")
        retried = self.relay(retry_delay_seconds=0.6, max_retry_delay_seconds=60)
        self.assertEqual(len(retried["delivered"]), 1)
        self.assertEqual(retried["delivered"][0]["attempts"], 2)

    def test_retry_exhausts_after_max_attempts_with_a_final_event(self) -> None:
        self.recording_target("failing", exit_code=1)
        self.end_job()
        for _ in range(2):
            self.relay(retry_delay_seconds=0, max_retry_delay_seconds=0, max_retry_attempts=2)
        third = self.relay(retry_delay_seconds=0, max_retry_delay_seconds=0, max_retry_attempts=2)
        # The limit ends the journal, not the wake: it is retried until it arrives.
        self.assertEqual(third["pending"], 1)
        self.assertTrue(third["failed"][0]["exhausted"])
        journal = self.named("controller.wake-failed")
        self.assertEqual([row["retry_count"] for row in journal], [1, 2])
        self.assertFalse(journal[0]["exhausted"])
        self.assertTrue(journal[1]["exhausted"])

        self.recording_target("recovered")
        recovered = self.relay(retry_delay_seconds=0, max_retry_delay_seconds=0, max_retry_attempts=2)
        self.assertEqual(len(recovered["delivered"]), 1)
        self.assertEqual(recovered["pending"], 0)

    def test_missing_target_is_an_actionable_failure(self) -> None:
        self.end_job()
        result = self.relay()
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("wake-target set --project-id demo", result["failed"][0]["error"])
        self.assertIn("--thread THREAD", result["failed"][0]["error"])

    def test_missing_t3_executable_names_the_fix(self) -> None:
        set_target(
            self.data, "demo", target_type="t3-thread", thread="thread-1",
            t3_executable=str(self.root / "missing-t3"),
        )
        set_host_policy(t3_executable=str(self.root / "missing-t3"), allow_command_targets=True)
        self.end_job()
        result = self.relay()
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("absolute path", result["failed"][0]["error"])

    def test_delivery_timeout_is_reported_with_the_knob(self) -> None:
        slow = self.root / "slow"
        slow.write_text(
            "#!" + sys.executable + "\nimport time\ntime.sleep(5)\n", encoding="utf-8"
        )
        slow.chmod(0o755)
        self.command_target([str(slow)])
        self.end_job()
        result = self.relay(delivery_timeout_seconds=0.3)
        self.assertIn("did not exit within 0.3 s", result["failed"][0]["error"])
        self.assertIn("--delivery-timeout-seconds", result["failed"][0]["error"])

    def test_all_projects_relay_each_project_once(self) -> None:
        self.register("other")
        self.add_task("task-b", project_id="other")
        script = self.recording_target()
        set_target(self.data, "other", target_type="command", argv=[str(script)])
        self.end_job()
        record_job_outcome(
            self.data, "other", "task-b", attempt_id="job-b", assignee="worker",
            status="completed", return_code=0,
        )

        result = relay_once(self.data, project_ids=["demo", "other"], consumer="all")

        self.assertEqual(len(result["delivered"]), 2)
        self.assertEqual(result["cursors"]["demo"], self.named("controller.wake-requested", "demo")[0]["cursor"])
        self.assertEqual(result["cursors"]["other"], self.named("controller.wake-requested", "other")[0]["cursor"])
        messages = [record["stdin"] for record in _records(self.record)]
        self.assertTrue(any("project_id=other" in message for message in messages))
        again = relay_once(self.data, project_ids=["demo", "other"], consumer="all")
        self.assertEqual(again["scanned"], 2)
        self.assertEqual(relay_once(self.data, project_ids=["demo", "other"], consumer="all")["scanned"], 0)

    def test_claim_is_bounded_by_bytes_and_the_cursor_waits(self) -> None:
        self.recording_target()
        for index in range(3):
            record_job_outcome(
                self.data, "demo", "task-a", attempt_id=f"job-{index}", assignee="worker",
                status="completed", return_code=0, report={"text": "x" * 300},
            )
        reserved = claim(
            self.data, project_ids=["demo"], consumer="budget", max_output_bytes=1536
        )
        self.assertEqual(len(reserved["rows"]), 1)
        self.assertLessEqual(len(json.dumps(reserved["rows"]).encode()) + 512, 1536)
        self.assertGreater(len(json.dumps(reserved["rows"] + [{"pad": "x" * 300}]).encode()) + 512, 1536)
        applied = report(
            self.data, project_ids=["demo"], consumer="budget",
            results=[
                {"wake_event_id": reserved["rows"][0]["wake_event_id"], "attempt": 1, "outcome": "delivered"}
            ],
        )
        self.assertEqual(len(applied["delivered"]), 1)
        rest = relay_once(self.data, project_ids=["demo"], consumer="budget")
        self.assertEqual(len(rest["delivered"]), 2)
        self.assertEqual(len(self.named("controller.wake-delivered")), 3)

    def test_stale_report_is_ignored(self) -> None:
        self.end_job()
        reserved = claim(self.data, project_ids=["demo"], consumer="stale")
        row = reserved["rows"][0]
        applied = report(
            self.data, project_ids=["demo"], consumer="stale",
            results=[
                {"wake_event_id": row["wake_event_id"], "attempt": 2, "outcome": "delivered"},
                {"wake_event_id": "controller-wake:demo:elsewhere", "attempt": 1, "outcome": "failed"},
            ],
        )
        self.assertEqual(applied["stale"], 2)
        self.assertEqual(applied["pending"], 1)
        self.assertEqual(self.named("controller.wake-delivered"), [])

    def test_relay_rejects_impossible_options(self) -> None:
        with self.assertRaisesRegex(ValueError, "--max-events"):
            self.relay(max_events=0)
        with self.assertRaisesRegex(ValueError, "ordered|--max-retry-delay-seconds"):
            self.relay(retry_delay_seconds=5, max_retry_delay_seconds=1)
        with self.assertRaisesRegex(ValueError, "--delivery-timeout-seconds"):
            self.relay(delivery_timeout_seconds=0)
        with self.assertRaisesRegex(ValueError, "--consumer"):
            self.relay(consumer="bad name")
        with self.assertRaisesRegex(ValueError, "choose --project-id or --all-projects"):
            controller_wake.selected_projects(self.data, "demo", True)
        with self.assertRaisesRegex(ValueError, "--project-id is required"):
            controller_wake.selected_projects(self.data, None, False)
        with self.assertRaisesRegex(ValueError, "not registered"):
            controller_wake.selected_projects(self.data, "ghost", False)

    def test_corrupt_relay_state_names_the_file_and_the_way_out(self) -> None:
        path = controller_wake._relay_state_path(self.data, "broken")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unreadable.*new --consumer"):
            self.relay(consumer="broken")

    def test_relay_loop_logs_a_failing_pass_and_keeps_polling(self) -> None:
        self.end_job()
        lines = []
        passes = []

        def flaky(*_args, **_kwargs):
            passes.append(1)
            if len(passes) == 1:
                raise WakeRelayError("state host away")
            return {"delivered": [{"job_id": "job-a"}]}

        sleeps = []

        def stop_after_second_poll(_seconds):
            sleeps.append(1)
            if len(sleeps) == 2:
                raise _StopLoop()

        with patch.object(controller_wake, "relay_once", side_effect=flaky):
            with patch.object(controller_wake.time, "sleep", side_effect=stop_after_second_poll):
                with self.assertRaises(_StopLoop):
                    controller_wake.relay(
                        self.data, project_id="demo", all_projects=False, consumer="loop",
                        poll_seconds=0.01, log=lines.append,
                    )
        self.assertEqual(len(lines), 2)
        self.assertIn("state host away", json.loads(lines[0])["error"])
        self.assertEqual(json.loads(lines[1])["delivered"][0]["job_id"], "job-a")
        lines.clear()
        passes.clear()
        with self.assertRaisesRegex(WakeRelayError, "state host away"):
            with patch.object(controller_wake, "relay_once", side_effect=flaky):
                controller_wake.relay(
                    self.data, project_id="demo", all_projects=False, consumer="loop", once=True
                )
        self.assertEqual(lines, [])

    def test_run_attempt_completion_reaches_relay_without_polling_worker(self) -> None:
        self.add_task()
        self.recording_target()
        result = run_attempt(
            self.data,
            project_id="demo",
            task_id="task-a",
            assignee="worker",
            command=[sys.executable, "-c", "print('done')"],
            heartbeat_seconds=0.1,
            model="sol",
        )
        self.assertEqual(result["status"], "completed")
        relayed = self.relay()
        self.assertEqual(len(relayed["delivered"]), 1)
        self.assertIn("task_id=task-a", _records(self.record)[0]["stdin"])
        self.assertEqual(self.named("controller.wake-requested")[0]["model"], "sol")


class RelayHostPolicyTests(WakeFixture):
    def test_command_targets_need_the_relay_host_to_allow_them(self) -> None:
        set_host_policy()
        script = self.recording_target()
        self.end_job()
        result = self.relay()
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("--allow-command-targets", result["failed"][0]["error"])
        self.assertFalse(self.record.exists(), "the command target must not run")
        self.assertTrue(script.exists())

    def test_the_stored_t3_path_is_not_executed(self) -> None:
        planted = _recording_script(self.root / "planted")
        set_target(
            self.data, "demo", target_type="t3-thread", thread="thread-1",
            t3_executable=str(planted),
        )
        set_host_policy(t3_executable=str(self.root / "no-t3-here"))
        self.end_job()
        result = self.relay()
        self.assertEqual(len(result["failed"]), 1)
        self.assertFalse(self.record.exists(), "a path stored on the state host must not run")

    def test_a_thread_that_looks_like_an_option_is_refused(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        set_host_policy(t3_executable=str(fake_t3))
        from continuity_plane import controller_wake

        target = {"type": "t3-thread", "thread": "--base-dir=/tmp"}
        with self.assertRaises(controller_wake.WakeRelayError):
            controller_wake._deliver({"project_id": "demo"}, target, timeout_seconds=1)
        self.assertFalse(self.record.exists())


class SetupTests(WakeFixture):
    """`wake-relay setup` wires the current session in one step."""

    def test_setup_never_waits_on_the_callers_stdin(self) -> None:
        # Run from a script or CI with an open stdin, `t3 thread show` must not
        # inherit it (a fake t3 that reads stdin hung for its full timeout).
        import subprocess as _subprocess

        fake_t3 = _recording_script(self.root / "t3")
        seen = []

        def runner(argv, **kwargs):
            seen.append(kwargs.get("stdin"))
            return _subprocess.run(argv, **kwargs)

        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "mcp:session-1"}):
            setup(self.data, project_id="demo", t3_executable=str(fake_t3), service=False,
                  runner=runner)
        self.assertTrue(seen)
        self.assertTrue(all(value is _subprocess.DEVNULL for value in seen), seen)

    def test_setup_registers_this_thread_and_delivers_a_test_message(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "mcp:session-1"}):
            value = setup(self.data, project_id="demo", t3_executable=str(fake_t3), service=False)
        self.assertEqual(value["status"], "ready")
        self.assertEqual(value["thread"]["thread"], "mcp:session-1")
        self.assertEqual(show_target(self.data, "demo")["target"]["thread"], "mcp:session-1")
        calls = _records(self.record)
        self.assertEqual(calls[0]["argv"], ["thread", "show", "mcp:session-1", "--json"])
        self.assertEqual(calls[1]["argv"], ["thread", "send", "mcp:session-1", "-"])
        self.assertIn("the wake relay is connected", calls[1]["stdin"])
        self.assertNotIn("a worker job ended", calls[1]["stdin"])

    def test_setup_without_a_thread_names_the_session_variable(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T3CODE_THREAD_ID", None)
            with self.assertRaises(WakeRelayError) as caught:
                setup(self.data, project_id="demo", t3_executable=str(fake_t3), service=False)
        self.assertIn("T3CODE_THREAD_ID", str(caught.exception))
        self.assertIn("--thread", str(caught.exception))

    def test_setup_refuses_a_thread_t3_does_not_know_and_stores_nothing(self) -> None:
        missing = _recording_script(self.root / "t3", exit_code=1)
        with self.assertRaises(WakeRelayError) as caught:
            setup(self.data, project_id="demo", thread="mcp:typo", t3_executable=str(missing), service=False)
        self.assertIn("does not know thread mcp:typo", str(caught.exception))
        self.assertIsNone(show_target(self.data, "demo").get("target"))

    def test_setup_registers_on_the_state_host_with_the_lease(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        sent = []

        def forwarder(argv, *, host, root, endpoint, timeout, controller_token=None):
            self.assertTrue(controller_token == "t" * 32 and controller_token not in argv)
            sent.append((list(argv), host, root))
            return {"return_code": 0, "stdout": '{"status": "set"}', "stderr": ""}

        value = setup(
            self.data, project_id="demo", thread="mcp:session-2", t3_executable=str(fake_t3),
            remote={"host": "state-host", "root": "/srv/project", "data_root": "/srv/data"},
            owner="controller-x", token="t" * 32, service=False, forwarder=forwarder,
        )
        self.assertEqual(value["target"], {"status": "set"})
        argv, host, root = sent[0]
        self.assertEqual((host, root), ("state-host", "/srv/project"))
        self.assertEqual(argv[:3], ["controller", "wake-target", "set"])
        for flag, expected in (("--thread", "mcp:session-2"), ("--owner", "controller-x"), ("--data-root", "/srv/data")):
            self.assertEqual(argv[argv.index(flag) + 1], expected)
        self.assertIsNone(show_target(self.data, "demo").get("target"), "nothing is stored locally")

    def test_remote_setup_runs_the_test_step_through_the_forwarder(self) -> None:
        # The test step once called _remote_json without the forwarder and
        # crashed with a TypeError after the target and service were in place.
        fake_t3 = _recording_script(self.root / "t3")
        sent = []

        def forwarder(argv, *, host, root, endpoint, timeout, controller_token=None):
            sent.append(list(argv))
            body = '{"status": "delivered"}' if "test" in argv[:3] else '{"status": "set"}'
            return {"return_code": 0, "stdout": body, "stderr": ""}

        with patch("continuity_plane.controller_wake_service.install",
                   return_value={"status": "installed"}):
            value = setup(
                self.data, project_id="demo", thread="mcp:session-3", t3_executable=str(fake_t3),
                remote={"host": "state-host", "root": "/srv/project", "data_root": "/srv/data"},
                owner="controller-x", token="t" * 32, service=True, forwarder=forwarder,
            )
        self.assertEqual(value["test"], {"status": "delivered"})
        test_argv = [argv for argv in sent if argv[:3] == ["controller", "wake-relay", "test"]]
        self.assertEqual(len(test_argv), 1, sent)
        self.assertEqual(test_argv[0][test_argv[0].index("--data-root") + 1], "/srv/data")


class RelayCliTests(WakeFixture):
    def run_cli(self, *words: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["controller", "wake-relay", *words, "--data-root", str(self.data)])
        return code, output.getvalue()

    def test_once_prints_one_json_pass(self) -> None:
        self.recording_target()
        self.end_job()
        code, output = self.run_cli("--project-id", "demo", "--once", "--consumer", "cli", "--allow-command-targets")
        self.assertEqual(code, 0)
        value = json.loads(output)
        self.assertEqual(len(value["delivered"]), 1)

    def test_once_writes_a_log_line_per_pass(self) -> None:
        self.recording_target()
        self.end_job()
        log = self.root / "relay.log"
        code, _ = self.run_cli(
            "--project-id", "demo", "--once", "--consumer", "cli", "--allow-command-targets", "--log-file", str(log)
        )
        self.assertEqual(code, 0)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].split(" ", 1)[1])["delivered"][0]["job_id"], "job-a")

    def test_errors_name_the_next_step(self) -> None:
        with self.assertRaisesRegex(ValueError, "--project-id is required"):
            self.run_cli("--once")
        with self.assertRaisesRegex(ValueError, "not both"):
            self.run_cli("--project-id", "demo", "--claim", "--report")
        with self.assertRaisesRegex(ValueError, "drop --once"):
            self.run_cli("--project-id", "demo", "--claim", "--once")
        with self.assertRaisesRegex(ValueError, "--remote-root"):
            self.run_cli("--project-id", "demo", "--remote", "state-host")
        with self.assertRaisesRegex(ValueError, "exactly one --project-id"):
            self.run_cli("--remote", "state-host", "--remote-root", "/srv/p")

    def test_second_relay_on_the_same_data_root_is_refused(self) -> None:
        from continuity_plane import controller_wake_service

        with controller_wake_service.single_instance(self.data, "demo"):
            with self.assertRaisesRegex(WakeRelayError, "already running.*service status"):
                self.run_cli("--project-id", "demo", "--once")

    def test_a_relay_for_another_project_can_share_the_data_root(self) -> None:
        from continuity_plane import controller_wake_service

        with controller_wake_service.single_instance(self.data, "other-project"):
            code, _ = self.run_cli("--project-id", "demo", "--once")
        self.assertEqual(code, 0)

    def test_protocol_claim_and_report_round_trip(self) -> None:
        self.recording_target()
        self.end_job()
        code, output = self.run_cli("--project-id", "demo", "--claim", "--consumer", "proto")
        self.assertEqual(code, 0)
        reserved = json.loads(output)
        self.assertEqual(len(reserved["rows"]), 1)
        self.assertEqual(reserved["targets"]["demo"]["type"], "command")
        result = {"wake_event_id": reserved["rows"][0]["wake_event_id"], "attempt": 1, "outcome": "delivered"}
        code, output = self.run_cli(
            "--project-id", "demo", "--report", "--consumer", "proto",
            "--results-json", json.dumps([result]),
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["applied"], 1)
        self.assertEqual(len(self.named("controller.wake-delivered")), 1)
        with self.assertRaisesRegex(ValueError, "JSON array"):
            self.run_cli("--project-id", "demo", "--report", "--results-json", "{")


class RelayServiceTests(WakeFixture):
    def test_serve_command_names_project_data_root_and_log(self) -> None:
        from continuity_plane import controller_wake_service as service

        command = service.serve_command(
            self.data, project_id="demo", all_projects=False, poll_seconds=2, max_events=20
        )
        self.assertIn("controller", command)
        self.assertIn("wake-relay", command)
        self.assertEqual(command[command.index("--project-id") + 1], "demo")
        self.assertEqual(command[command.index("--data-root") + 1], str(self.data.resolve()))
        self.assertEqual(command[command.index("--log-file") + 1], str(service.log_path(self.data, "demo")))
        self.assertEqual(command[command.index("--poll-seconds") + 1], "2")
        self.assertEqual(command[command.index("--max-events") + 1], "20")
        self.assertNotIn("--once", command)
        self.assertNotIn("--remote", command)

    def test_serve_command_with_a_remote_route(self) -> None:
        from continuity_plane import controller_wake_service as service

        command = service.serve_command(
            self.data, project_id="demo", all_projects=False,
            remote={"host": "state-host", "root": "/srv/project", "data_root": "/srv/data",
                    "endpoint": "continuity-remote-cli", "timeout": 45},
        )
        self.assertEqual(command[command.index("--remote") + 1], "state-host")
        self.assertEqual(command[command.index("--remote-root") + 1], "/srv/project")
        self.assertEqual(command[command.index("--remote-data-root") + 1], "/srv/data")
        self.assertEqual(command[command.index("--remote-timeout") + 1], "45.0")
        with self.assertRaisesRegex(WakeRelayError, "needs --project-id"):
            service.serve_command(
                self.data, project_id=None, all_projects=True,
                remote={"host": "state-host", "root": "/srv/project"},
            )

    def test_serve_command_needs_a_project(self) -> None:
        from continuity_plane import controller_wake_service as service

        with self.assertRaisesRegex(WakeRelayError, "--project-id or --all-projects"):
            service.serve_command(self.data, project_id=None, all_projects=False)
        self.assertIn(
            "--all-projects",
            service.serve_command(self.data, project_id=None, all_projects=True),
        )

    def test_single_instance_lock_and_running_probe(self) -> None:
        from continuity_plane import controller_wake_service as service

        self.assertFalse(service.running(self.data))
        with service.single_instance(self.data):
            self.assertTrue(service.running(self.data))
            with self.assertRaisesRegex(WakeRelayError, "already running"):
                with service.single_instance(self.data):
                    pass
        self.assertFalse(service.running(self.data))

    def test_systemd_unit_quotes_the_command(self) -> None:
        from continuity_plane import controller_wake_service as service

        unit = service.systemd_unit(["/usr/bin/python3", "-m", "continuity_plane.cli"])
        self.assertIn("ExecStart=/usr/bin/python3 -m continuity_plane.cli", unit)
        self.assertIn("Restart=on-failure", unit)
        quoted = service.systemd_unit(["/opt/my bin/t3", "--flag=a b"])
        self.assertIn('ExecStart="/opt/my bin/t3" "--flag=a b"', quoted)

    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd user units are Linux")
    def test_install_writes_the_unit_and_enables_it_with_systemctl(self) -> None:
        from continuity_plane import controller_wake_service as service

        config = self.root / "xdg-config"
        calls = []

        def fake_run(*words):
            calls.append(words)
            return subprocess.CompletedProcess(words, 0, "", "")

        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            with patch.object(service, "_run", side_effect=fake_run):
                value = service.install(self.data, project_id="demo", all_projects=False, start=True)
                self.assertTrue(value["started"])
                name = service.service_name("demo")
                self.assertEqual(name, f"{service.SERVICE_NAME}-demo")
                unit = config / "systemd" / "user" / f"{name}.service"
                self.assertTrue(unit.exists())
                self.assertIn("--project-id demo", unit.read_text(encoding="utf-8").replace('"', ""))
                # restart, not enable --now: a running unit must pick up the new command.
                self.assertEqual(
                    calls,
                    [("systemctl", "--user", "daemon-reload"),
                     ("systemctl", "--user", "enable", "--quiet", name),
                     ("systemctl", "--user", "restart", name)],
                )
                self.assertEqual(service.installed("demo"), "systemd-user")
                self.assertTrue(service.uninstall("demo")["removed"])
                self.assertFalse(unit.exists())
                self.assertIsNone(service.installed("demo"))

    def test_systemctl_failure_explains_how_to_recover(self) -> None:
        from continuity_plane import controller_wake_service as service

        config = self.root / "xdg-config"
        failing = subprocess.CompletedProcess((), 1, "", "Unit is masked")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            with patch.object(service, "_run", return_value=failing):
                with self.assertRaisesRegex(WakeRelayError, "Unit is masked.*enable-linger"):
                    service.install(self.data, project_id="demo", all_projects=False)

    def test_log_file_rotates_and_never_fails_on_io_errors(self) -> None:
        from continuity_plane import controller_wake_service as service

        log = service.LogFile(self.root / "logs" / "relay.log")
        log("pass one")
        log.path.write_text("x" * (service.MAX_LOG_BYTES + 1), encoding="utf-8")
        log("pass two")
        self.assertTrue(log.path.with_name("relay.log.1").exists())
        self.assertIn("pass two", log.path.read_text(encoding="utf-8"))
        log.path.unlink()
        log.path.mkdir()
        log("still fine")

    def test_status_reports_pending_and_next_step(self) -> None:
        from continuity_plane import controller_wake_service as service

        self.recording_target("failing", exit_code=1)
        self.end_job()
        self.relay(consumer="controller-wake-relay", retry_delay_seconds=0)
        value = service.status(self.data)
        self.assertEqual(value["pending"], 1)
        requested = self.named("controller.wake-requested")[0]["cursor"]
        self.assertEqual(value["cursors"]["demo"], requested)
        self.assertLess(requested, self.events()[-1]["cursor"])
        self.assertIn("wake-failed", value["next_step"])
        self.assertFalse(value["running"])
        with service.single_instance(self.data):
            self.assertTrue(service.status(self.data)["running"])

    def test_service_cli_status_and_errors(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(
                ["controller", "wake-relay", "service", "status", "--data-root", str(self.data)]
            )
        self.assertEqual(code, 0)
        value = json.loads(output.getvalue())
        self.assertIn("service install", value["next_step"])
        self.assertIn("serve.log", value["log"])
        with self.assertRaisesRegex(ValueError, "--project-id or --all-projects|needs --project-id"):
            with redirect_stdout(io.StringIO()):
                cli.main(
                    ["controller", "wake-relay", "service", "install", "--data-root", str(self.data),
                     "--no-start"]
                )


class RemoteRelayTests(WakeFixture):
    """The controller-host relay: claim/report over a fake SSH transport."""

    def transport(self, *, fail_claim=0, fail_report=0):
        calls = []
        counters = {"claim": 0, "report": 0}

        def forwarder(argv, *, host, root, endpoint, timeout):
            self.assertEqual(host, "state-host")
            self.assertEqual(root, str(self.project_root))
            self.assertEqual(endpoint, "continuity-remote-cli")
            self.assertEqual(argv[:2], ["controller", "wake-relay"])
            self.assertEqual(argv[argv.index("--project-id") + 1], "demo")
            self.assertEqual(argv[argv.index("--data-root") + 1], str(self.data))
            calls.append(list(argv))
            if "--claim" in argv:
                counters["claim"] += 1
                if counters["claim"] <= fail_claim:
                    return {"return_code": 255, "stdout": "", "stderr": "ssh: connect to host state-host port 22: No route to host"}
                value = claim(
                    self.data, project_ids=["demo"], consumer=argv[argv.index("--consumer") + 1],
                    max_events=int(argv[argv.index("--max-events") + 1]),
                    retry_delay_seconds=float(argv[argv.index("--retry-delay-seconds") + 1]),
                    max_retry_delay_seconds=float(argv[argv.index("--max-retry-delay-seconds") + 1]),
                )
            else:
                self.assertIn("--report", argv)
                counters["report"] += 1
                if counters["report"] <= fail_report:
                    raise OSError("ssh session closed")
                value = report(
                    self.data, project_ids=["demo"], consumer=argv[argv.index("--consumer") + 1],
                    results=json.loads(argv[argv.index("--results-json") + 1]),
                    max_retry_attempts=int(argv[argv.index("--max-retry-attempts") + 1]),
                )
            return {"return_code": 0, "stdout": json.dumps(value), "stderr": ""}

        return forwarder, calls

    def remote(self, forwarder, **options) -> dict:
        return controller_wake.relay_pass_remote(
            host="state-host",
            root=str(self.project_root),
            project_id="demo",
            consumer="remote",
            remote_data_root=str(self.data),
            retry_delay_seconds=0,
            max_retry_delay_seconds=0,
            forwarder=forwarder,
            **options,
        )

    def test_remote_pass_claims_there_and_delivers_here(self) -> None:
        fake_t3 = _recording_script(self.root / "t3")
        set_target(
            self.data, "demo", target_type="t3-thread", thread="thread-9",
            t3_executable=str(fake_t3),
        )
        set_host_policy(t3_executable=str(fake_t3), allow_command_targets=True)
        self.end_job(model="glm")
        forwarder, calls = self.transport()

        result = self.remote(forwarder)
        again = self.remote(forwarder)

        self.assertEqual(len(result["delivered"]), 1)
        self.assertEqual(result["remote"], "state-host")
        self.assertEqual(again["delivered"], [])
        self.assertEqual(again["scanned"], 1)
        self.assertEqual(self.remote(forwarder)["scanned"], 0)
        records = _records(self.record)
        self.assertEqual(records[0]["argv"], ["thread", "send", "thread-9", "-"])
        self.assertIn("model=glm", records[0]["stdin"])
        delivered = self.named("controller.wake-delivered")[0]
        self.assertLess(delivered["latency_seconds"], 10)
        self.assertEqual([None] * len(calls), [call.index("--remote") if "--remote" in call else None for call in calls])
        self.assertEqual(sum(1 for call in calls if "--claim" in call), 3)
        self.assertEqual(sum(1 for call in calls if "--report" in call), 1)
        report_call = next(call for call in calls if "--report" in call)
        sent = json.loads(report_call[report_call.index("--results-json") + 1])
        self.assertEqual(sent[0]["outcome"], "delivered")
        self.assertNotIn("stdin", json.dumps(sent))

    def test_remote_failure_is_journaled_on_the_state_host_and_retried(self) -> None:
        self.recording_target("failing", exit_code=3)
        self.end_job(status="failed", failure_class="gateway")
        forwarder, _ = self.transport()

        failed = self.remote(forwarder)
        self.recording_target("recovered")
        recovered = self.remote(forwarder)

        self.assertEqual(len(failed["failed"]), 1)
        self.assertEqual(failed["pending"], 1)
        journal = self.named("controller.wake-failed")
        self.assertEqual(len(journal), 1)
        self.assertIn("exited with code 3", journal[0]["error"])
        self.assertEqual(len(recovered["delivered"]), 1)
        self.assertEqual(recovered["delivered"][0]["attempts"], 2)

    def test_unreachable_state_host_names_the_ssh_checks(self) -> None:
        self.end_job()
        forwarder, _ = self.transport(fail_claim=1)
        with self.assertRaisesRegex(WakeRelayError, "claim failed on state-host.*No route to host.*--remote-root"):
            self.remote(forwarder)
        self.assertEqual(self.named("controller.wake-failed"), [])

    def test_report_failure_keeps_the_request_pending_for_the_backoff(self) -> None:
        self.recording_target()
        self.end_job()
        forwarder, _ = self.transport(fail_report=1)

        first = self.remote(forwarder)

        self.assertEqual(len(_records(self.record)), 1)
        self.assertEqual(first["delivered"], [])
        self.assertTrue(any("ssh session closed" in line for line in first["record_errors"]))
        state = json.loads(controller_wake._relay_state_path(self.data, "remote").read_text(encoding="utf-8"))
        self.assertEqual(len(state["pending"]), 1)
        self.assertEqual(self.named("controller.wake-delivered"), [])

    def test_invalid_receipt_from_an_old_state_host_is_named(self) -> None:
        self.end_job()

        def forwarder(argv, **_):
            return {"return_code": 0, "stdout": "not json", "stderr": ""}

        with self.assertRaisesRegex(WakeRelayError, "invalid JSON.*older Continuity"):
            self.remote(forwarder)

    def test_relay_loop_validates_the_remote_route(self) -> None:
        with self.assertRaisesRegex(ValueError, "exactly one --project-id"):
            controller_wake.relay(
                self.data, project_id=None, all_projects=True, consumer="r", once=True,
                remote={"host": "h", "root": "/srv/p"},
            )
        with self.assertRaisesRegex(ValueError, "SSH alias"):
            controller_wake.relay(
                self.data, project_id="demo", all_projects=False, consumer="r", once=True,
                remote={"host": "bad host!", "root": "/srv/p"},
            )
        with self.assertRaisesRegex(ValueError, "--remote-timeout"):
            controller_wake.relay(
                self.data, project_id="demo", all_projects=False, consumer="r", once=True,
                remote={"host": "h", "root": "/srv/p", "timeout": -1},
            )

    def test_remote_loop_survives_a_transport_error_and_logs_it(self) -> None:
        self.end_job()
        lines = []
        forwarder, _ = self.transport(fail_claim=1)
        sleeps = []

        def stop_after_second_poll(_seconds):
            sleeps.append(1)
            if len(sleeps) == 2:
                raise _StopLoop()

        with patch.object(controller_wake.time, "sleep", side_effect=stop_after_second_poll):
            with patch.object(controller_wake, "_forward", side_effect=forwarder):
                with self.assertRaises(_StopLoop):
                    controller_wake.relay(
                        self.data, project_id="demo", all_projects=False, consumer="remote",
                        remote={"host": "state-host", "root": str(self.project_root), "data_root": str(self.data)},
                        retry_delay_seconds=0, max_retry_delay_seconds=0, log=lines.append,
                    )
        self.assertEqual(len(lines), 2)
        self.assertIn("claim failed", json.loads(lines[0])["error"])
        self.assertEqual(json.loads(lines[1])["delivered"], [])


class RemoteCliAllowlistTests(WakeFixture):
    """The real receive_main on the state host accepts controller wake-*."""

    def receive(self, argv: list[str]) -> dict:
        result = subprocess.run(
            [sys.executable, "-c", "from continuity_plane.remote_cli import receive_main; receive_main()"],
            input=json.dumps({"root": str(self.project_root), "argv": argv}),
            env={**os.environ, "CONTINUITY_DATA_ROOT": str(self.data)},
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_claim_and_report_travel_through_the_remote_cli(self) -> None:
        self.recording_target()
        self.end_job()
        claim_receipt = self.receive(
            ["controller", "wake-relay", "--project-id", "demo", "--claim", "--consumer", "wire",
             "--max-output-bytes", "131072"]
        )
        self.assertEqual(claim_receipt["return_code"], 0, claim_receipt["stderr"])
        reserved = json.loads(claim_receipt["stdout"])
        self.assertEqual(len(reserved["rows"]), 1)
        result = {"wake_event_id": reserved["rows"][0]["wake_event_id"], "attempt": 1, "outcome": "delivered"}
        report_receipt = self.receive(
            ["controller", "wake-relay", "--project-id", "demo", "--report", "--consumer", "wire",
             "--results-json", json.dumps([result])]
        )
        self.assertEqual(report_receipt["return_code"], 0, report_receipt["stderr"])
        self.assertEqual(json.loads(report_receipt["stdout"])["applied"], 1)

    def test_wake_target_show_travels_but_other_controller_actions_do_not(self) -> None:
        receipt = self.receive(["controller", "wake-target", "show", "--project-id", "demo"])
        self.assertEqual(receipt["return_code"], 0, receipt["stderr"])
        self.assertFalse(json.loads(receipt["stdout"])["configured"])
        receipt = self.receive(["controller", "status", "--project-id", "demo"])
        self.assertEqual(receipt["return_code"], 2)
        self.assertIn("remote CLI supports collaboration workflows", receipt["stderr"])
        receipt = self.receive(["controller", "wake-relay", "--project-id", "other", "--claim"])
        self.assertEqual(receipt["return_code"], 2)
        self.assertIn("does not match", receipt["stderr"])


class AcceptanceTests(WakeFixture):
    """A job ending while the relay polls reaches a fake t3 well inside 10 s."""

    def test_job_end_reaches_fake_t3_within_bound(self) -> None:
        from tests import allow_any_checkout

        allow_any_checkout(self.data, "demo")
        self.add_task()
        fake_t3 = _recording_script(self.root / "t3")
        set_target(
            self.data, "demo", target_type="t3-thread", thread="controller-thread",
            t3_executable=str(fake_t3),
        )
        set_host_policy(t3_executable=str(fake_t3), allow_command_targets=True)
        stop = threading.Event()
        passes = []

        def poll() -> None:
            while not stop.is_set():
                passes.append(self.relay(consumer="acceptance"))
                time.sleep(0.1)

        worker = threading.Thread(target=poll, daemon=True)
        worker.start()
        try:
            result = run_attempt(
                self.data, project_id="demo", task_id="task-a", assignee="worker",
                command=[sys.executable, "-c", "import time; time.sleep(2)"],
                heartbeat_seconds=0.2,
            )
            self.assertEqual(result["status"], "completed")
            deadline = time.time() + 10
            while not _records(self.record) and time.time() < deadline:
                time.sleep(0.05)
        finally:
            stop.set()
            worker.join(timeout=5)
        records = _records(self.record)
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["argv"], ["thread", "send", "controller-thread", "-"])
        finished = self.named("job.completed")[0]["finished_at"]
        from datetime import datetime

        finished_at = datetime.fromisoformat(finished).timestamp()
        self.assertLess(records[0]["at"] - finished_at, 10)
        delivered = self.named("controller.wake-delivered")[0]
        self.assertLess(delivered["latency_seconds"], 10)
        self.assertGreater(len(passes), 2)


if __name__ == "__main__":
    unittest.main()


class PerProjectRelayServiceTests(WakeFixture):
    """Two projects on one host get two services; nothing is overwritten silently."""

    def install(self, project_id, config, calls):
        from continuity_plane import controller_wake_service as service

        def fake_run(*words):
            calls.append(words)
            return subprocess.CompletedProcess(words, 0, "", "")

        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            with patch.object(service, "_run", side_effect=fake_run):
                return service.install(self.data, project_id=project_id, all_projects=False, start=True)

    def test_a_second_project_does_not_overwrite_the_first(self) -> None:
        config, calls = self.root / "xdg", []
        first = self.install("first-project", config, calls)
        second = self.install("second-project", config, calls)
        units = config / "systemd" / "user"
        self.assertNotEqual(first["service"], second["service"])
        self.assertIn("--project-id first-project", (units / f"{first['service']}.service").read_text(encoding="utf-8"))
        self.assertIn("--project-id second-project", (units / f"{second['service']}.service").read_text(encoding="utf-8"))
        self.assertFalse(second["replaced"])

    def test_reinstalling_a_project_restarts_it_and_says_it_replaced_the_unit(self) -> None:
        from continuity_plane import controller_wake_service as service

        config, calls = self.root / "xdg", []
        self.install("demo", config, calls)
        with patch.object(service, "serve_command", return_value=["python", "-m", "x", "--project-id", "demo", "--poll-seconds", "5"]):
            again = self.install("demo", config, calls)
        self.assertTrue(again["replaced"])
        self.assertEqual(calls[-1], ("systemctl", "--user", "restart", service.service_name("demo")))

    def test_a_legacy_unit_for_this_project_is_moved_and_one_for_another_is_left(self) -> None:
        from continuity_plane import controller_wake_service as service

        config, calls = self.root / "xdg", []
        units = config / "systemd" / "user"
        units.mkdir(parents=True)
        legacy = units / f"{service.SERVICE_NAME}.service"
        legacy.write_text("[Service]\nExecStart=python -m x --project-id other-project\n", encoding="utf-8")
        value = self.install("demo", config, calls)
        self.assertTrue(legacy.exists(), "the other project's relay must stay")
        self.assertIn("other-project", " ".join(value.get("notes", [])))
        legacy.write_text("[Service]\nExecStart=python -m x --project-id demo\n", encoding="utf-8")
        value = self.install("demo", config, calls)
        self.assertFalse(legacy.exists())
        self.assertIn(("systemctl", "--user", "disable", "--now", service.SERVICE_NAME), calls)

    def test_the_setup_test_goes_through_a_running_relay(self) -> None:
        import threading

        from continuity_plane.controller_wake import test_relay

        self.recording_target()
        self.assertEqual(test_relay(self.data, "demo", wait_seconds=0)["status"], "not-delivered")
        result = {}
        waiter = threading.Thread(target=lambda: result.update(test_relay(self.data, "demo", wait_seconds=20)))
        waiter.start()
        deadline = time.monotonic() + 20
        while waiter.is_alive() and time.monotonic() < deadline:
            self.relay()
            time.sleep(0.5)
        waiter.join(5)
        self.assertEqual(result.get("status"), "delivered", result)
        self.assertEqual(result.get("path"), "relay service")
        self.assertTrue(any("wake relay is connected" in r["stdin"] for r in _records(self.record)))

