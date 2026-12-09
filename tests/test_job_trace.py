"""One reader of a job's output: usage per adapter, streaming bounds, behaviour, aggregation.

The trace is read once from a worker job's output.jsonl. Codex, Claude
stream-json and agy rows are recognised per row; usage is summed per turn
(the last report per conversation for agy); tool calls carry their kind,
command text and exit code. The same state feeds the usage summary stored
at job end, the behaviour warnings appended to the job report, and the
usage aggregated per model, card or assignee.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import tracemalloc
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from continuity_plane import job_trace
from continuity_plane.collaboration_registry import (
    add_task,
    list_changes,
    project_data_dir,
    register_project,
)
from continuity_plane.controller_wake import _message, _wake_row, request_wake
from continuity_plane.delivery_records import detail_view
from continuity_plane.diagnostics import format_diagnostic
from continuity_plane.planning_api import OPERATIONS, READ_ACTIONS, execute
from continuity_plane.supervisor import run_attempt
from continuity_plane.worker_dispatch import (
    Capture,
    _usage_cutoff,
    _usage_report_lines,
    configure,
    list_jobs,
    usage_report,
)

try:
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
except ImportError:  # run from the tests directory
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase

CODEX_USAGE = {
    "input_tokens": 1000,
    "cached_input_tokens": 800,
    "cache_write_input_tokens": 0,
    "output_tokens": 50,
    "reasoning_output_tokens": 20,
}
INBOX = {
    "type": "item.completed",
    "item": {
        "id": "m",
        "type": "mcp_tool_call",
        "server": "continuity",
        "tool": "inbox",
        "arguments": {"action": "list"},
        "result": "[]",
        "status": "completed",
    },
}


def stream(*rows):
    """Newline-delimited JSON for the rows; a str is kept as a raw line."""
    return "".join(
        (json.dumps(row) if isinstance(row, dict) else row) + "\n" for row in rows
    )


def read(*rows, test_commands=()):
    """A trace fed the rows exactly as Capture reads them from output.jsonl."""
    trace = job_trace.Trace(test_commands)
    for line in stream(*rows).encode("utf-8").splitlines(keepends=True):
        trace.feed_bytes(line)
    trace.finish()
    return trace


def command(index, text, code=0, output="ok"):
    """A finished Codex command item; a non-zero code is a failure."""
    return {
        "type": "item.completed",
        "item": {
            "id": f"item_{index}",
            "type": "command_execution",
            "command": text,
            "aggregated_output": output,
            "exit_code": code,
            "status": "completed" if code == 0 else "failed",
        },
    }


def change(index, *paths):
    """A finished Codex file change."""
    return {
        "type": "item.completed",
        "item": {
            "id": f"item_{index}",
            "type": "file_change",
            "status": "completed",
            "changes": [
                {"path": path, "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-a\n+b"}
                for path in paths
            ],
        },
    }


def warnings(trace, completed=True):
    """The check ids a trace's behaviour report raises."""
    return [
        value["check_id"]
        for value in job_trace.behaviour_report(trace, completed=completed)["diagnostics"]
    ]


def printer(rows, exit_code=0):
    """Python source for a fake adapter that prints JSONL rows and exits."""
    lines = [json.dumps(row) if isinstance(row, dict) else row for row in rows]
    return (
        "import sys\n"
        f"for line in {lines!r}:\n"
        "    print(line, flush=True)\n"
        f"sys.exit({exit_code})\n"
    )


class CodexTraceTests(unittest.TestCase):
    def test_usage_is_summed_over_turns_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir = Path(directory)
            (job_dir / "output.jsonl").write_text(
                stream(
                    {"type": "thread.started", "thread_id": "thread-1"},
                    {"type": "turn.started"},
                    {"type": "turn.failed", "error": {"message": "stream closed"}},
                    # The in-place retry opens another thread in the same job.
                    {"type": "thread.started", "thread_id": "thread-2"},
                    command(0, "/bin/zsh -lc 'pytest -q'", output="3 passed"),
                    {"type": "turn.completed", "usage": CODEX_USAGE},
                    {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 2000,
                            "cached_input_tokens": 1500,
                            "cache_write_input_tokens": 100,
                            "output_tokens": 70,
                            "reasoning_output_tokens": 10,
                        },
                    },
                ),
                encoding="utf-8",
            )
            trace = job_trace.read_output(job_trace.output_files(job_dir))
        self.assertEqual(trace.adapters, {"codex"})
        self.assertEqual((trace.sessions, trace.turns, trace.turns_failed), (2, 3, 1))
        usage = trace.as_dict()["usage"]
        # A failed turn reports no usage and is not counted as zero.
        self.assertEqual(
            (usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_input_tokens"]),
            (3000, 2300, 100),
        )
        self.assertEqual((usage["output_tokens"], usage["reasoning_output_tokens"]), (120, 30))
        # Codex counts cached input inside input_tokens.
        self.assertEqual((usage["prompt_tokens"], usage["total_tokens"]), (3000, 3120))
        self.assertEqual(usage["cache_hit_ratio"], 0.7667)
        self.assertEqual(len(trace.as_dict()["turn_usage"]), 2)
        summary = job_trace.summarize(
            trace,
            attempt_id="job-1-retry-1",
            auto_resumes=[],
            background_resumes=[],
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:01:40+00:00",
            active_seconds=95.26,
        )
        self.assertEqual(
            (summary["turns"], summary["attempts"], summary["retries"], summary["auto_resumes"]),
            (3, 2, 1, 0),
        )
        self.assertEqual((summary["wall_seconds"], summary["active_seconds"]), (100.0, 95.3))
        self.assertTrue(summary["usage_reported"])
        self.assertFalse(summary["partial"])

    def test_calls_carry_kind_text_exit_code_files_and_errors(self):
        long = "echo " + "x" * 1000
        trace = read(
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "item.started", "item": {"id": "s", "type": "command_execution", "command": "echo started"}},
            command(0, "/bin/zsh -lc 'echo hello'", output="hello"),
            command(1, "/bin/zsh -lc 'false'", code=3, output=""),
            command(2, long),
            command(3, "/bin/zsh -lc '*** Begin Patch\n*** Update File: src/b.py\n@@\n-x\n+y\n*** End Patch'"),
            change(4, "src/a.py", "docs/a.md"),
            {
                "type": "item.completed",
                "item": {
                    "id": "5",
                    "type": "mcp_tool_call",
                    "server": "continuity",
                    "tool": "lookup",
                    "arguments": {"query": "x"},
                    "result": '{"hits": 1}',
                    "status": "completed",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "6",
                    "type": "mcp_tool_call",
                    "server": "continuity",
                    "tool": "lookup",
                    "arguments": {"query": "y"},
                    "error": "timed out",
                    "status": "failed",
                },
            },
            {"type": "item.completed", "item": {"id": "7", "type": "web_search", "query": "example"}},
            {"type": "item.completed", "item": {"id": "8", "type": "reasoning", "text": "thinking"}},
            {"type": "item.completed", "item": {"id": "9", "type": "error", "message": "reconnecting"}},
            {"type": "error", "message": "stream error: closed"},
            "adapter: waiting for a slot",
            {"type": "turn.completed", "usage": CODEX_USAGE},
        )
        value = trace.as_dict()
        self.assertEqual(
            value["by_kind"],
            {"command": 4, "file_change": 1, "mcp_tool": 2, "web": 1},
        )
        self.assertEqual((value["tool_calls"], value["tool_calls_failed"]), (8, 2))
        self.assertEqual((value["commands"], value["commands_failed"]), (4, 1))
        first, failed, bounded = value["calls"][0], value["calls"][1], value["calls"][2]
        self.assertEqual(
            (first["kind"], first["text"], first["exit_code"], first["status"]),
            ("command", "echo hello", 0, "completed"),
        )
        self.assertEqual((failed["exit_code"], failed["status"]), (3, "failed"))
        self.assertEqual(len(bounded["text"]), 240)
        self.assertEqual(sorted(value["files"]), ["docs/a.md", "src/a.py", "src/b.py"])
        self.assertEqual(value["code_files"], ["src/a.py", "src/b.py"])
        self.assertEqual(value["files_changed"], 3)
        self.assertEqual(
            [error["message"] for error in value["errors"]],
            ["reconnecting", "stream error: closed"],
        )
        # Rows the trace does not read are counted, never parsed.
        self.assertEqual((value["rows_not_read"], value["non_json_rows"]), (2, 1))
        self.assertEqual((value["adapters"], value["sessions"], value["turns"]), (["codex"], 1, 1))

    def test_a_failed_turn_and_a_job_without_usage_are_not_zero_tokens(self):
        trace = read(
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "turn.failed", "error": "quota reached"},
        )
        summary = job_trace.summarize(trace)
        self.assertFalse(summary["usage_reported"])
        self.assertEqual(summary["turns"], 1)
        self.assertIsNone(summary["input_tokens"])
        self.assertIsNone(summary["total_tokens"])
        self.assertIsNone(summary["cache_hit_ratio"])
        self.assertIn("tokens=unreported", job_trace.usage_line(summary))
        self.assertEqual(job_trace.usage_short(summary), "tokens=unreported turns=1 tools=0/0")
        self.assertEqual(job_trace.usage_short({}), "")
        self.assertEqual(job_trace.usage_line(None), "")


