"""Workers that end their turn while their own background work still runs."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import allow_any_checkout
from continuity_plane import background_work
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    add_task,
    list_changes,
    register_project,
)
from continuity_plane.supervisor import run_attempt
from continuity_plane.worker_dispatch import Capture


MODELS = "sample-model-low\tSample (Low)\nsample-model-high\tSample (High)\n"

def waiting_child(release):
    """Source of a child process that runs until ``release`` exists.

    A child with a fixed lifetime can be gone before a loaded host looks for it.
    It also ends when the scratch directory goes away, or after a minute.
    """
    return (
        "import os, time\n"
        f"release, end = {str(release)!r}, time.monotonic() + 60\n"
        "while (os.path.isdir(os.path.dirname(release)) and not os.path.exists(release)\n"
        "       and time.monotonic() < end):\n"
        "    time.sleep(0.02)\n"
        "time.sleep(0.2)\n"
    )


# A stand-in for the agy CLI. Scenarios:
#   background         first turn leaves a child process and an open tool step
#   always-background  every turn does that
#   report-only        the report says it waits, nothing is left running
#   leftover           a child outlives a turn whose report is final
FAKE_AGY = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["AGY_TEST_CALLS"], "a", encoding="utf-8") as log:
    print(json.dumps({{"args": args}}), file=log)
if args == ["--version"]:
    print("1.5.25")
    sys.exit(0)
if args == ["models"]:
    print({MODELS!r}, end="")
    sys.exit(0)
if args[:1] == ["-p"] and args[1].startswith("/"):
    print(json.dumps({{"status": "SUCCESS", "num_turns": 0,
                      "command": {{"name": args[1][1:], "data": {{}}}}}}))
    sys.exit(0)
scenario = os.environ["AGY_TEST_SCENARIO"]
state = Path(os.environ["AGY_TEST_STATE"])
resume = "--conversation" in args
conversation = "sample-conversation"

def emit(row):
    print(json.dumps(row), flush=True)

def alive(pid):
    try:
        text = Path(f"/proc/{{pid}}/stat").read_text(encoding="utf-8")
    except OSError:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    return text.rsplit(")", 1)[1].split()[0] not in ("Z", "X")

if resume and state.exists():
    record = json.loads(state.read_text(encoding="utf-8"))
    record["alive_at_resume"] = [alive(pid) for pid in record["children"]]
    state.write_text(json.dumps(record), encoding="utf-8")
emit({{"event": "init", "conversation_id": conversation,
       "init": {{"model": "sample", "cwd": os.getcwd(), "tools": []}}}})
if scenario in ("always-background", "leftover") or (scenario == "background" and not resume):
    child = subprocess.Popen(
        [sys.executable, "-c", os.environ["AGY_TEST_CHILD"]],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    record = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {{"children": []}}
    record["children"].append(child.pid)
    state.write_text(json.dumps(record), encoding="utf-8")
    emit({{"event": "step_update", "step_update": {{
        "conversation_id": conversation, "step_index": 4, "state": "ACTIVE",
        "step_type": "tool", "tool_name": "run_command",
        "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "make check"}}}}}}}})
    response = "Started the build (task-7). Waiting for the build to finish."
    if scenario == "leftover":
        response = "Build cache server started; all checks pass."
        emit({{"event": "step_update", "step_update": {{
            "conversation_id": conversation, "step_index": 4, "state": "DONE",
            "step_type": "tool", "tool_name": "run_command"}}}})
elif scenario == "report-only":
    response = "Tests are queued. Waiting for ctest to finish before reporting."
else:
    response = "Build finished; all checks pass."
emit({{"event": "step_update", "step_update": {{
    "conversation_id": conversation, "step_index": 5, "state": "DONE",
    "step_type": "agent_response", "text_delta": response}}}})
emit({{"event": "result", "result": {{
    "conversation_id": conversation, "status": "SUCCESS", "response": response,
    "duration_seconds": 0.1, "num_turns": 1}}}})
"""


