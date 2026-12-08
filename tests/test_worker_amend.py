"""Controller amendments reach a running worker exactly once, on its next tool call."""

from __future__ import annotations

import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import agent_tools
from continuity_plane.collaboration_registry import (
    _load_ledger,
    add_task,
    list_changes,
    register_project,
)
from continuity_plane.execution_lifecycle import bind_execution
from continuity_plane.worker_amendments import (
    amend,
    continuation_block,
    report_lines,
)
from continuity_plane.worker_dispatch import configure, dispatch

JOB = "job-0123456789abcdef"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class AmendBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.root = self.base / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.root, "add", "a.txt")
        git(self.root, "commit", "-qm", "init")
        register_project(self.data, project_id="sample", control_root=self.root)
        patcher = mock.patch.dict(
            os.environ,
            {"CONTINUITY_DATA_ROOT": str(self.data), "TMPDIR": str(self.base)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_TASK_ID",
            "CONTINUITY_ASSIGNEE",
            "CONTINUITY_ROLE",
            "CONTINUITY_JOB_ID",
            "CONTINUITY_CONTROLLER",
        ):
            os.environ.pop(key, None)

    def card(self, task_id="task", body="Implement the parser", assignee="worker"):
        add_task(
            self.data,
            project_id="sample",
            task_id=task_id,
            lane_id="main",
            mode="patch",
            priority="p1",
            title=task_id,
            objective="Focused fix",
            next_action="Start",
            exit_criteria=["Tests pass"],
            assignee=assignee,
            body=body,
        )

    def worker_env(self, task_id="task"):
        return mock.patch.dict(
            os.environ,
            {
                "CONTINUITY_PROJECT_ID": "sample",
                "CONTINUITY_TASK_ID": task_id,
                "CONTINUITY_ASSIGNEE": "worker",
                "CONTINUITY_ROLE": "worker",
                "CONTINUITY_DATA_ROOT": str(self.data),
            },
        )

    def amendments(self, task_id="task"):
        ledger = _load_ledger(self.data, "sample")
        return (ledger.get("task_details", {}).get(task_id) or {}).get("amendments") or []


class RunningWorkerAmendTests(AmendBase):
    def setUp(self):
        super().setUp()
        self.card()
        bind_execution(
            self.data,
            project_id="sample",
            task_id="task",
            assignee="worker",
            attempt_id=JOB,
        )

    def test_a_running_worker_sees_the_amendment_once_on_its_next_tool_call(self):
        added = amend(
            self.data,
            project_id="sample",
            task_id="task",
            text="Also keep the old JSON fields for existing clients.",
            actor="lead",
        )
        self.assertEqual(added["status"], "amended")
        self.assertEqual(added["pending_job"], JOB)
        self.assertIn(JOB, added["delivery"])

        with self.worker_env():
            reply = agent_tools.result(
                "continuity_progress",
                {"note": "reached the parser milestone", "format": "json"},
            )
            first = json.loads(reply["content"][0]["text"])
            second = agent_tools.handle("continuity_progress", {"note": "next step"})

        self.assertEqual(len(first["amendments"]), 1)
        self.assertIn("old JSON fields", first["amendments"][0]["text"])
        self.assertIn("read and apply", first["amendment_instruction"])
        self.assertNotIn("amendments", second)
        events = list_changes(self.data, project_id="sample")["changes"]
        self.assertTrue(
            any(
                event["event"] == "task.amended" and event["task_id"] == "task"
                for event in events
            )
        )

        stored = self.amendments()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["delivered_to_job"], JOB)
        self.assertTrue(stored[0]["delivered_at"])
        self.assertIn("delivered_to_job=" + JOB, report_lines(self.data, "sample", "task"))
        shown = agent_tools.result(
            "continuity_task_show", {"task_id": "task", "format": "brief"}
        )
        self.assertIn("delivered_to_job=" + JOB, shown["content"][0]["text"])

    def test_another_cards_worker_does_not_receive_it(self):
        self.card("other")
        amend(
            self.data,
            project_id="sample",
            task_id="task",
            text="Apply only to the parser card.",
            actor="lead",
        )
        with self.worker_env("other"):
            reply = agent_tools.handle(
                "continuity_progress", {"note": "working on another card"}
            )
        self.assertNotIn("amendments", reply)
        self.assertIsNone(self.amendments("task")[0]["delivered_at"])


class AmendmentWithoutJobTests(AmendBase):
    def test_planning_operation_reaches_the_cli_command(self):
        from continuity_plane.planning_api import execute, handle_tool, render

        self.card()
        value = execute(
            "worker.amend",
            {"task_id": "task", "text": "Keep the old fields", "actor": "lead"},
            project_id="sample",
        )
        self.assertEqual(value["status"], "amended")
        self.assertIn("continuity worker resume", value["resume_command"])
        brief = render(value, format="brief", max_output_bytes=4096)
        self.assertIn("resume:", brief)
        self.assertIn("no running job", brief)
        reply = handle_tool(
            "continuity_plan",
            {
                "action": "worker.amend",
                "parameters": {"task_id": "task", "text": "Second", "actor": "lead"},
                "project_id": "sample",
                "format": "json",
            },
        )
        payload = json.loads(reply["content"][0]["text"])
        self.assertEqual(payload["amendment"]["n"], 2)

    def test_no_running_job_prints_the_resume_command_and_resume_carries_it(self):
        self.card()
        added = amend(
            self.data,
            project_id="sample",
            task_id="task",
            text="Preserve the legacy response shape.",
            actor="lead",
        )
        self.assertIsNone(added["pending_job"])
        self.assertIn("no running job", added["delivery"])
        self.assertIn("continuity worker resume", added["resume_command"])
        self.assertIn("legacy response shape", continuation_block(self.data, "sample", "task"))

        # A preview of the recorded resume carries the pending amendment.
        worktree = self.base / "repo.wt/task"
        git(self.root, "worktree", "add", "-q", "-b", "task", str(worktree))
        add_task(
            self.data,
            project_id="sample",
            task_id="resume-card",
            lane_id="main",
            mode="patch",
            priority="p1",
            title="resume-card",
            objective="Focused fix",
            next_action="Start",
            exit_criteria=["Tests pass"],
            assignee="worker",
            body="Implement the parser",
            worktree=worktree,
        )
        amend(
            self.data,
            project_id="sample",
            task_id="resume-card",
            text="Preserve the legacy response shape.",
            actor="lead",
        )
        prompt_file = self.base / "last-prompt.txt"
        code = (
            "import json,sys;"
            f"open({str(prompt_file)!r},'w',encoding='utf-8').write(sys.argv[1]);"
            "print(json.dumps({'type':'thread.started','thread_id':'amend-thread'}));"
            "print('done')"
        )
        configure(
            self.data,
            model="recorder",
            provider="custom",
            argv=[sys.executable, "-c", code, "{prompt}"],
            resume_argv=[sys.executable, "-c", code, "{prompt}", "{thread_id}"],
        )
        first = dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="resume-card",
            model="recorder",
        )
        self.assertEqual(first["status"], "completed", first)
        resumed = dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="resume-card",
            model="recorder",
            resume=True,
        )
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertIn(
            "Preserve the legacy response shape.", prompt_file.read_text(encoding="utf-8")
        )


if __name__ == "__main__":
    unittest.main()