class ClaudeTraceTests(unittest.TestCase):
    @staticmethod
    def assistant(identity, blocks, usage):
        return {
            "type": "assistant",
            "session_id": "session-1",
            "message": {
                "id": identity,
                "type": "message",
                "role": "assistant",
                "model": "example-model",
                "content": blocks,
                "stop_reason": "tool_use" if len(blocks) > 1 else None,
                "usage": usage,
            },
        }

    @staticmethod
    def result_for(tool, body, error=False):
        return {
            "type": "user",
            "session_id": "session-1",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": tool, "content": body, "is_error": error}
                ],
            },
        }

    def test_the_result_row_covers_the_run_and_each_call_is_read_once(self):
        early = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 5}
        later = {**early, "output_tokens": 40}
        trace = read(
            {"type": "system", "subtype": "init", "session_id": "session-1"},
            self.assistant("msg_1", [{"type": "text", "text": "Running the tests."}], early),
            self.assistant(
                "msg_1",
                [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest -q"}}],
                later,
            ),
            self.result_for("toolu_1", "3 passed"),
            self.assistant(
                "msg_2",
                [{"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "make"}}],
                {"input_tokens": 20, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1010, "output_tokens": 12},
            ),
            self.result_for("toolu_2", "make: *** [all] Error 2", error=True),
            self.assistant(
                "msg_3",
                [{"type": "tool_use", "id": "toolu_3", "name": "Edit", "input": {"file_path": "src/a.py", "old_string": "x", "new_string": "y"}}],
                later,
            ),
            self.result_for("toolu_3", "ok"),
            self.assistant(
                "msg_4",
                [{"type": "tool_use", "id": "toolu_4", "name": "mcp__continuity__lookup", "input": {"query": "a"}}],
                later,
            ),
            self.result_for("toolu_4", {"hits": 0}),
            self.assistant(
                "msg_5",
                [{"type": "tool_use", "id": "toolu_5", "name": "WebSearch", "input": {"query": "example"}}],
                later,
            ),
            self.result_for("toolu_5", "results"),
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "session-1",
                "num_turns": 5,
                "result": "Done.",
                "usage": {
                    "input_tokens": 50,
                    "cache_creation_input_tokens": 120,
                    "cache_read_input_tokens": 2000,
                    "output_tokens": 150,
                },
            },
        )
        self.assertEqual(trace.adapters, {"claude"})
        self.assertEqual((trace.turns, trace.sessions), (1, 1))
        usage = trace.as_dict()["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_input_tokens"]),
            (50, 2000, 120),
        )
        self.assertEqual((usage["output_tokens"], usage["reasoning_output_tokens"]), (150, 0))
        # Claude reports cached input beside input_tokens.
        self.assertEqual((usage["prompt_tokens"], usage["total_tokens"]), (2170, 2320))
        self.assertEqual(usage["cache_hit_ratio"], 0.9217)
        self.assertEqual(trace.by_kind, {"command": 2, "file_change": 1, "mcp_tool": 1, "web": 1})
        self.assertEqual(trace.test_runs, 1)
        self.assertEqual(
            [(call["exit_code"], call["status"]) for call in list(trace.recent_calls)[:2]],
            [(None, "completed"), (None, "failed")],
        )

    def test_an_exit_code_in_the_tool_result_marks_the_command_failed(self):
        trace = read(
            {"type": "system", "subtype": "init", "session_id": "session-1"},
            self.assistant(
                "msg_1",
                [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest -q"}}],
                {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1},
            ),
            self.result_for("toolu_1", "FAILED tests/x.py\n\nExit code 1"),
        )
        call = trace.recent_calls[0]
        self.assertEqual((call["text"], call["exit_code"], call["status"]), ("pytest -q", 1, "failed"))
        self.assertEqual(trace.commands_failed, 1)

    def test_a_run_without_its_result_row_keeps_the_usage_of_its_messages(self):
        first = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 5}
        trace = read(
            {"type": "system", "subtype": "init", "session_id": "session-1"},
            self.assistant("msg_1", [{"type": "text", "text": "Looking."}], first),
            # The same API call's second row repeats its id with the larger output count.
            self.assistant(
                "msg_1",
                [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}],
                {**first, "output_tokens": 40},
            ),
            self.result_for("toolu_1", "src"),
            self.assistant(
                "msg_2",
                [{"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "ls"}}],
                {"input_tokens": 12, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 30},
            ),
            self.result_for("toolu_2", "src"),
            # The run never wrote its result row; a new one starts.
            {"type": "system", "subtype": "init", "session_id": "session-2"},
            self.assistant(
                "msg_3",
                [{"type": "text", "text": "Done."}],
                {"input_tokens": 7, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 9},
            ),
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "session-2",
                "result": "Done.",
                "usage": {"input_tokens": 7, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 9},
            },
        )
        usage = trace.as_dict()["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_input_tokens"], usage["output_tokens"]),
            (10 + 12 + 7, 900, 100, 40 + 30 + 9),
        )
        self.assertEqual((trace.turns, trace.sessions), (2, 2))
        self.assertEqual(trace.turns_failed, 1)