class ReportClassifierTests(unittest.TestCase):
    def test_waiting_reports(self):
        for text in (
            "Implemented the parser. Waiting for the build to finish.",
            "Rebuilding on the final commit (`task-202`); waiting for completion.",
            "The measurement is still running in the background.",
            "提交已完成，正在等待 ctest 跑完。",
        ):
            with self.subTest(text=text):
                self.assertTrue(background_work.reports_waiting(text))
        self.assertEqual(
            background_work.reported_task_ids("waiting on task-157 and task-175"),
            ["task-157", "task-175"],
        )

    def test_final_reports(self):
        for text in (
            "All tests pass; commit abc123 is ready for review.",
            "Waiting for review from the owner.",
            "The service is running on port 8080 and the smoke test passed.",
            "Verified that no build is still running.",
            "",
        ):
            with self.subTest(text=text):
                self.assertFalse(background_work.reports_waiting(text))

    def test_policy_validation(self):
        self.assertEqual(background_work.normalize_policy(), background_work.DEFAULT_POLICY)
        for bad in ({"mode": "later"}, {"max_resumes": 9}, {"max_wait_seconds": -1}):
            with self.subTest(policy=bad), self.assertRaises(ValueError):
                background_work.normalize_policy(bad)


class CaptureTests(unittest.TestCase):
    def test_open_agy_tool_step_at_result_is_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Capture(directory)
            self.addCleanup(capture.close)
            rows = [
                {"event": "init", "conversation_id": "c1", "init": {}},
                {"event": "step_update", "step_update": {
                    "conversation_id": "c1", "step_index": 2, "state": "ACTIVE",
                    "step_type": "tool", "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "ctest\n  -j8"}}}},
                {"event": "step_update", "step_update": {
                    "conversation_id": "c1", "step_index": 3, "state": "ACTIVE",
                    "step_type": "tool", "tool_name": "read_file"}},
                {"event": "step_update", "step_update": {
                    "conversation_id": "c1", "step_index": 3, "state": "DONE",
                    "step_type": "tool", "tool_name": "read_file"}},
                {"event": "result", "result": {"status": "SUCCESS", "response": "Waiting."}},
            ]
            capture("".join(json.dumps(row) + "\n" for row in rows).encode())
            self.assertEqual(
                capture.pending_background,
                [{"tool": "run_command", "step": 2, "summary": "ctest -j8"}],
            )
            capture((json.dumps(rows[0]) + "\n").encode())
            self.assertEqual(capture.pending_background, [])


class _Fixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.data = self.base / "data"
        self.root = self.base / "work"
        self.root.mkdir()
        for name, value in (("WAIT_POLL_SECONDS", 0.05), ("GRACE_SECONDS", 0.05)):
            patcher = patch.object(background_work, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.release = self.base / "release"
        self.addCleanup(self.release.touch)
        wait_for = background_work.wait_for

        def release_then_wait(leader_pid, processes, *, seconds, **options):
            # A wait longer than the grace look is for the child itself.
            if seconds > background_work.GRACE_SECONDS:
                self.release.touch()
            return wait_for(leader_pid, processes, seconds=seconds, **options)

        patcher = patch.object(background_work, "wait_for", release_then_wait)
        patcher.start()
        self.addCleanup(patcher.stop)

    def card(self, **extra):
        register_project(self.data, project_id="sample", control_root=self.root)
        allow_any_checkout(self.data, "sample")
        add_task(
            self.data,
            project_id="sample",
            task_id="task",
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Build and test",
            objective="Run a long build",
            next_action="Report the result",
            exit_criteria=["Build passes"],
            assignee="worker",
            body="Build the project and report the result.",
            **extra,
        )

    def events(self):
        return [row["event"] for row in list_changes(self.data, project_id="sample")["changes"]]


@unittest.skipIf(os.name == "nt", "process sessions are POSIX")
class AgyBackgroundWorkTests(_Fixture):
    def setUp(self):
        from continuity_plane.agy_probe import forget

        super().setUp()
        forget()
        self.addCleanup(forget)
        self.calls = self.base / "calls.jsonl"
        self.state = self.base / "state.json"
        agy = self.base / "agy"
        agy.write_text(FAKE_AGY, encoding="utf-8")
        agy.chmod(0o755)
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("CONTINUITY_") and key != "XDG_CONFIG_HOME"
        }
        env.update(
            CONTINUITY_DATA_ROOT=str(self.data),
            CONTINUITY_UPDATE_CHECK="0",
            TMPDIR=str(self.base),
            HOME=str(self.base),
            PATH=os.pathsep.join((str(self.base), os.environ["PATH"])),
            AGY_TEST_CALLS=str(self.calls),
            AGY_TEST_STATE=str(self.state),
            AGY_TEST_CHILD=waiting_child(self.release),
            AGY_TEST_SCENARIO="background",
        )
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.card(worktree=self.root)
        self.cli(
            "worker", "configure", "--data-root", str(self.data), "--model", "sample",
            "--provider", "antigravity", "--provider-model", "sample-model",
        )

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = entrypoint(list(args))
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        return out.getvalue().strip()

    def policy(self, *extra):
        return json.loads(self.cli(
            "worker", "background-policy", "set", "--data-root", str(self.data),
            "--project-id", "sample", *extra,
        ))

    def dispatch(self, scenario, code=0):
        with patch.dict(os.environ, {"AGY_TEST_SCENARIO": scenario}):
            return json.loads(self.cli(
                "worker", "dispatch", "--data-root", str(self.data), "--project-id",
                "sample", "--task-id", "task", "--model", "sample",
                "--rate-limit-retries", "0", code=code,
            ))

    def turns(self):
        return [
            call["args"] for call in map(json.loads, self.calls.read_text().splitlines())
            if "stream-json" in call["args"]
        ]

    def test_turn_ended_with_running_child_is_resumed_after_it_exits(self):
        result = self.dispatch("background")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            Path(result["report_file"]).read_text(encoding="utf-8"),
            "Build finished; all checks pass.",
        )
        first, second = self.turns()
        self.assertNotIn("--conversation", first)
        self.assertEqual(
            second[second.index("--conversation") + 1], "sample-conversation"
        )
        prompt = second[second.index("-p") + 1]
        child = json.loads(self.state.read_text(encoding="utf-8"))["children"][0]
        self.assertIn(f"pid {child}", prompt)
        self.assertIn(": finished", prompt)
        self.assertIn("run_command make check", prompt)
        self.assertIn("task-7", prompt)
        self.assertNotIn("{background_work}", prompt)
        record = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(record["alive_at_resume"], [False])
        (resumed,) = result["background_resumes"]
        self.assertEqual(resumed["still_running"], [])
        self.assertGreater(resumed["waited_seconds"], 0)
        events = self.events()
        for name in ("attempt.background-wait", "attempt.background-resume", "job.completed"):
            self.assertIn(name, events)
        self.assertNotIn("job.interrupted", events)

    def test_report_that_only_says_waiting_is_not_resumed(self):
        result = self.dispatch("report-only", code=2)
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["failure_class"], "waiting-on-background")
        self.assertFalse(result["retryable"])
        self.assertEqual(result["background_work"]["stopped_resuming"], "report-only")
        self.assertEqual(result["card_status"], "blocked")
        self.assertIn("job.interrupted", self.events())

    def test_resumes_are_bounded_by_policy(self):
        self.assertEqual(self.policy("--max-resumes", "1")["max_resumes"], 1)
        result = self.dispatch("always-background", code=2)
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(result["failure_class"], "waiting-on-background")
        self.assertEqual(
            result["background_work"]["stopped_resuming"], "resumes-exhausted"
        )
        self.assertEqual(len(result["background_resumes"]), 1)
        self.assertEqual(result["next_actions"][0]["command"][:3], ["continuity", "worker", "resume"])

    def test_nonterminal_policy_wakes_the_controller_without_resuming(self):
        self.policy("--mode", "nonterminal")
        result = self.dispatch("background", code=2)
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(result["background_work"]["stopped_resuming"], "policy")
        self.assertTrue(result["background_work"]["processes"])
        self.assertEqual(
            result["background_work"]["pending_steps"][0]["summary"], "make check"
        )
        self.assertIn("job.interrupted", self.events())

    def test_leftover_process_with_a_final_report_is_only_noted(self):
        result = self.dispatch("leftover")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.turns()), 1)
        child = json.loads(self.state.read_text(encoding="utf-8"))["children"][0]
        self.assertEqual([row["pid"] for row in result["background_leftovers"]], [child])
        self.assertNotIn("failure_class", result)

    def test_off_policy_keeps_the_previous_behaviour(self):
        self.policy("--mode", "off")
        result = self.dispatch("background")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.turns()), 1)
        shown = json.loads(self.cli(
            "worker", "background-policy", "show", "--data-root", str(self.data),
            "--project-id", "sample",
        ))
        self.assertEqual(shown["mode"], "off")


