"""Registered checks, compiler-style diagnostics and delivery statistics."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import contextlib
import io
from pathlib import Path
from unittest import mock

from continuity_plane import diagnostics
from continuity_plane import verification_gate as vg
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import add_task, list_changes, register_project
from continuity_plane.controller_lease import acquire
from continuity_plane.project_context import context_set


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "test@example.test")
        git(self.root, "config", "user.name", "test")

    def spec(self, ident, command, **extra):
        return {
            "id": ident,
            "command": command,
            "paths": extra.pop("paths", []),
            "severity": extra.pop("severity", "error"),
            "format": extra.pop("format", "exit-code"),
            "pattern": extra.pop("pattern", None),
            "timeout_seconds": extra.pop("timeout_seconds", 30),
            "fix": extra.pop("fix", ""),
            "why": extra.pop("why", ""),
            **extra,
        }

    def test_policy_registry_validates_all_formats(self):
        text = """
[[check]]
id = "compiler"
command = "python -c 'print(\\\"src/a.py:3: error: broken\\\")'"
format = "diagnostics"
paths = ["src/**"]

[[check]]
id = "regex"
command = "python -c 'print(\\\"src/a.py:4: broken\\\")'"
format = "regex"
pattern = "^(?P<path>[^:]+):(?P<line>[0-9]+): (?P<message>.*)$"
severity = "warning"