class AgyTraceTests(unittest.TestCase):
    @staticmethod
    def step(index, name, state, parameters=None, output=None):
        info = {"name": name}
        if parameters is not None:
            info["parameters"] = parameters
        if output is not None:
            info["output"] = output
        return {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conversation-1",
                "step_index": index,
                "state": state,
                "step_type": "tool",
                "tool_name": name,
                "tool_info": info,
            },
        }

    @staticmethod
    def stamps():
        return "Created At: 2026-01-01T10:00:00+00:00\nCompleted At: 2026-01-01T10:00:01+00:00\n"

    def test_the_last_result_of_each_conversation_is_taken_never_the_sum(self):
        report = {"input_tokens": 100, "cache_read_tokens": 900, "cache_write_tokens": 50, "output_tokens": 40, "thinking_tokens": 20, "total_tokens": 140}
        trace = read(
            {"event": "init", "conversation_id": "conversation-1", "init": {"model": "example-agy"}},
            self.step(0, "run_command", "ACTIVE", {"CommandLine": "pytest -q"}),
            self.step(0, "run_command", "DONE", {"CommandLine": "pytest -q"}, self.stamps() + "Command exited with code 0.\n\nCommand output:\n3 passed"),
            self.step(1, "run_command", "DONE", {"CommandLine": "false"}, self.stamps() + "Command exited with code 2.\n\nCommand output:\nboom"),
            self.step(2, "edit_file", "DONE", {"Path": "src/a.py"}, "None"),
            self.step(3, "call_mcp_tool", "DONE", {"ServerName": "continuity", "ToolName": "lookup", "Arguments": {"query": "a"}}, "hit"),
            self.step(4, "mcp_server_fast_search", "DONE", {"query": "b"}, "hit"),
            self.step(5, "search_web", "DONE", {"query": "example"}, "page"),
            {"event": "step_update", "step_update": {"conversation_id": "conversation-1", "step_index": 6, "state": "DONE", "step_type": "agent_response", "text_delta": "Working."}},
            {"event": "result", "result": {"conversation_id": "conversation-1", "status": "ERROR", "error": "quota reached", "duration_seconds": 12.5, "num_turns": 3, "usage": report}},
            # The resume of the same conversation reports cumulative usage.
            {"event": "init", "conversation_id": "conversation-1", "init": {}},
            {"event": "result", "result": {"conversation_id": "conversation-1", "status": "SUCCESS", "response": "Done.", "duration_seconds": 3.0, "num_turns": 5, "usage": {"input_tokens": 150, "cache_read_tokens": 1400, "cache_write_tokens": 50, "output_tokens": 70, "thinking_tokens": 30, "total_tokens": 220}}},
            {"event": "init", "conversation_id": "conversation-2", "init": {}},
            {"event": "result", "result": {"conversation_id": "conversation-2", "status": "SUCCESS", "response": "Done.", "duration_seconds": 3.0, "num_turns": 1, "usage": {"input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5, "thinking_tokens": 0, "total_tokens": 15}}},
        )
        self.assertEqual(trace.adapters, {"agy"})
        self.assertEqual((trace.turns, trace.turns_failed, trace.sessions), (3, 1, 3))
        usage = trace.as_dict()["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_input_tokens"]),
            (160, 1400, 50),
        )
        self.assertEqual((usage["output_tokens"], usage["reasoning_output_tokens"]), (75, 30))
        self.assertEqual((usage["prompt_tokens"], usage["total_tokens"]), (1610, 1685))
        self.assertEqual(
            trace.by_kind,
            {"command": 2, "file_change": 1, "mcp_tool": 2, "web": 1},
        )
        self.assertEqual(
            [(call["text"], call["exit_code"], call["status"]) for call in list(trace.recent_calls)[:2]],
            [("pytest -q", 0, "completed"), ("false", 2, "failed")],
        )
        self.assertEqual(trace.as_dict()["files"], ["src/a.py"])
        self.assertEqual(trace.as_dict()["errors"][0]["message"], "quota reached")
        self.assertEqual(
            sorted(call["name"] for call in trace.recent_calls if call["kind"] == "mcp_tool"),
            ["continuity.lookup", "mcp_server_fast_search"],
        )

    def test_more_reasoning_than_output_is_kept_in_the_total(self):
        trace = read(
            {"event": "init", "conversation_id": "conversation-1", "init": {}},
            {"event": "result", "result": {"conversation_id": "conversation-1", "status": "SUCCESS", "usage": {"input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5, "thinking_tokens": 9, "total_tokens": 15}}},
        )
        usage = trace.as_dict()["usage"]
        self.assertEqual((usage["output_tokens"], usage["reasoning_output_tokens"]), (5, 9))
        self.assertEqual(usage["total_tokens"], 10 + 9)

    def test_stamps_in_an_output_do_not_make_it_change(self):
        rows = [
            self.step(index, "run_command", "DONE", {"CommandLine": "pgrep -f worker"}, self.stamps().replace("10:00:0%d" % index, "11:00:0%d" % index) + "Command exited with code 0.\n\nCommand output:\n(no output)")
            for index in range(5)
        ]
        trace = read({"event": "init", "conversation_id": "conversation-1", "init": {}}, *rows)
        self.assertEqual(warnings(trace), ["behaviour/tool-loop"])


class StreamingTests(unittest.TestCase):
    ROW = (
        '{"type":"item.completed","item":{"id":"item_%d","type":"command_execution",'
        '"command":"echo %d","aggregated_output":"%s","exit_code":0,"status":"completed"}}\n'
    )
    STARTED = (
        '{"type":"item.started","item":{"id":"item_%d","type":"command_execution",'
        '"command":"echo %d","status":"in_progress"}}\n'
    )

    def large_output(self, path, rows=1530):
        output = "0123456789abcdef" * 2048  # 32 KB that JSON would not escape
        with path.open("w", encoding="utf-8") as handle:
            handle.write('{"type":"thread.started","thread_id":"thread-1"}\n')
            for index in range(rows):
                handle.write(self.STARTED % (index, index))
                handle.write(self.ROW % (index, index, output))
            handle.write('{"type":"turn.completed","usage":%s}\n' % json.dumps(CODEX_USAGE))
        return path.stat().st_size

    def test_a_50_mb_output_streams_within_time_and_memory_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.jsonl"
            size = self.large_output(path)
            self.assertGreaterEqual(size, 50_000_000)
            started = time.perf_counter()
            trace = job_trace.read_output([path])
            elapsed = time.perf_counter() - started
            self.assertEqual(trace.commands, 1530)
            self.assertEqual(trace.as_dict()["usage"]["input_tokens"], 1000)
            # A few hundred milliseconds where this was written; the bound
            # leaves room for a slower host running other tests.
            self.assertLess(elapsed, 5.0, f"{size / 1e6:.0f} MB took {elapsed:.2f}s")
            tracemalloc.start()
            job_trace.read_output([path])
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        self.assertLess(peak, 16 * 1024 * 1024, "the file is streamed, never held whole")

    def test_an_oversized_line_and_an_unreadable_file_are_only_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.jsonl"
            huge = command(0, "echo " + "y" * (job_trace.MAX_LINE_BYTES + 10))
            path.write_text(stream(command(1, "echo small"), huge), encoding="utf-8")
            trace = job_trace.read_output([path, Path(directory) / "missing.jsonl"])
        self.assertEqual((trace.oversized_rows, trace.unreadable_files, trace.commands), (1, 1, 1))

    def test_state_stays_bounded_however_much_a_job_does(self):
        trace = job_trace.Trace()
        for index in range(5000):
            trace.feed(command(index, f"build-{index}.sh", 1, "error"))
            trace.feed(change(index, f"src/file-{index}.py"))
        value = trace.as_dict()
        self.assertEqual((value["tool_calls"], value["commands"]), (10000, 5000))
        self.assertEqual(len(value["calls"]), job_trace.MAX_CALLS)
        self.assertEqual((len(trace.files), len(value["files"])), (job_trace.MAX_TRACKED, job_trace.MAX_FILES))
        self.assertLessEqual(len(value["errors"]), job_trace.MAX_ERRORS)
        self.assertEqual(value["repeated_failures"], {})
        self.assertLessEqual(len(value["loops"]), job_trace.MAX_DIAGNOSTICS)
        self.assertLessEqual(len(json.dumps(value)), 1_100_000)


class CommandClassifierTests(unittest.TestCase):
    """What counts as a test, a check or a build, on the shapes jobs really run."""

    CASES = [
        # Common runners, behind the wrappers a job really uses.
        ("test", "pytest -q tests/"),
        ("test", "python -m unittest tests.test_a 2>&1 | tail -5"),
        ("test", "timeout -k 10 600 mvn -q -Dtest=X test"),
        ("test", "flock -w 5400 build.lock env TMPDIR=/tmp ctest --test-dir build"),
        ("test", "flock -n build.lock -c 'pytest -q'"),
        ("test", "sudo -u www-data pytest -q"),
        ("test", "nice -n 10 pytest -q tests/"),
        ("test", "buildslot.sh bash -o pipefail -c 'cd web && mvn -q -Dtest=X test'"),
        ("test", "cargo test --release"),
        ("test", "go test ./..."),
        ("test", "dotnet test tests/Unit.csproj"),
        ("test", "make -C build test"),
        ("test", "npm run -s e2e"),
        ("test", "pnpm --filter web test:unit"),
        ("test", "yarn workspace web test"),
        ("test", "npx vitest run"),
        ("test", "sh tests/host-path-rank/run.sh"),
        ("test", "cd web && pnpm build:platform && ONLY=08 node /var/tmp/e2e/run.mjs"),
        ("test", "python3 test/d7-smoke/run.py --boot-local"),
        ("test", "g++ tests/unit/x.cpp -o /tmp/x && /tmp/x"),
        ("test", "ssh host 'cd x && cmake --build build && ctest --test-dir build'"),
    ("test", "ssh -p 22 -i key -l user host 'make test'"),
        ("test", "bash -s <<'EOF'\nset -e\nctest --test-dir build\nEOF\necho done"),
        ("test", "set -u log=$(mktemp /var/tmp/run.XXXXXX) if nice node tools/ts-node.js web/readiness.test.ts"),
        ("test", "for f in tests/*.py; do pytest -q \"$f\" || break; done"),
        ("test", "( cd web && pnpm test:flow ) 2>&1 | tail -20"),
        ("test", "timeout 600 java -cp \"target/classes:target/test-classes\" org.junit.platform.console.ConsoleLauncher"),
        ("check", "pnpm typecheck"),
        ("check", "pnpm run ci:full"),
        ("check", "pnpm exec biome check --write apps/server/src/x.ts"),
        ("check", "cargo fmt --check"),
        ("check", "cargo clippy --all-targets"),
        ("check", "go vet ./..."),
        ("check", "mvn -pl app -am verify -Dit.test=X"),
        ("check", "gradlew -p x verify"),
        ("check", "python3 tools/ci/product_ci.py gate --platform /x"),
        ("check", "python3 tools/compliance/source_guard.py ."),
        ("check", "python3 tools/architecture/x.py --check"),
        ("check", "python3 tools/authority/source_index.py verify"),
        ("check", "python3 -m py_compile tools/x.py"),
        ("check", "bash -n deploy/x.sh"),
        ("check", "clang-format --dry-run --Werror src/a.cpp"),
        ("check", "ruff check src"),
        ("check", "rustfmt --edition 2024 --check src-tauri/src/exit_state.rs"),
        ("check", "black --check src/"),
        ("build", "cmake -S . -B build -G Ninja"),
        ("build", "cmake --build build --target a"),
        ("build", "clang-format -i src/a.cpp && flock -w 30 build.lock cmake --build build"),
        ("build", "ninja -C build"),
        ("build", "make"),
        ("build", "dotnet build src/A/A.csproj"),
        ("build", "bash tools/ci/build.sh"),
        ("build", "mvn clean install"),
        # Reading, writing, installing and the shell's own test are none of these.
        (None, "grep -rn 'def test_' src/"),
        (None, "rg -n 'ctest|test_' CMakeLists.txt"),
        (None, "sed -n '30,170p;565,680p' runtime/tests/clipboard_session_test.cpp"),
        (None, "sha256sum web/test/a.mjs"),
        (None, "cat > notes.md <<'EOF'\ntest\ncheck\nEOF\nls"),
        (None, "git add tests/x.py && git commit -m 'add tests'"),
        (None, "git diff HEAD^ HEAD --check"),
        (None, "pip install pytest"),
        (None, "npm install --frozen-lockfile"),
        (None, "npm ci"),
        (None, "npm run dev"),
        (None, "cargo fmt"),
        (None, "clang-format -i src/a.cpp"),
        (None, "go run ./cmd/tool"),
        (None, "python3 -c 'import os; p=\"/x/test/a.test.ts\"; os.remove(p)'"),
        (None, "python3 bench/readiness configure --platform-dir /x"),
        (None, "python3 -m json.tool x.json >/dev/null && echo OK"),
        (None, "test -f /var/tmp/done && cat /var/tmp/done"),
        (None, "! test -f /var/tmp/done && echo waiting"),
        (None, "while :; do sleep 5; done"),
        (None, "rustfmt --edition 2024 src/main.rs"),
        (None, "java -jar app.jar"),
        (None, "echo if for done"),
        (None, "[ -f /x ] && echo yes"),
        (None, "ssh host 'df -h /var/tmp; test -d /srv/x/y; echo ok=$?'"),
        (None, "echo 'cd /a && pytest'"),
        (None, "git commit -m 'fix: run cd /a && pytest'"),
        (None, "rg 'cmake --build|ctest' CMakeLists.txt"),
        (None, "inbox --project-id p --recipient c --body 'cd /x && pytest'"),
        (None, "flock -w 5 lock python3 - <<'PY'\nimport subprocess\nsubprocess.run(['ctest'])\nPY\necho done"),
        (None, "echo 'all tests passed'"),
    ]

    def test_runners_their_wrappers_and_their_look_alikes(self):
        matcher = job_trace.TestCommands()
        for expected, command in self.CASES:
            with self.subTest(command=command):
                self.assertEqual(matcher.classify(job_trace._reading(command)), expected)
        # The same command is read once, with the same answer.
        self.assertEqual(matcher.classify("pytest -q"), "test")
        self.assertEqual(len(matcher._classes), len(self.CASES) + 1)

    def test_a_registered_command_counts_in_its_long_and_its_short_form(self):
        matcher = job_trace.TestCommands(
            ("tools/verify.sh --quick", ".venv/bin/python -m ruff check src")
        )
        self.assertEqual(matcher.classify("tools/verify.sh --quick --only x"), "registered")
        self.assertEqual(matcher.classify("ruff check src"), "registered")
        self.assertIsNone(matcher.classify("ruff format src"))
        self.assertEqual(job_trace.TestCommands(("python -c 'x'",)).signatures, [])
        # Given as a function, the registered commands are read once, at the
        # first command: a job refused before it starts loads no policy.
        loads = []

        def policy():
            loads.append(1)
            return ["tools/verify.sh --quick"]

        lazy = job_trace.TestCommands(policy)
        self.assertEqual((lazy.signatures, loads), ([], []))
        self.assertEqual(lazy.classify("pytest -q"), "test")
        self.assertEqual(lazy.classify("tools/verify.sh --quick"), "registered")
        self.assertEqual(loads, [1])

        def broken():
            raise OSError("policy unreadable")

        self.assertEqual(job_trace.TestCommands(broken).classify("pytest -q"), "test")

    def test_a_changed_file_is_run_only_by_what_executes_it(self):
        matcher = job_trace.TestCommands()
        matcher.changed.update({"gen.py", "gen.ps1", "gen.cmd", "run.sh", "a.py"})
        for command in (
            "python3 tools/gen.py --out x",
            "./gen.py",
            "bash deploy/run.sh",
            "systemd-run --user --unit=x /opt/run.sh",
            "ssh host 'python3 ~/gen.py'",
            "node gen.py",
            "ssh host 'powershell -NoProfile -NonInteractive -File C:\\work\\gen.ps1'",
            "ssh host 'cmd /c C:\\work\\gen.cmd'",
        ):
            with self.subTest(command=command):
                self.assertTrue(matcher.runs_changed(job_trace._reading(command)))
        for command in (
            "cat src/a.py",
            "git add src/a.py && git commit -m 'a'",
            "rg -n 'def ' src/a.py",
            "sed -i 's/x/y/' src/a.py",
            "clang-format -i src/a.py",
            "scp src/a.py host:/tmp/",
            "echo src/a.py",
        ):
            with self.subTest(command=command):
                self.assertFalse(matcher.runs_changed(job_trace._reading(command)))
        self.assertFalse(job_trace.TestCommands().runs_changed("python3 gen.py"))


class BehaviourTests(unittest.TestCase):
    def test_repeated_failure_needs_three_back_to_back_failures_with_one_output(self):
        trace = read(*[command(index, "build.sh", 1, "error E7") for index in range(3)])
        self.assertEqual(warnings(trace), ["behaviour/repeated-failure"])
        report = job_trace.behaviour_report(trace)
        message = report["diagnostics"][0]["message"]
        self.assertIn("failed 3 times in a row with the same output", message)
        self.assertIn("build.sh", message)
        self.assertEqual(report["counts"], {"errors": 0, "warnings": 1, "total": 1})
        # Two are not enough, and a success starts over.
        self.assertEqual(warnings(read(*[command(i, "build.sh", 1, "x") for i in range(2)])), [])
        self.assertEqual(
            warnings(
                read(
                    command(0, "build.sh", 1, "x"),
                    command(1, "build.sh", 1, "x"),
                    command(2, "build.sh", 0, "ok"),
                    command(3, "build.sh", 1, "x"),
                    command(4, "build.sh", 1, "x"),
                )
            ),
            [],
        )

    def test_repeated_failure_ignores_a_moving_output_a_wait_and_other_work(self):
        # A failing poll whose output moves waits for something that moves.
        moving = read(*[command(i, "tail -n 2 build.log", 1, f"{i} of 10 built") for i in range(5)])
        waited = read(*[command(i, "sleep 30; test -f done && cat done", 1, "") for i in range(4)])
        # The same poll failing again after other work is not back to back.
        apart = read(
            command(0, "test -f done", 1, ""),
            command(1, "test -f done", 1, ""),
            command(2, "git status --short", 0, ""),
            command(3, "test -f done", 1, ""),
            change(4, "notes.md"),
            command(5, "test -f done", 1, ""),
        )
        for trace in (moving, waited, apart):
            self.assertEqual(warnings(trace), [])
        # The totals still say how often each command failed.
        self.assertEqual(apart.failure_totals, {"test -f done": 4})

    def test_tool_loop_needs_five_identical_calls_answered_the_same(self):
        trace = read(*[INBOX] * 5)
        self.assertEqual(warnings(trace), ["behaviour/tool-loop"])
        message = job_trace.behaviour_report(trace)["diagnostics"][0]["message"]
        self.assertIn("ran 5 times in a row and returned the same result each time", message)
        self.assertIn("continuity.inbox", message)
        self.assertEqual(warnings(read(*[INBOX] * 4)), [])
        changing = read(*[command(i, "tail -n 2 build.log", 0, f"{i} of 10 built") for i in range(6)])
        sleeping = read(*[command(i, "sleep 30; tail -n 2 build.log", 0, "same") for i in range(6)])
        edits = read(*[change(i, "src/a.py") for i in range(6)])
        for trace in (changing, sleeping, edits):
            self.assertNotIn("behaviour/tool-loop", warnings(trace))
        # Another call in between ends the run.
        self.assertEqual(
            warnings(read(INBOX, INBOX, INBOX, INBOX, command(9, "echo hi", 0, "hi"), INBOX)),
            [],
        )

    def test_one_run_is_reported_once(self):
        trace = read(*[command(index, "build.sh", 1, "error E7") for index in range(6)])
        self.assertEqual(warnings(trace), ["behaviour/repeated-failure"])

    def test_untested_change_needs_a_test_or_check_after_the_last_code_change(self):
        late = read(command(0, "pytest -q", 0, "3 passed"), change(1, "src/a.py"))
        self.assertEqual(warnings(late), ["behaviour/untested-change"])
        message = job_trace.behaviour_report(late)["diagnostics"][0]
        self.assertEqual((message["severity"], message["path"]), ("warning", "src/a.py"))
        self.assertIn("1 code or config file(s) changed", message["message"])
        runners = (
            "python -m unittest tests.test_a",
            "npm test",
            "pnpm test",
            "yarn test",
            "cargo test",
            "go test ./...",
            "dotnet test",
            "ctest --test-dir build",
            "make test",
            "ruff check src",
            "tools/verify.sh --quick",
        )
        for runner in runners:
            with self.subTest(runner=runner):
                checked = read(
                    command(0, "pytest -q", 0),
                    change(1, "src/a.py"),
                    command(2, runner, 0),
                    test_commands=("tools/verify.sh --quick",),
                )
                self.assertEqual(warnings(checked), [])
                self.assertEqual(checked.check_runs, 2)
        # Only documents changed, or the job was interrupted before it could test.
        self.assertEqual(warnings(read(change(0, "docs/guide.md"), change(1, "NOTES.txt"))), [])
        self.assertEqual(warnings(read(change(0, "README"))), [])
        # Nor a marker, a licence or the evidence written about a run.
        self.assertEqual(
            warnings(read(change(0, "out/STOP"), change(1, "LICENSE"), change(2, "evidence/review-verification.json"))),
            [],
        )
        self.assertEqual(warnings(read(change(0, "deploy/compose.yml"))), ["behaviour/untested-change"])
        self.assertEqual(warnings(read(change(0, "Makefile"))), ["behaviour/untested-change"])
        self.assertEqual(warnings(read(command(0, "pytest -q", 0), change(1, "src/a.py")), completed=False), [])
        # A build alone does not test, and a build file is code.
        self.assertEqual(warnings(read(change(0, "src/a.py"), command(1, "cmake --build build", 0))), ["behaviour/untested-change"])
        self.assertEqual(warnings(read(change(0, "CMakeLists.txt"))), ["behaviour/untested-change"])
        self.assertEqual(warnings(read(command(0, "grep -n 'ctest|test_' CMakeLists.txt", 0), change(1, "src/a.py"))), ["behaviour/untested-change"])
        self.assertEqual(warnings(read(command(0, "cmake --build build", 0), change(1, "src/a.py"))), ["behaviour/untested-change"])

    def test_untested_change_accepts_the_ways_a_job_really_tests(self):
        after = (
            "flock -w 5400 build.lock ctest --test-dir build",
            "buildslot.sh bash -o pipefail -c 'cd web && mvn -q -Dtest=X test'",
            "ssh host 'cd x && cmake --build build && ctest --test-dir build'",
            "pnpm test:flow",
            "pnpm typecheck",
            "npm run -s e2e",
            "python3 tools/ci/product_ci.py gate --platform /x",
            "python3 tools/architecture/x.py --check",
            "bash -n deploy/run.sh",
            "bash -s <<'EOF'\nset -e\nctest --test-dir build\nEOF",
            # The change itself was run.
            "python3 tools/gen.py --out x",
            "ssh host 'python3 ~/gen.py'",
        )
        for runner in after:
            with self.subTest(runner=runner):
                trace = read(change(0, "tools/gen.py", "src/a.py"), command(1, runner, 0))
                self.assertEqual(warnings(trace), [])
        for reader in ("cat src/a.py", "git add src/a.py", "npm install", "cmake --build build", "git diff HEAD --check"):
            with self.subTest(reader=reader):
                self.assertEqual(
                    warnings(read(change(0, "src/a.py"), command(1, reader, 0))),
                    ["behaviour/untested-change"],
                )

    def test_the_report_passes_with_warnings_and_becomes_a_section(self):
        trace = read(
            change(0, "src/a.py"),
            command(1, "build.sh", 1, "error E7"),
            command(2, "build.sh", 1, "error E7"),
            command(3, "build.sh", 1, "error E7"),
        )
        report = job_trace.behaviour_report(trace)
        self.assertEqual(report["checks"][0]["status"], "pass")
        self.assertEqual(report["counts"], {"errors": 0, "warnings": 2, "total": 2})
        self.assertEqual(report["changed_files"], ["src/a.py"])
        self.assertTrue(all(value["severity"] == "warning" for value in report["diagnostics"]))
        section = job_trace.behaviour_section(report)
        self.assertTrue(section.startswith("## Behaviour\n\n"))
        self.assertIn("warning [behaviour/repeated-failure]", section)
        self.assertIn("warning [behaviour/untested-change]", section)
        self.assertIn("; fix:", format_diagnostic(report["diagnostics"][0]))
        self.assertEqual(job_trace.behaviour_section(job_trace.behaviour_report(read())), "")


class AggregationTests(unittest.TestCase):
    RECORDS = [
        {
            "job_status": "completed",
            "model": "model-a",
            "task_id": "card-1",
            "assignee": "worker-1",
            "usage": {
                "usage_reported": True,
                "input_tokens": 100,
                "cached_input_tokens": 50,
                "cache_write_input_tokens": 0,
                "output_tokens": 10,
                "reasoning_output_tokens": 0,
                "prompt_tokens": 100,
                "total_tokens": 110,
                "wall_seconds": 10.0,
                "turns": 1,
                "tool_calls": 4,
                "tool_calls_failed": 1,
                "retries": 0,
                "auto_resumes": 0,
                "commands": 3,
                "files_changed": 1,
            },
        },
        {
            "job_status": "failed",
            "model": "model-a",
            "task_id": "card-2",
            "assignee": "worker-1",
            "usage": {
                "usage_reported": True,
                "input_tokens": 300,
                "cached_input_tokens": 100,
                "cache_write_input_tokens": 0,
                "output_tokens": 30,
                "reasoning_output_tokens": 0,
                "prompt_tokens": 300,
                "total_tokens": 330,
                "wall_seconds": 30.0,
                "turns": 4,
                "tool_calls": 10,
                "tool_calls_failed": 3,
                "retries": 1,
                "auto_resumes": 1,
                "commands": 8,
                "files_changed": 2,
            },
        },
        {
            "job_status": "completed",
            "model": "model-b",
            "task_id": "card-1",
            "assignee": "worker-2",
            "usage": {
                "usage_reported": True,
                "input_tokens": 200,
                "cached_input_tokens": 200,
                "cache_write_input_tokens": 0,
                "output_tokens": 20,
                "reasoning_output_tokens": 0,
                "prompt_tokens": 200,
                "total_tokens": 220,
                "wall_seconds": 20.0,
                "turns": 2,
                "tool_calls": 5,
                "tool_calls_failed": 0,
                "retries": 0,
                "auto_resumes": 0,
                "commands": 5,
                "files_changed": 1,
            },
        },
        {"job_status": "completed", "model": "model-b", "task_id": "card-3", "assignee": "worker-3"},
    ]

    def test_figures_never_count_an_unreported_job_as_zero(self):
        figures = job_trace.figures(self.RECORDS)
        self.assertEqual(
            (figures["jobs"], figures["completed"], figures["failed"]),
            (4, 3, 1),
        )
        self.assertEqual((figures["jobs_with_usage"], figures["jobs_without_usage"]), (3, 1))
        self.assertEqual(
            (figures["tokens"]["input_tokens"], figures["tokens"]["total"]),
            (600, 660),
        )
        self.assertEqual(figures["median_tokens"], {"input": 200.0, "output": 20.0, "total": 220.0})
        self.assertEqual(figures["cache_hit_ratio"], 0.5833)
        self.assertEqual(figures["median_wall_seconds"], 20.0)
        self.assertEqual(figures["failed_tool_call_ratio"], 0.2105)
        self.assertEqual((figures["retries"], figures["auto_resumes"], figures["files_changed"]), (1, 1, 4))

    def test_groups_by_model_card_or_assignee(self):
        models = job_trace.aggregate(self.RECORDS, by="model")
        self.assertEqual([row["key"] for row in models], ["model-a", "model-b"])
        self.assertEqual(
            (models[0]["jobs"], models[0]["completed"], models[0]["failed"], models[0]["tokens"]["input_tokens"]),
            (2, 1, 1, 400),
        )
        self.assertEqual((models[1]["jobs"], models[1]["tokens"]["input_tokens"]), (1, 200))
        cards = job_trace.aggregate(self.RECORDS, by="card")
        self.assertEqual([(row["key"], row["jobs"]) for row in cards], [("card-1", 2), ("card-2", 1)])
        assignees = job_trace.aggregate(self.RECORDS, by="assignee")
        self.assertEqual([(row["key"], row["jobs"]) for row in assignees], [("worker-1", 2), ("worker-2", 1)])
        with self.assertRaises(ValueError):
            job_trace.aggregate(self.RECORDS, by="channel")

    def test_the_text_table_has_a_header_one_line_per_group_and_a_total(self):
        totals = job_trace.figures(self.RECORDS)
        table = job_trace.usage_table(
            {
                "by": "model",
                "project_id": "sample",
                "since": "7d",
                "jobs": 4,
                "jobs_with_usage": 3,
                "jobs_without_usage": 1,
                "rescanned": 0,
                "totals": totals,
                "groups": job_trace.aggregate(self.RECORDS, by="model"),
            }
        )
        lines = table.splitlines()
        self.assertIn("usage by model project=sample since=7d: jobs=4 with_usage=3 without_usage=1", lines[0])
        self.assertEqual(len(lines), 6)
        self.assertTrue(lines[2].startswith("total"))
        self.assertTrue(lines[3].startswith("model-a") and lines[4].startswith("model-b"))
        self.assertTrue(lines[5].startswith("jobs without usage"))
        self.assertIn("jobs without usage ended without a usage report", table)


def stored_usage(**overrides):
    """A usage summary as a finished job stores it."""
    return {
        "schema_version": job_trace.USAGE_SCHEMA,
        "adapter": "codex",
        "input_tokens": 1000,
        "cached_input_tokens": 800,
        "cache_write_input_tokens": 0,
        "output_tokens": 50,
        "reasoning_output_tokens": 20,
        "prompt_tokens": 1000,
        "total_tokens": 1050,
        "cache_hit_ratio": 0.8,
        "usage_reported": True,
        "turns": 1,
        "sessions": 1,
        "attempts": 1,
        "retries": 0,
        "auto_resumes": 0,
        "tool_calls": 2,
        "tool_calls_failed": 0,
        "commands": 2,
        "commands_failed": 0,
        "check_commands": 1,
        "files_changed": 1,
        "wall_seconds": 12.0,
        "active_seconds": 9.5,
        "partial": False,
        **overrides,
    }


class UsageReportTests(unittest.TestCase):
    """continuity worker usage over a data root of finished jobs, with and without a rescan."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        register_project(self.data, project_id="sample", control_root=self.tmp)
        self.now = datetime.now(UTC)
        self.history = {}
        self.index = {}
        output = stream(
            {"type": "thread.started", "thread_id": "thread-1"},
            command(0, "pytest -q", 0, "3 passed"),
            command(1, "pytest -q", 0, "3 passed"),
            {"type": "turn.completed", "usage": CODEX_USAGE},
            {"type": "turn.completed", "usage": {**CODEX_USAGE, "input_tokens": 2000, "cached_input_tokens": 1500}},
        )
        self.job("job-plain", "card-1", "model-a", "completed", output)
        self.job("job-stored", "card-2", "model-a", "failed", output, usage=stored_usage(input_tokens=7))
        self.job("job-old", "card-3", "model-b", "failed", output, finished=self.now - timedelta(days=400))
        self.job("job-cut", "card-4", "model-b", "completed", output, result={"log_truncated": True})
        self.job("job-running", "card-5", "model-b", "running", output)
        self.job("job-silent", "card-6", "model-b", "completed")
        (self.data / "projects/sample/worker-job-history.json").write_text(
            json.dumps(self.history), encoding="utf-8"
        )
        (self.data / "projects/sample/worker-jobs.json").write_text(
            json.dumps(self.index), encoding="utf-8"
        )

    def job(self, job_id, card, model, status, output=None, *, usage=None, result=None, finished=None):
        ended = status in job_trace.ENDED
        finished = (finished or self.now).isoformat()
        directory = self.data / "projects/sample/worker-jobs" / job_id
        directory.mkdir(parents=True)
        document = {
            "job_id": job_id,
            "task_id": card,
            "model": model,
            "assignee": "worker-1",
            "status": status,
            "job_status": status,
            "dispatched_at": finished,
            "started_at": finished,
            **({"finished_at": finished} if ended else {}),
            **({"usage": usage} if usage else {}),
        }
        (directory / "job.json").write_text(json.dumps(document), encoding="utf-8")
        (directory / "result.json").write_text(
            json.dumps(
                {
                    "status": status,
                    "attempt_id": job_id + "-retry-1",
                    "auto_resume": [{"attempt": 1}],
                    **({"finished_at": finished} if ended else {}),
                    **(result or {}),
                }
            ),
            encoding="utf-8",
        )
        if output is not None:
            (directory / "output.jsonl").write_text(output, encoding="utf-8")
        self.history[job_id] = {
            key: value
            for key, value in {**document, "status": status, "job_status": status}.items()
            if key != "usage" or usage
        }
        self.index[card] = {**document, "task_id": card}

    def read(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def test_rescan_reads_jobs_stored_without_usage_and_keeps_the_result(self):
        report = usage_report(self.data, project_id="sample", since="all", rescan=True)
        self.assertEqual(report["rescanned"], 3)
        self.assertEqual((report["jobs"], report["jobs_with_usage"], report["jobs_without_usage"]), (5, 4, 1))
        base = self.data / "projects/sample"
        usage = self.read(base / "worker-jobs/job-plain/job.json")["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["output_tokens"], usage["turns"], usage["attempts"], usage["retries"]),
            (3000, 100, 2, 2, 0),
        )
        self.assertEqual(usage["auto_resumes"], 1)
        self.assertFalse(usage["partial"])
        self.assertEqual(self.read(base / "worker-job-history.json")["job-plain"]["usage"], usage)
        self.assertEqual(self.read(base / "worker-jobs.json")["card-1"]["usage"], usage)
        # The job that already stored its usage is left alone, a cut log is marked partial.
        self.assertEqual(self.read(base / "worker-jobs/job-stored/job.json")["usage"]["input_tokens"], 7)
        self.assertTrue(self.read(base / "worker-jobs/job-cut/job.json")["usage"]["partial"])
        self.assertNotIn("usage", self.read(base / "worker-jobs/job-silent/job.json"))
        self.assertEqual(usage_report(self.data, project_id="sample", since="all", rescan=True)["rescanned"], 0)

    def test_the_window_the_grouping_and_the_totals(self):
        report = usage_report(self.data, project_id="sample", since="all", by="model")
        self.assertEqual(report["rescanned"], 0)
        self.assertEqual((report["jobs"], report["jobs_with_usage"]), (5, 1))
        self.assertEqual([row["key"] for row in report["groups"]], ["model-a"])
        week = usage_report(self.data, project_id="sample", since="7d", by="card")
        self.assertEqual(week["jobs"], 4)  # the 400-day-old job is outside the window
        self.assertEqual(week["by"], "card")
        self.assertEqual(report["schema_version"], job_trace.AGGREGATE_SCHEMA)
        with self.assertRaises(ValueError):
            usage_report(self.data, project_id="sample", by="channel")
        self.assertEqual(_usage_cutoff("12h").tzinfo, UTC)
        self.assertIsNotNone(_usage_cutoff("90m"))
        with self.assertRaises(ValueError):
            _usage_cutoff("soon")
        with self.assertRaises(ValueError):
            _usage_cutoff("2026-01-01T00:00:00")

    def test_report_lines_carry_the_usage_and_the_behaviour_warnings(self):
        self.index["card-2"]["usage"] = stored_usage(input_tokens=7)
        (self.data / "projects/sample/worker-jobs.json").write_text(
            json.dumps(self.index), encoding="utf-8"
        )
        lines = _usage_report_lines(self.data, "sample", "card-2").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("usage: in=7 cached=800 cache_write=0 out=50 reasoning=20 cache_hit=80.0% | turns=1 attempts=1 retries=0 auto_resumes=0 | tools=2 failed=0"))
        self.assertIn("wall=12.0s active=9.5s | adapter=codex", lines[0])
        self.index["card-2"]["behaviour"] = {
            "status": "recorded",
            "diagnostics": [
                {
                    "severity": "warning",
                    "check_id": "behaviour/tool-loop",
                    "message": "the same tool call ran 6 times in a row",
                }
            ],
        }
        (self.data / "projects/sample/worker-jobs.json").write_text(
            json.dumps(self.index), encoding="utf-8"
        )
        lines = _usage_report_lines(self.data, "sample", "card-2").splitlines()
        self.assertEqual(lines[1], "behaviour: 1 warning(s)")
        self.assertEqual(lines[2], "warning [behaviour/tool-loop] the same tool call ran 6 times in a row")
        self.assertEqual(_usage_report_lines(self.data, "sample", "card-9"), "")


class WakeMessageTests(unittest.TestCase):
    def test_the_wake_message_carries_one_bounded_usage_line(self):
        summary = job_trace.summarize(
            read(command(0, "pytest -q", 0), command(1, "false", 1)),
            attempt_id="job-1",
            wall_seconds=65.4,
        )
        short = job_trace.usage_short(summary)
        self.assertTrue(short.startswith("tokens=unreported turns=0 tools=2/1 wall=65s"), short)
        self.assertLessEqual(len(short.encode("utf-8")), 240)
        huge = job_trace.usage_short(stored_usage(input_tokens=10**15, cached_input_tokens=10**15, wall_seconds=10**7))
        self.assertLessEqual(len(huge.encode("utf-8")), 240)
        self.assertTrue(huge.startswith("in=1000000000000000 cached=1000000000000000 out=50 turns=1"))
        self.assertIn("partial=true", job_trace.usage_short(stored_usage(partial=True)))
        self.assertEqual(job_trace.usage_line(stored_usage()).count("\n"), 0)
        self.assertIn("in=1000 cached=800 cache_write=0 out=50 reasoning=20 cache_hit=80.0%", job_trace.usage_line(stored_usage()))

    def test_the_message_stays_within_its_byte_bound_with_and_without_usage(self):
        row = _wake_row(
            "sample",
            {
                "job_id": "job-1",
                "status": "completed",
                "usage": "in=10 cached=5 out=1 turns=1 tools=2/0 wall=3s",
                "error_excerpt": "x" * 600,
            },
        )
        message = _message("sample", row)
        self.assertIn("\nusage=in=10 cached=5 out=1 turns=1 tools=2/0 wall=3s\n", message)
        self.assertLessEqual(len(message.encode("utf-8")), 8192)
        bare = _wake_row("sample", {"job_id": "job-2", "status": "failed"})
        self.assertIsNone(bare["usage"])
        self.assertNotIn("usage=", _message("sample", bare))
        with tempfile.TemporaryDirectory() as directory:
            request_wake(directory, "sample", "task", job_id="job-2", status="failed", usage="   ")
            stored = [
                change
                for change in list_changes(directory, project_id="sample")["changes"]
                if change.get("event") == "controller.wake-requested"
            ]
        self.assertNotIn("usage", stored[0])

    def test_a_request_keeps_only_the_first_240_characters(self):
        with tempfile.TemporaryDirectory() as directory:
            request_wake(
                directory,
                "sample",
                "task",
                job_id="job-1",
                status="completed",
                usage="u" * 1000,
            )
            changes = [
                change
                for change in list_changes(directory, project_id="sample")["changes"]
                if change.get("event") == "controller.wake-requested"
            ]
        self.assertEqual(len(changes[0]["usage"]), 240)


class SupervisorUsageTest(unittest.TestCase):
    """The supervisor's terminal event and wake request carry the short usage."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        register_project(self.data, project_id="sample", control_root=self.tmp, repository_roots=[])
        add_task(
            self.data,
            project_id="sample",
            task_id="task",
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Run",
            objective="Run",
            next_action="Run",
            exit_criteria=["pass"],
            assignee="worker",
        )
        self.thread = self.tmp / "thread"

    def events(self, name):
        return [
            change
            for change in list_changes(self.data, project_id="sample", max_results=500)["changes"]
            if change.get("event") == name
        ]

    def test_the_terminal_event_and_the_wake_request_carry_the_short_usage(self):
        capture = Capture(self.tmp / "capture")
        self.addCleanup(capture.close)
        rows = [
            {"type": "thread.started", "thread_id": "thread-1"},
            command(0, "pytest -q", 0, "3 passed"),
            command(1, "false", 1, ""),
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 1200, "cached_input_tokens": 1000, "cache_write_input_tokens": 0, "output_tokens": 80, "reasoning_output_tokens": 30},
            },
        ]
        result = run_attempt(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            command=[sys.executable, "-c", printer(rows), "{prompt}"],
            thread_file=str(self.thread),
            attempt_id="job-" + uuid.uuid4().hex[:16],
            heartbeat_seconds=0.05,
            idle_timeout_seconds=30,
            timeout_seconds=60,
            on_output=capture,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertGreaterEqual(result["active_seconds"], 0)
        event = self.events("job.completed")[-1]
        self.assertTrue(event["usage"].startswith("in=1200 cached=1000 out=80 turns=1 tools=2/1 wall="), event)
        wake = self.events("controller.wake-requested")[-1]
        message = _message("sample", _wake_row("sample", wake))
        self.assertIn("usage=" + event["usage"], message)
        self.assertLessEqual(len(message.encode("utf-8")), 8192)


class JobEndTests(EmptyRoundGuardBase):
    """A dispatched job stores its usage and its behaviour warnings everywhere they are read."""

    ROWS = [
        {"type": "thread.started", "thread_id": "owned-thread"},
        {"type": "turn.started"},
        {"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "ls", "status": "in_progress"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution", "command": "ls", "aggregated_output": "src", "exit_code": 0, "status": "completed"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "false", "aggregated_output": "", "exit_code": 1, "status": "failed"}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "file_change", "status": "completed", "changes": [{"path": "src/parse.py", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-a\n+b"}]}},
        {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "# Report\n\nChanged src/parse.py."}},
        {"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 1000, "cache_write_input_tokens": 0, "output_tokens": 80, "reasoning_output_tokens": 30}},
    ]

    def setUp(self):
        super().setUp()
        argv = [sys.executable, "-c", printer(self.ROWS), "{prompt}"]
        configure(
            self.data,
            model="tracer",
            provider="custom",
            argv=argv,
            resume_argv=[*argv, "{thread_id}"],
        )

    def test_usage_and_behaviour_are_stored_and_shown(self):
        result = self.dispatch(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        self.assertEqual(result["status"], "completed", result)
        usage = result["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"], usage["reasoning_output_tokens"]),
            (1200, 1000, 80, 30),
        )
        self.assertEqual((usage["prompt_tokens"], usage["total_tokens"], usage["cache_hit_ratio"]), (1200, 1280, 0.8333))
        self.assertEqual((usage["turns"], usage["attempts"], usage["retries"], usage["auto_resumes"]), (1, 1, 0, 0))
        self.assertEqual(
            (usage["tool_calls"], usage["tool_calls_failed"], usage["commands"], usage["commands_failed"], usage["files_changed"]),
            (3, 1, 2, 1, 1),
        )
        self.assertGreaterEqual(usage["wall_seconds"], 0)
        self.assertGreaterEqual(usage["active_seconds"], 0)
        self.assertEqual((usage["adapter"], usage["partial"]), ("codex", False))
        self.assertEqual([value["check_id"] for value in result["behaviour"]["diagnostics"]], ["behaviour/untested-change"])

        base = project_data_dir(self.data, "sample")
        job_dir = base / "worker-jobs" / result["job_id"]
        for path in (
            self.read(job_dir / "result.json"),
            self.read(job_dir / "job.json"),
            self.read(base / "worker-job-history.json")[result["job_id"]],
            self.read(base / "worker-jobs.json")["task"],
        ):
            self.assertEqual(path["usage"], usage)
        self.assertEqual(self.read(job_dir / "job.json")["behaviour"]["counts"]["warnings"], 1)

        # The section goes to the job's own report; the card keeps the worker's text as it was,
        # because the empty-round guard reads every number and file in it as evidence.
        report = (job_dir / "report.md").read_text(encoding="utf-8")
        self.assertTrue(report.startswith("# Report\n\nChanged src/parse.py."))
        self.assertIn("## Behaviour", report)
        self.assertIn("warning [behaviour/untested-change] 1 code or config file(s) changed", report)
        self.assertNotIn("## Behaviour", detail_view(self.data, "sample", "task", True)["report"]["text"])

        rows = list_jobs(self.data, project_id="sample")["items"]
        self.assertEqual(rows[0]["usage"]["input_tokens"], 1200)
        code, out, err = self.entry(
            "worker", "jobs", "--project-id", "sample", "--data-root", str(self.data), "--format", "brief"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("in=1200 cached=1000 out=80 turns=1 tools=3/1", out)
        self.assertEqual(
            _usage_report_lines(self.data, "sample", "task").splitlines()[1],
            "behaviour: 1 warning(s)",
        )
        code, out, err = self.entry(
            "worker", "report", "--project-id", "sample", "--task-id", "task", "--data-root", str(self.data)
        )
        self.assertEqual(code, 0, err)
        self.assertIn("usage: in=1200 cached=1000", out)
        self.assertIn("behaviour: 1 warning(s)", out)
        self.assertIn("[behaviour/untested-change]", out)

        changes = list_changes(self.data, project_id="sample", max_results=500)["changes"]
        event = [change for change in changes if change.get("event") == "task.diagnostics"][-1]
        self.assertEqual(event["job_id"], result["job_id"])
        self.assertEqual(event["by_check"]["behaviour"], {"errors": 0, "warnings": 1, "total": 1})
        self.assertEqual(event["outcome"], "recorded")
        self.assertEqual(event["model"], "tracer")
        ended = [change for change in changes if change.get("event") == "job.completed"][-1]
        self.assertTrue(ended["usage"].startswith("in=1200 cached=1000 out=80 turns=1 tools=3/1 wall="))
        wake = [change for change in changes if change.get("event") == "controller.wake-requested"][-1]
        message = _message("sample", _wake_row("sample", wake))
        self.assertIn("\nusage=" + ended["usage"] + "\n", message)
        self.assertLessEqual(len(message.encode("utf-8")), 8192)

    def test_worker_usage_and_its_plan_action_aggregate_the_stored_usage(self):
        self.dispatch(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        code, out, err = self.entry(
            "worker", "usage", "--project-id", "sample", "--data-root", str(self.data), "--since", "all"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("usage by model project=sample since=all: jobs=1 with_usage=1 without_usage=0", out)
        self.assertIn("tracer", out)
        code, out, err = self.entry(
            "worker", "usage", "--project-id", "sample", "--data-root", str(self.data), "--since", "all",
            "--by", "card", "--format", "json",
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["by"], report["rescanned"], report["jobs"]), ("card", 0, 1))
        self.assertEqual(report["totals"]["tokens"]["input_tokens"], 1200)
        self.assertEqual([(row["key"], row["tokens"]["total"]) for row in report["groups"]], [("task", 1280)])
        # The plan action is read-only and returns the same report; a rescan is CLI-only.
        self.assertIn("worker.usage", OPERATIONS)
        self.assertIn("worker.usage", READ_ACTIONS)
        value = execute("worker.usage", {"since": "all"}, root=str(self.root), project_id="sample", data_root=str(self.data))
        self.assertEqual((value["jobs"], value["totals"]["tool_calls"]), (1, 3))
        with self.assertRaises(ValueError):
            execute("worker.usage", {"rescan": True}, root=str(self.root), project_id="sample", data_root=str(self.data))
        with self.assertRaises(ValueError):
            execute("worker.usage", {"format": "text"}, root=str(self.root), project_id="sample", data_root=str(self.data))

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