@unittest.skipIf(os.name == "nt", "process sessions are POSIX")
class GenericAdapterTests(_Fixture):
    """Any adapter: an executor that exits while a child process it started runs."""

    def test_exit_with_running_child_then_resume_same_session(self):
        self.card()
        script = self.base / "executor.py"
        log = self.base / "argv.jsonl"
        script.write_text(
            "import json, subprocess, sys\n"
            f"with open({str(log)!r}, 'a', encoding='utf-8') as out:\n"
            "    print(json.dumps(sys.argv[1:]), file=out)\n"
            "if sys.argv[1] == 'start':\n"
            f"    subprocess.Popen([sys.executable, '-c', {waiting_child(self.release)!r}],\n"
            "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
            encoding="utf-8",
        )
        thread = self.base / "thread"
        thread.write_text("session-1", encoding="utf-8")
        report = self.base / "report.md"
        script.write_text(
            script.read_text(encoding="utf-8")
            + "from pathlib import Path\n"
            + f"Path({str(report)!r}).write_text("
            + "'Build started; waiting for it to finish.' if sys.argv[1] == 'start' "
            + "else 'Build passed.', encoding='utf-8')\n",
            encoding="utf-8",
        )
        result = run_attempt(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            command=[sys.executable, str(script), "start"],
            thread_file=str(thread),
            report_file=str(report),
            timeout_seconds=30,
            idle_timeout_seconds=30,
            heartbeat_seconds=0.05,
            background_policy={"mode": "resume", "max_resumes": 2},
            background_resume_command=[
                sys.executable, str(script), "resume", "{thread_id}", "{background_work}",
            ],
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["attempt_id"].endswith("-retry-1"))
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([call[:2] for call in calls], [["start"], ["resume", "session-1"]])
        self.assertIn(": finished", calls[1][2])
        self.assertEqual(result["background_resumes"][0]["still_running"], [])

    def test_resource_gate_refuses_background_continuation(self):
        self.card()
        script = self.base / "executor.py"
        log = self.base / "argv.jsonl"
        report = self.base / "report.md"
        script.write_text(
            "import json, subprocess, sys\n"
            f"with open({str(log)!r}, 'a', encoding='utf-8') as out:\n"
            "    print(json.dumps(sys.argv[1:]), file=out)\n"
            "if sys.argv[1] == 'start':\n"
            f"    subprocess.Popen([sys.executable, '-c', {waiting_child(self.release)!r}],\n"
            "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "from pathlib import Path\n"
            f"Path({str(report)!r}).write_text("
            "'Build started; waiting for it to finish.' if sys.argv[1] == 'start' "
            "else 'Build passed.', encoding='utf-8')\n",
            encoding="utf-8",
        )
        thread = self.base / "thread"
        thread.write_text("session-1", encoding="utf-8")
        gate_calls = []

        def refuse_continuation():
            gate_calls.append(True)
            return "disk headroom: 8 GiB unallocated"

        result = run_attempt(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            command=[sys.executable, str(script), "start"],
            thread_file=str(thread),
            report_file=str(report),
            timeout_seconds=30,
            idle_timeout_seconds=30,
            heartbeat_seconds=0.05,
            background_policy={"mode": "resume", "max_resumes": 2},
            background_resume_command=[
                sys.executable, str(script), "resume", "{thread_id}", "{background_work}",
            ],
            before_auto_resume=refuse_continuation,
        )
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["failure_class"], "waiting-on-background")
        self.assertEqual(len(gate_calls), 1)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([call[0] for call in calls], ["start"])

    def test_helpers_that_exit_within_the_grace_period_do_not_count(self):
        import subprocess

        leader = subprocess.Popen(
            [
                sys.executable, "-c",
                "import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                f"{waiting_child(self.release)!r}], stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)",
            ],
            start_new_session=True,
        )
        leader.wait()
        waiting = "Started the suite; waiting for the tests to finish."
        seen = background_work.assess(leader.pid, report_text=waiting, grace=0)
        self.assertEqual(len(seen["processes"]), 1)
        later = background_work.assess(leader.pid, report_text=waiting, grace=5)
        self.assertEqual(later["processes"], [])
        self.assertFalse(later["observed_running"])
        self.assertTrue(later["report_waiting"])

    def test_without_policy_nothing_is_checked(self):
        self.card()
        result = run_attempt(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            command=[
                sys.executable, "-c",
                "import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(0.5)'], stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)",
            ],
            timeout_seconds=30,
            idle_timeout_seconds=30,
        )
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("background_work", result)


if __name__ == "__main__":
    unittest.main()