[[check]]
id = "status"
command = "python -c 'import sys; print(\\\"bad\\\"); sys.exit(2)'"
format = "exit-code"
"""
        policy, errors = vg.parse_policy(text)
        self.assertEqual(errors, [])
        self.assertEqual([item["id"] for item in policy["check"]], ["compiler", "regex", "status"])
        bad, errors = vg.parse_policy(
            '[[check]]\nid="bad id"\ncommand="x"\n'
            '[[check]]\nid="regex"\ncommand="x"\nformat="regex"\npattern="(?P<path>x)"\n'
        )
        self.assertEqual(bad["check"], [])
        self.assertEqual(len(errors), 2)

    def test_diagnostic_round_trip_and_bounded_summary(self):
        value = diagnostics.parse_diagnostic(
            "src/a.py:9: error [compiler] broken; fix: rebuild; why: docs"
        )
        self.assertEqual(
            diagnostics.format_diagnostic(value),
            "src/a.py:9: error [compiler] broken; fix: rebuild; why: docs",
        )
        rows = [
            diagnostics.diagnostic(message="x" * 100, check_id="c") for _ in range(80)
        ]
        rendered = diagnostics.render_summary(rows)
        self.assertLessEqual(len(rendered.encode()), 4096)
        self.assertIn("more diagnostics", rendered)

    def test_three_formats_have_the_same_shape(self):
        compiler = diagnostics.run_check(
            self.spec(
                "compiler",
                "python -c 'print(\"src/a.py:3: error: broken\")'",
                format="diagnostics",
            ),
            self.root,
        )
        regex = diagnostics.run_check(
            self.spec(
                "regex",
                "python -c 'print(\"src/a.py:3: broken\")'",
                format="regex",
                pattern="^(?P<path>[^:]+):(?P<line>[0-9]+): (?P<message>.*)$",
            ),
            self.root,
        )
        exit_code = diagnostics.run_check(
            self.spec(
                "status",
                "python -c 'import sys; sys.exit(2)'",
                format="exit-code",
            ),
            self.root,
        )
        self.assertEqual({"path", "line", "severity", "check_id", "message"}, set(compiler["diagnostics"][0]))
        self.assertEqual(regex["diagnostics"][0]["path"], "src/a.py")
        self.assertEqual(exit_code["diagnostics"][0]["message"], "status: failed")

    def test_changed_only_selection_and_exit_code(self):
        checks = [
            self.spec("always", "python -c 'raise SystemExit(1)'"),
            self.spec("src", "python -c 'raise SystemExit(1)'", paths=["src/**"]),
            self.spec("docs", "python -c 'raise SystemExit(1)'", paths=["docs/**"]),
        ]
        selected = diagnostics.select_checks(checks, ["src/main.py"])
        self.assertEqual([item["id"] for item in selected], ["always", "src"])
        result = diagnostics.run_checks(checks[:1], self.root, all_checks=True)
        self.assertEqual(result["counts"]["errors"], 1)

    def test_cli_runs_all_checks_and_returns_one_for_errors(self):
        (self.root / vg.POLICY_FILE).write_text(
            '[[check]]\nid="fail"\ncommand="python -c \'import sys; sys.exit(3)\'"\nformat="exit-code"\n'
        )
        out = tempfile.NamedTemporaryFile(delete=False)
        out.close()
        self.addCleanup(lambda: os.unlink(out.name))
        stdout = []
        with mock.patch("sys.stdout.write", lambda value: stdout.append(value)):
            code = entrypoint(["check", "--root", str(self.root), "--all", "--format", "json"])
        value = json.loads("".join(stdout))
        self.assertEqual(code, 1)
        self.assertEqual(value["counts"]["errors"], 1)

    def test_stats_aggregate_by_check_and_actor(self):
        value = diagnostics.aggregate_stats(
            [
                {
                    "counts": {"total": 2},
                    "by_check": {"ruff": {"total": 2}},
                    "assignee": "worker",
                    "model": "sol",
                },
                {
                    "counts": {"total": 1},
                    "by_check": {"public-release": {"total": 1}},
                    "assignee": "worker",
                    "model": "sol",
                },
            ]
        )
        self.assertEqual(value["violations"], {"ruff": 2, "public-release": 1})
        self.assertEqual(value["by_assignee"], {"worker": 3})
        self.assertEqual(value["by_model"], {"sol": 3})

    def test_delivery_modes_refuse_record_or_skip(self):
        for mode, expected_code, expected_report, expected_gate in (
            ("enforce", 2, False, "diagnostics"),
            ("observe", 0, True, None),
            ("off", 0, False, None),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "repo"
                root.mkdir()
                data = Path(directory) / "data"
                policy = (
                    "[[check]]\n"
                    "id = \"broken\"\n"
                    "command = \"python -c 'import sys; sys.exit(1)'\"\n"
                    "format = \"exit-code\"\n"
                    "severity = \"warning\"\n"
                )
                if mode == "enforce":
                    policy = policy.replace('severity = "warning"', 'severity = "error"')
                (root / vg.POLICY_FILE).write_text(policy)
                git(root, "init", "-q", "-b", "main")
                git(root, "config", "user.email", "test@example.test")
                git(root, "config", "user.name", "test")
                git(root, "add", ".")
                git(root, "commit", "-qm", "policy")
                register_project(data, project_id="sample", control_root=root)
                token = "diagnostics-test-token"
                acquire(data, "sample", owner="ctl", token=token, ttl_seconds=3600)
                context_set(
                    data,
                    "sample",
                    str(root),
                    verification_gate=mode,
                    controller="ctl",
                    controller_token=token,
                )
                add_task(
                    data,
                    project_id="sample",
                    task_id="card",
                    lane_id="lane",
                    mode="patch",
                    priority="p1",
                    title="Card",
                    objective="Card",
                    next_action="Run",
                    exit_criteria=["PASS"],
                    assignee="worker",
                    worktree=root,
                    body="Card",
                )
                report = Path(directory) / "report.md"
                report.write_text("# Report\n")
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(data)}), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = entrypoint(
                        [
                            "collaboration",
                            "task",
                            "update",
                            "--data-root",
                            str(data),
                            "--project-id",
                            "sample",
                            "--task-id",
                            "card",
                            "--status",
                            "ready-for-review",
                            "--report-file",
                            str(report),
                            "--actor",
                            "worker",
                        ]
                    )
                self.assertEqual(code, expected_code, stderr.getvalue())
                self.assertEqual("## Diagnostics" in report.read_text(), expected_report)
                if expected_gate:
                    self.assertEqual(json.loads(stderr.getvalue())["failed_gate"], expected_gate)
                events = [
                    row
                    for row in list_changes(data, project_id="sample", max_results=100)["changes"]
                    if row.get("event") == "task.diagnostics"
                ]
                self.assertEqual(bool(events), mode != "off")

    def test_a_failing_command_with_unmatched_output_still_fails(self):
        for fmt, extra in (("regex", {"pattern": r"^(?P<path>\S+):(?P<line>\d+): (?P<message>.+)$"}),
                           ("diagnostics", {})):
            with self.subTest(format=fmt):
                spec = self.spec("crash", "python -c 'import sys; print(\"Traceback: boom\"); sys.exit(2)'",
                                 format=fmt, **extra)
                result = diagnostics.run_check(spec, self.root)
                self.assertEqual(result["status"], "fail")
                self.assertEqual(len(result["diagnostics"]), 1)

    def test_report_final_over_mcp_goes_through_the_delivery_gate(self):
        from continuity_plane import agent_tools

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            data = Path(directory) / "data"
            (root / vg.POLICY_FILE).write_text(
                "[[check]]\n"
                "id = \"broken\"\n"
                "command = \"python -c 'import sys; sys.exit(1)'\"\n"
                "format = \"exit-code\"\n",
                encoding="utf-8",
            )
            git(root, "init", "-q", "-b", "main")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "test")
            git(root, "add", ".")
            git(root, "commit", "-qm", "policy")
            register_project(data, project_id="sample", control_root=root)
            token = "diagnostics-test-token"
            acquire(data, "sample", owner="ctl", token=token, ttl_seconds=3600)
            context_set(data, "sample", str(root), verification_gate="enforce",
                        controller="ctl", controller_token=token)
            add_task(data, project_id="sample", task_id="card", lane_id="lane", mode="patch",
                     priority="p1", title="Card", objective="Card", next_action="Run",
                     exit_criteria=["PASS"], assignee="worker", worktree=root, body="Card")
            previous = os.getcwd()
            os.chdir(root)
            self.addCleanup(os.chdir, previous)
            env = {"CONTINUITY_DATA_ROOT": str(data), "CONTINUITY_ASSIGNEE": "worker",
                   "CONTINUITY_ROLE": "worker",
                   "CONTINUITY_REPORT_DIR": str(Path(directory) / "reports")}
            with mock.patch.dict(os.environ, env):
                outcome = None
                try:
                    outcome = agent_tools.handle(
                        "continuity_report_final",
                        {"project_id": "sample", "task_id": "card", "summary": "Done."},
                    )
                except Exception as exc:  # the gate may surface as an exception
                    outcome = {"error": str(exc), **getattr(exc, "details", {})}
            text = json.dumps(outcome, ensure_ascii=False, default=str)
            self.assertIn("diagnostics", text)
            self.assertIn("broken", text)
            from continuity_plane.collaboration_registry import _load_ledger

            card = next(t for t in _load_ledger(data, "sample")["tasks"] if t["task_id"] == "card")
            self.assertNotEqual(card["status"], "ready-for-review")

    def test_dispatcher_record_contains_registered_diagnostics(self):
        from tests.test_dispatcher_verify import DispatcherRecordTests

        case = DispatcherRecordTests("test_without_commands_nothing_is_recorded")
        case.setUp()
        self.addCleanup(case.doCleanups)
        (case.root / vg.POLICY_FILE).write_text(
            "[[check]]\n"
            "id = \"compiler\"\n"
            "command = \"python -c 'print(\\\"src/a.py:2: error: broken\\\")'\"\n"
            "format = \"diagnostics\"\n"
        )
        git(case.root, "add", vg.POLICY_FILE)
        git(case.root, "commit", "-qm", "registered check")
        result = case.round()
        self.assertEqual(result["dispatcher_verify"]["diagnostics_counts"]["errors"], 1)
        self.assertEqual(case.observed()[-1]["diagnostics"][0]["check_id"], "compiler")


if __name__ == "__main__":
    unittest.main()
