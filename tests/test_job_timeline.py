"""The job timeline: recorded times become ordered steps, untimed rows stay unrecorded.

A synthetic job directory carries dispatch and runner times, two attempts with
an automatic resume between them, fetch-back, dispatcher verification, a wake
request and its delivery, and an output with turns and tool calls. The
timeline must order the stages, take durations only from recorded times,
mark everything else unrecorded, stay bounded and never copy a secret.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from continuity_plane import job_timeline, job_trace, supervisor, web_board
from continuity_plane.collaboration_registry import (
    project_data_dir,
    register_project,
)

try:
    import playwright.sync_api as _playwright_sync_api  # noqa: F401

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

SECRET = "planted-controller-token-5544332211"
JOB = "job-timeline-0001"
CODEX_USAGE = {
    "input_tokens": 1000,
    "cached_input_tokens": 800,
    "cache_write_input_tokens": 0,
    "output_tokens": 50,
    "reasoning_output_tokens": 20,
}


def _command(index: int, text: str, code: int = 0) -> dict:
    return {
        "type": "item.completed",
        "item": {
            "id": f"c{index}",
            "type": "command_execution",
            "command": text,
            "exit_code": code,
            "status": "completed" if code == 0 else "failed",
            "aggregated_output": f"out {index}",
        },
    }


def _turn(usage: dict | None = None) -> dict:
    return {"type": "turn.completed", "usage": usage or CODEX_USAGE}


def _output(rows: list[dict]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


def _iso(minute: int, second: float = 0.0) -> str:
    whole = int(second)
    micro = int(round((second - whole) * 1_000_000))
    return f"2026-12-09T12:{minute:02d}:{whole:02d}.{micro:06d}+00:00"


class TimelineFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.data = root / "data"
        self.repo = root / "repo"
        self.repo.mkdir()
        register_project(
            self.data,
            project_id="alpha",
            control_root=self.repo,
            repository_roots=[self.repo],
        )
        self.proj = project_data_dir(self.data, "alpha")
        self.job_dir = self.proj / "worker-jobs" / JOB

    def write_job(
        self,
        *,
        running: bool = False,
        rows: list[dict] | None = None,
        job_extra: dict | None = None,
        result_extra: dict | None = None,
        journal: list[dict] | None = None,
    ) -> None:
        self.job_dir.mkdir(parents=True, exist_ok=True)
        job = {
            "job_id": JOB,
            "task_id": "card-1",
            "status": "running" if running else "completed",
            "job_status": "running" if running else "completed",
            "model": "model-a",
            "channel": "channel-a",
            "assignee": "worker-one",
            "effort": "high",
            "dispatched_at": _iso(0, 0),
            "started_at": _iso(0, 5),
            "worker_started_at": _iso(11, 2),
            "controller_token": SECRET,
            "values": {"prompt": "PROMPT-TEXT-" + SECRET},
            **(job_extra or {}),
        }
        (self.job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")
        if not running:
            result = {
                "job_id": JOB,
                "attempt_id": JOB + "-retry-1",
                "status": "completed",
                "return_code": 0,
                "finished_at": _iso(20, 0),
                "controller_token": SECRET,
                "auto_resume": [
                    {
                        "attempt": 1,
                        "reason": "rate-limit",
                        "waited_seconds": 60.0,
                        "at": _iso(10, 0),
                        "resume_at": _iso(11, 0),
                        "after_attempt_id": JOB,
                        "error_excerpt": "429 token=" + SECRET,
                    }
                ],
                "commits_fetch": {
                    "status": "ok",
                    "authority": "/private/path",
                    "verified": ["a" * 40, "b" * 40],
                    "missing": [],
                    "branch_action": "created",
                    "notes": [],
                },
                "dispatcher_verify": {
                    "status": "pass",
                    "commit": "b" * 40,
                    "passed": 3,
                    "failed": 0,
                    "not_run": 0,
                    "required_failed": 0,
                    "commands": 3,
                    "recorded_at": _iso(21, 0),
                },
                **(result_extra or {}),
            }
            (self.job_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (self.job_dir / "output.jsonl").write_text(
            _output(
                rows
                if rows is not None
                else [
                    {"type": "thread.started", "thread_id": "t1"},
                    _command(1, "ls -la"),
                    _command(2, "python -m unittest tests.test_x", 1),
                    _turn(),
                    _command(3, "git status"),
                    _turn(),
                ]
            ),
            encoding="utf-8",
        )
        lines = journal if journal is not None else self.default_journal()
        with (self.proj / "changes.jsonl").open("w", encoding="utf-8") as stream:
            for number, row in enumerate(lines, start=1):
                stream.write(json.dumps({"cursor": number, **row}) + "\n")

    def default_journal(self) -> list[dict]:
        return [
            {
                "event": "attempt.started",
                "attempt_id": JOB,
                "retry": 0,
                "started_at": _iso(0, 8),
                "observed_at": _iso(0, 8),
                "model": "model-a",
            },
            {
                "event": "attempt.heartbeat",
                "attempt_id": JOB,
                "observed_at": _iso(1, 0),
            },
            {
                "event": "attempt.retrying",
                "attempt_id": JOB,
                "job_id": JOB,
                "status": "failed",
                "failure_class": "rate-limit",
                "finished_at": _iso(10, 0),
                "observed_at": _iso(10, 0),
            },
            {
                "event": "attempt.retry-scheduled",
                "attempt_id": JOB,
                "mode": "auto-resume",
                "wait_seconds": 60,
                "observed_at": _iso(10, 0),
            },
            {
                "event": "attempt.started",
                "attempt_id": JOB + "-retry-1",
                "retry": 1,
                "started_at": _iso(11, 2),
                "observed_at": _iso(11, 2),
                "model": "model-a",
            },
            {
                "event": "attempt.finished",
                "attempt_id": JOB + "-retry-1",
                "job_id": JOB,
                "status": "completed",
                "finished_at": _iso(20, 0),
                "observed_at": _iso(20, 0),
                "controller_token": SECRET,
            },
            {
                "event": "controller.wake-requested",
                "event_id": "controller-wake:alpha:" + JOB,
                "job_id": JOB,
                "observed_at": _iso(20, 0.2),
            },
            {
                "event": "controller.wake-delivered",
                "event_id": "controller-wake-delivered:controller-wake:alpha:" + JOB,
                "wake_event_id": "controller-wake:alpha:" + JOB,
                "job_id": JOB,
                "delivered_at": _iso(20, 3.0),
                "observed_at": _iso(20, 3.0),
                "attempts": 1,
                "latency_seconds": 3.0,
            },
            {
                "event": "worker.verification-recorded",
                "job_id": JOB,
                "observed_at": _iso(21, 0),
            },
            {"event": "attempt.started", "attempt_id": "job-other", "observed_at": _iso(5, 0)},
        ]

    def timeline(self) -> dict:
        value = job_timeline.timeline(self.data, "alpha", JOB, now=0)
        self.assertIsNotNone(value)
        return value

    def stages(self, value: dict) -> list[str]:
        return [step["stage"] for step in value["steps"]]


class TimelineStepTests(TimelineFixture):
    def test_continuity_stages_in_order_with_recorded_durations(self) -> None:
        self.write_job()
        value = self.timeline()
        self.assertEqual(value["schema_version"], job_timeline.SCHEMA)
        stages = self.stages(value)
        continuity = [s for s in stages if s not in {"model_turn", "tool"}]
        # fetch-back and verification start at job end, before the wake it requested.
        self.assertEqual(
            continuity,
            ["queued", "worker_start", "attempt", "wait", "attempt", "fetch_back", "verify", "wake"],
        )
        by_stage: dict[str, list[dict]] = {}
        for step in value["steps"]:
            by_stage.setdefault(step["stage"], []).append(step)
        queued = by_stage["queued"][0]
        self.assertEqual(queued["duration_ms"], 5000)
        self.assertEqual(queued["offset_ms"], 0)
        self.assertEqual(queued["data"]["timing"], "recorded")
        start = by_stage["worker_start"][0]
        self.assertEqual(start["duration_ms"], 3000)
        self.assertEqual(start["offset_ms"], 5000)
        first, second = by_stage["attempt"]
        self.assertEqual(first["duration_ms"], (9 * 60 + 52) * 1000)
        self.assertEqual(first["data"]["failure_class"], "rate-limit")
        self.assertEqual(first["data"]["attempt"], 1)
        self.assertEqual(second["data"]["retry"], 1)
        self.assertEqual(second["duration_ms"], (8 * 60 + 58) * 1000)
        wait = by_stage["wait"][0]
        self.assertEqual(wait["duration_ms"], 60000)
        self.assertEqual(wait["offset_ms"], 10 * 60 * 1000)
        self.assertEqual(wait["data"]["kind"], "auto-resume")
        self.assertEqual(wait["data"]["reason"], "rate-limit")
        # The journal's retry-scheduled row is the same wait: one step only.
        self.assertEqual(len(by_stage["wait"]), 1)
        wake = by_stage["wake"][0]
        self.assertEqual(wake["duration_ms"], 2800)
        self.assertEqual(wake["data"]["status"], "delivered")
        verify = by_stage["verify"][0]
        self.assertIsNone(verify["duration_ms"])
        self.assertEqual(verify["data"]["timing"], "bounded")
        self.assertEqual(verify["data"]["bound_ms"], 60000)
        self.assertEqual(verify["data"]["passed"], 3)
        fetch = by_stage["fetch_back"][0]
        self.assertEqual(fetch["data"]["timing"], "unrecorded")
        self.assertEqual(fetch["data"]["verified"], 2)
        self.assertNotIn("authority", json.dumps(fetch))
        job = value["job"]
        self.assertEqual(job["total_duration_ms"], 20 * 60 * 1000)
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(
            [step["sequence"] for step in value["steps"]],
            list(range(1, len(value["steps"]) + 1)),
        )

    def test_model_and_tool_steps_are_unrecorded_and_follow_their_attempt(self) -> None:
        self.write_job()
        value = self.timeline()
        steps = value["steps"]
        turns = [s for s in steps if s["stage"] == "model_turn"]
        tools = [s for s in steps if s["stage"] == "tool"]
        self.assertEqual([t["data"]["turn"] for t in turns], [1, 2])
        self.assertEqual(len(tools), 3)
        for step in (*turns, *tools):
            self.assertIsNone(step["started_at"])
            self.assertIsNone(step["duration_ms"])
            self.assertIsNone(step["offset_ms"])
            self.assertEqual(step["data"]["timing"], "unrecorded")
        first = turns[0]["data"]
        self.assertEqual(first["gen_ai.usage.input_tokens"], 1000)
        self.assertEqual(first["gen_ai.usage.cache_read.input_tokens"], 800)
        self.assertEqual(first["gen_ai.usage.output_tokens"], 50)
        self.assertEqual(first["cache_hit_ratio"], 0.8)
        self.assertEqual(first["gen_ai.operation.name"], "chat")
        self.assertEqual(first["gen_ai.request.model"], "model-a")
        self.assertEqual(first["tool_calls"], 2)
        self.assertEqual(first["tool_calls_failed"], 1)
        # The turn's span is bounded by the attempt it ran in.
        window = first["window"]
        self.assertEqual(window["start"], _iso(0, 8)[:19] + "+00:00")
        self.assertEqual(window["end"], _iso(10, 0)[:19] + "+00:00")
        failed = [t for t in tools if t["data"]["status"] == "failed"][0]
        self.assertEqual(failed["data"]["exit_code"], 1)
        self.assertEqual(failed["data"]["gen_ai.operation.name"], "execute_tool")
        # The output holds one session: it belongs to the first attempt and
        # follows it, ahead of the wait.
        stages = self.stages(value)
        first_attempt = stages.index("attempt")
        self.assertEqual(stages[first_attempt + 1], "model_turn")
        self.assertLess(stages.index("tool"), stages.index("wait"))

    def test_usage_in_gen_ai_names_and_live_when_not_stored(self) -> None:
        self.write_job()
        usage = self.timeline()["usage"]
        self.assertEqual(usage["gen_ai.usage.input_tokens"], 2000)
        self.assertEqual(usage["gen_ai.usage.cache_read.input_tokens"], 1600)
        self.assertEqual(usage["gen_ai.usage.output_tokens"], 100)
        self.assertEqual(usage["total_tokens"], 2100)
        self.assertEqual(usage["cache_hit_ratio"], 0.8)
        self.assertEqual(usage["turns"], 2)
        self.assertEqual(usage["tool_calls"], 3)
        self.assertEqual(usage["tool_calls_failed"], 1)
        self.assertTrue(usage["live"])

    def test_stored_usage_is_used_as_is(self) -> None:
        stored = {
            "schema_version": job_trace.USAGE_SCHEMA,
            "usage_reported": True,
            "input_tokens": 10,
            "cached_input_tokens": 5,
            "cache_write_input_tokens": 0,
            "output_tokens": 3,
            "reasoning_output_tokens": 0,
            "prompt_tokens": 10,
            "total_tokens": 13,
            "cache_hit_ratio": 0.5,
            "turns": 7,
            "tool_calls": 9,
            "tool_calls_failed": 2,
            "attempts": 2,
            "wall_seconds": 1200.0,
        }
        self.write_job(result_extra={"usage": stored})
        usage = self.timeline()["usage"]
        self.assertFalse(usage["live"])
        self.assertEqual(usage["total_tokens"], 13)
        self.assertEqual(usage["turns"], 7)
        self.assertEqual(usage["attempts"], 2)

    def test_behaviour_recorded_and_live(self) -> None:
        stored = {
            "status": "recorded",
            "counts": {"errors": 0, "warnings": 1, "total": 1},
            "diagnostics": [
                {"severity": "warning", "check_id": "behaviour/tool-loop", "message": "ran 6 times"}
            ],
        }
        self.write_job(result_extra={"behaviour": stored})
        value = self.timeline()["behaviour"]
        self.assertEqual(value["source"], "recorded")
        self.assertEqual(value["total"], 1)
        self.assertEqual(value["warnings"][0]["check_id"], "behaviour/tool-loop")
        rows = [{"type": "thread.started", "thread_id": "t"}] + [
            _command(n, "git status") for n in range(8)
        ]
        for row in rows[1:]:
            row["item"]["aggregated_output"] = "same"
        self.write_job(rows=rows)
        live = self.timeline()["behaviour"]
        self.assertEqual(live["source"], "live")
        self.assertGreaterEqual(live["total"], 1)
        self.assertEqual(live["warnings"][0]["check_id"], "behaviour/tool-loop")

    def test_bounds_cap_tool_and_turn_steps(self) -> None:
        rows: list[dict] = [{"type": "thread.started", "thread_id": "t"}]
        for number in range(1, 301):
            rows.append(_command(number, f"echo {number}"))
            if number % 5 == 0:
                rows.append(_turn())
        self.write_job(rows=rows)
        value = self.timeline()
        tools = [s for s in value["steps"] if s["stage"] == "tool"]
        self.assertEqual(
            len(tools), job_timeline.HEAD_CALLS + job_timeline.TAIL_CALLS
        )
        self.assertEqual(value["bounds"]["tool_steps"]["total"], 300)
        self.assertEqual(value["bounds"]["tool_steps"]["shown"], len(tools))
        ordinals = [t["data"]["i"] for t in tools]
        self.assertEqual(ordinals[0], 1)
        self.assertEqual(ordinals[-1], 300)
        omitted = [s for s in value["steps"] if s["stage"] == "omitted"]
        self.assertEqual(
            sum(s["data"]["count"] for s in omitted if s["data"]["omitted"] == "tool"),
            300 - len(tools),
        )
        turns = [s for s in value["steps"] if s["stage"] == "model_turn"]
        self.assertLessEqual(len(turns), job_timeline.HEAD_TURNS + job_timeline.TAIL_TURNS)
        self.assertEqual(value["bounds"]["model_turns"]["total"], 60)

    def test_closing_sentences_replace_the_original_result_on_rerun(self):
        for reason, english, chinese in (
            ("not verified: the turn is held by job-123", "held by job-123", "job-123"),
            ("stopped by the controller, not verified", "Stopped", "已停止"),
            ("nothing changed", "nothing changed", "已跳过"),
        ):
            mark = {"status": "skipped" if reason == "nothing changed" else "not-verified",
                    "reason": reason, "rerun": True}
            self.write_job(job_extra={"verification": mark})
            steps = job_timeline.timeline(self.data, "alpha", JOB)["steps"]
            verify = next(step["data"] for step in steps if step["stage"] == "verify")
            self.assertEqual(verify["status"], mark["status"])
            self.assertIn(english, verify["sentence"]["en"])
            self.assertIn(chinese, verify["sentence"]["zh"])
        self.write_job(job_extra={"verification": {"status": "none", "rerun": True}})
        self.assertNotIn("verify", [step["stage"] for step in job_timeline.timeline(self.data, "alpha", JOB)["steps"]])

    def test_a_job_in_its_verify_stage_has_a_verify_step(self) -> None:
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        for status, said in (("queued", "stopped while queued"),
                             ("running", "stopped while its verify commands ran")):
            mark = {"status": status, "commit": "a" * 40, "commands": 3}
            for pid, timing in ((os.getpid(), "open"), (dead.pid, "unrecorded")):
                with self.subTest(status=status, timing=timing):
                    self.write_job(running=True, job_extra={"verification": mark, "runner_pid": pid})
                    value = job_timeline.timeline(
                        self.data, "alpha", JOB, now=job_timeline._epoch(_iso(3, 0))
                    )
                    step = [s for s in value["steps"] if s["stage"] == "verify"][0]
                    self.assertEqual(step["data"]["status"], status)
                    self.assertEqual(step["data"]["commands"], 3)
                    self.assertEqual(step["data"]["timing"], timing)
                    self.assertEqual(said in str(step["data"].get("reason")), pid == dead.pid)

    def test_running_job_has_open_steps_and_no_failed_turn(self) -> None:
        claude = [
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 90},
                    "content": [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "ls"}}],
                },
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "u1", "content": "x"}]},
            },
        ]
        journal = [
            {
                "event": "attempt.started",
                "attempt_id": JOB,
                "retry": 0,
                "started_at": _iso(0, 8),
                "observed_at": _iso(0, 8),
            }
        ]
        self.write_job(
            running=True,
            rows=claude,
            journal=journal,
            job_extra={"worker_started_at": _iso(0, 8)},
        )
        now = job_timeline._epoch(_iso(3, 0))
        value = job_timeline.timeline(self.data, "alpha", JOB, now=now)
        self.assertTrue(value["job"]["running"])
        attempt = [s for s in value["steps"] if s["stage"] == "attempt"][0]
        self.assertEqual(attempt["data"]["timing"], "open")
        self.assertEqual(attempt["duration_ms"], (2 * 60 + 52) * 1000)
        self.assertEqual(value["job"]["total_duration_ms"], 3 * 60 * 1000)
        usage = value["usage"]
        self.assertTrue(usage["live"])
        self.assertEqual(usage["gen_ai.usage.input_tokens"], 100)
        self.assertEqual(usage["turns"], 0)
        # The call belongs to the run still in progress, with no usage yet.
        turn = [s for s in value["steps"] if s["stage"] == "model_turn"][0]
        self.assertTrue(turn["data"]["in_progress"])
        self.assertFalse(turn["data"]["usage_reported"])

    def test_without_journal_one_attempt_comes_from_the_job_record(self) -> None:
        self.write_job(journal=[], result_extra={"auto_resume": []})
        value = self.timeline()
        attempts = [s for s in value["steps"] if s["stage"] == "attempt"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["started_at"], _iso(11, 2)[:19] + "+00:00")
        self.assertEqual(attempts[0]["duration_ms"], (8 * 60 + 58) * 1000)
        self.assertNotIn("wake", self.stages(value))

    def test_unknown_or_unsafe_job_ids(self) -> None:
        self.write_job()
        self.assertIsNone(job_timeline.timeline(self.data, "alpha", "job-missing"))
        for bad in ("../x", "a/b", "", ".hidden", "a" * 200):
            self.assertIsNone(job_timeline.timeline(self.data, "alpha", bad))

    def test_no_secret_or_private_value_reaches_the_timeline(self) -> None:
        self.write_job()
        text = json.dumps(self.timeline())
        self.assertNotIn(SECRET, text)
        self.assertNotIn("PROMPT-TEXT", text)
        self.assertNotIn("controller_token", text)
        self.assertNotIn("/private/path", text)

    def test_scrub_removes_credentials_from_command_text(self) -> None:
        rows = [
            {"type": "thread.started", "thread_id": "t"},
            _command(1, "curl -H 'Authorization: Bearer abc123' https://example.test"),
            _command(2, "deploy --password hunter2"),
            _turn(),
        ]
        self.write_job(rows=rows)
        text = json.dumps(self.timeline())
        self.assertNotIn("abc123", text)
        self.assertNotIn("hunter2", text)


class LiveUsageTests(TimelineFixture):
    def test_reads_only_new_complete_lines(self) -> None:
        self.write_job(running=True, rows=[{"type": "thread.started", "thread_id": "t"}, _turn()])
        live = job_timeline.LiveUsage()
        first = live.usage(self.job_dir)
        self.assertEqual(first["turns"], 1)
        self.assertEqual(first["gen_ai.usage.input_tokens"], 1000)
        path = self.job_dir / "output.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(_turn()) + "\n")
            stream.write('{"type": "turn.compl')  # a line still being written
        second = live.usage(self.job_dir)
        self.assertEqual(second["turns"], 2)
        self.assertEqual(second["gen_ai.usage.input_tokens"], 2000)
        with path.open("a", encoding="utf-8") as stream:
            stream.write('eted", "usage": ' + json.dumps(CODEX_USAGE) + "}\n")
        third = live.usage(self.job_dir)
        self.assertEqual(third["turns"], 3)
        self.assertTrue(third["live"])
        # A truncated file starts over.
        path.write_text(_output([_turn()]), encoding="utf-8")
        self.assertEqual(live.usage(self.job_dir)["turns"], 1)

    def test_missing_output_is_none(self) -> None:
        self.job_dir.mkdir(parents=True)
        self.assertIsNone(job_timeline.LiveUsage().usage(self.job_dir))


class ServerFixture(TimelineFixture):
    def _server(self):
        server, _ = web_board.create_server(
            host="127.0.0.1",
            port=0,
            data_root=self.data,
            sse_poll_interval=0.05,
            jobs_cache_ttl=0.0,
        )
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def get(self, server, path: str) -> tuple[int, str]:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

class TimelineApiTests(ServerFixture):
    def test_endpoint_returns_whitelisted_timeline(self) -> None:
        self.write_job()
        server = self._server()
        code, text = self.get(server, f"/api/projects/alpha/jobs/{JOB}/timeline")
        self.assertEqual(code, 200)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("controller_token", text)
        self.assertNotIn("PROMPT-TEXT", text)
        value = json.loads(text)
        self.assertEqual(value["job_id"], JOB)
        self.assertEqual(value["schema_version"], job_timeline.SCHEMA)
        self.assertGreater(len(value["steps"]), 5)
        for step in value["steps"]:
            self.assertEqual(
                set(step),
                {"sequence", "stage", "started_at", "offset_ms", "duration_ms", "data"},
            )

    def test_endpoint_unknown_job_or_project_is_404(self) -> None:
        self.write_job()
        server = self._server()
        for path in (
            "/api/projects/alpha/jobs/job-missing/timeline",
            "/api/projects/nope/jobs/%s/timeline" % JOB,
            "/api/projects/alpha/jobs/..%2Fx/timeline",
        ):
            code, _ = self.get(server, path)
            self.assertEqual(code, 404, path)

    def test_job_listing_carries_usage_and_behaviour(self) -> None:
        stored_usage = {
            "schema_version": job_trace.USAGE_SCHEMA,
            "usage_reported": True,
            "input_tokens": 10,
            "cached_input_tokens": 5,
            "cache_write_input_tokens": 0,
            "output_tokens": 3,
            "reasoning_output_tokens": 0,
            "prompt_tokens": 10,
            "total_tokens": 13,
            "cache_hit_ratio": 0.5,
            "turns": 4,
            "tool_calls": 6,
            "tool_calls_failed": 1,
        }
        behaviour = {
            "status": "recorded",
            "counts": {"errors": 0, "warnings": 1, "total": 1},
            "diagnostics": [
                {"severity": "warning", "check_id": "behaviour/tool-loop", "message": "loop"}
            ],
        }
        self.write_job(
            job_extra={"usage": stored_usage, "behaviour": behaviour, "finished_at": _iso(20, 0)}
        )
        index = {
            "card-1": {
                "job_id": JOB,
                "task_id": "card-1",
                "status": "completed",
                "job_status": "completed",
                "model": "model-a",
                "usage": stored_usage,
                "behaviour": behaviour,
                "controller_token": SECRET,
                "dispatched_at": _iso(0, 0),
                "finished_at": _iso(20, 0),
            }
        }
        (self.proj / "worker-jobs.json").write_text(json.dumps(index), encoding="utf-8")
        server = self._server()
        code, text = self.get(server, "/api/projects/alpha/jobs")
        self.assertEqual(code, 200)
        self.assertNotIn(SECRET, text)
        item = json.loads(text)["items"][0]
        self.assertEqual(item["usage"]["total_tokens"], 13)
        self.assertEqual(item["usage"]["gen_ai.usage.cache_read.input_tokens"], 5)
        self.assertEqual(item["usage"]["tool_calls_failed"], 1)
        self.assertFalse(item["usage"]["live"])
        self.assertEqual(item["behaviour"]["total"], 1)
        self.assertEqual(item["behaviour"]["warnings"][0]["check_id"], "behaviour/tool-loop")

    def test_running_job_listing_shows_live_usage(self) -> None:
        pid = os.getpid()
        identity = supervisor._process_identity(pid)
        alive = {
            "runner_pid": pid,
            "runner_identity": identity,
            "worker_pid": pid,
            "worker_identity": identity,
            "job_dir": str(self.job_dir),
        }
        self.write_job(
            running=True,
            rows=[{"type": "thread.started", "thread_id": "t"}, _turn()],
            job_extra=alive,
        )
        index = {
            "card-1": {
                "job_id": JOB,
                "task_id": "card-1",
                "status": "running",
                "job_status": "running",
                "model": "model-a",
                "dispatched_at": _iso(0, 0),
                **alive,
            }
        }
        (self.proj / "worker-jobs.json").write_text(json.dumps(index), encoding="utf-8")
        server = self._server()
        code, text = self.get(server, "/api/projects/alpha/jobs")
        self.assertEqual(code, 200)
        item = json.loads(text)["items"][0]
        self.assertTrue(item["usage"]["live"])
        self.assertEqual(item["usage"]["turns"], 1)


class TimelinePageTests(ServerFixture):
    def test_page_script_routes_and_escapes_the_timeline(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        rows = [
            {"type": "thread.started", "thread_id": "t"},
            _command(1, "echo <script>alert(1)</script>", 1),
            _turn(),
        ]
        self.write_job(rows=rows)
        value = self.timeline()
        script = (
            "const fs = require('fs');\n"
            "global.window = {};\n"
            "global.document = { addEventListener() {} };\n"
            "eval(fs.readFileSync(process.argv[1], 'utf8'));\n"
            "const api = window.__continuityBoard;\n"
            "const data = JSON.parse(process.argv[2]);\n"
            "console.log(JSON.stringify({\n"
            "  job: api.parseRoute('#/projects/alpha/jobs/job-1'),\n"
            "  encoded: api.parseRoute('#/projects/alpha/jobs/job%2F1'),\n"
            "  card: api.parseRoute('#/projects/alpha/cards/card-1'),\n"
            "  html: api.renderTimeline(data),\n"
            "  header: api.renderJobHeader(data),\n"
            "  empty: api.renderTimeline({steps: [], job: {}}),\n"
            "}));\n"
        )
        js = Path(web_board.__file__).resolve().parent / "web" / "app.js"
        proc = subprocess.run(
            [node, "-e", script, str(js), json.dumps(value)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=20,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(
            out["job"], {"projectId": "alpha", "taskId": None, "jobId": "job-1"}
        )
        self.assertEqual(out["encoded"]["jobId"], "job/1")
        self.assertEqual(out["card"], {"projectId": "alpha", "taskId": "card-1"})
        html = out["html"]
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        for stage in ("Queued", "Attempt 1", "Verify", "Controller wake"):
            self.assertIn(stage, html)
        self.assertIn("unrecorded", html)
        self.assertIn("tl-bar", html)
        self.assertIn("Outcome", out["header"])
        self.assertIn("No behaviour warnings", out["header"])
        self.assertIn("Nothing was recorded", out["empty"])

    def test_static_page_has_job_view_and_no_external_assets(self) -> None:
        server = self._server()
        _, text = self.get(server, "/board/")
        self.assertIn('id="job-view"', text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        code, css = self.get(server, "/static/app.css")
        self.assertEqual(code, 200)
        self.assertNotIn("url(http", css)
        self.assertNotIn("@import", css)


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright is not installed")
class TimelineBrowserSmokeTests(ServerFixture):
    def test_browser_renders_timeline_and_roster_usage(self) -> None:
        from playwright.sync_api import sync_playwright

        self.write_job(
            rows=[
                {"type": "thread.started", "thread_id": "t"},
                _command(1, "echo <b>x</b>", 1),
                _turn(),
            ]
        )
        index = {
            "card-1": {
                "job_id": JOB,
                "task_id": "card-1",
                "status": "completed",
                "job_status": "completed",
                "model": "model-a",
                "dispatched_at": _iso(0, 0),
                "finished_at": _iso(20, 0),
            }
        }
        (self.proj / "worker-jobs.json").write_text(json.dumps(index), encoding="utf-8")
        server = self._server()
        base = f"http://127.0.0.1:{server.server_address[1]}/"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.goto(base + f"board/#/projects/alpha/jobs/{JOB}", wait_until="load")
                page.wait_for_selector(".tl-list .tl-row")
                text = page.locator("#job-body").inner_text()
                self.assertIn("Attempt 1", text)
                self.assertIn("unrecorded", text)
                self.assertNotIn(SECRET, page.content())
                page.click(".tl-group-summary")
                self.assertIn("<b>x</b>", page.locator(".tl-tool").first.inner_text())
            finally:
                browser.close()


class BoundTreeTests(unittest.TestCase):
    def test_bound_tree_drops_secret_keys_and_bounds_strings(self) -> None:
        value = web_board._bound_tree(
            {
                "controller_token": "x",
                "ok": "y" * 5000,
                "nested": [{"token": "t", "prompt": "p", "keep": 1}],
            }
        )
        self.assertNotIn("controller_token", value)
        self.assertLessEqual(len(value["ok"]), web_board.MAX_TIMELINE_STRING)
        self.assertEqual(value["nested"], [{"keep": 1}])


if __name__ == "__main__":
    unittest.main()
