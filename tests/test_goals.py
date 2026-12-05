"""Structured project goals, milestone links and progress projections."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from continuity_plane.cli import main
from continuity_plane.collaboration_registry import (
    _atomic_write,
    _ledger_path,
    add_task,
    register_project,
    update_task,
)
from continuity_plane.collaboration_workflow import prompt
from continuity_plane.controller_session import start
from continuity_plane.goals import (
    add_milestone,
    import_master,
    progress,
    set_goal,
    show_goals,
    update_milestone,
)


class GoalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.root = base / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def card(self, task_id, *, milestone="m", assignee=None):
        return add_task(
            self.data,
            project_id="sample",
            task_id=task_id,
            lane_id="main",
            mode="patch",
            priority="p1",
            title=task_id,
            objective="test",
            next_action="test",
            exit_criteria=["done"],
            body="test body",
            milestone_id=milestone,
            assignee=assignee,
        )

    def goal(self):
        set_goal(self.data, "sample", title="Ship it", actor="owner")
        return add_milestone(
            self.data,
            "sample",
            milestone_id="m",
            title="Build",
            status="active",
            actor="owner",
        )

    def test_set_show_and_revision_conflict(self):
        value = set_goal(
            self.data,
            "sample",
            title="Ship it",
            description="A useful result",
            success_criteria=["works"],
            actor="owner",
        )
        self.assertEqual(value["revision"], 1)
        self.assertEqual(show_goals(self.data, "sample")["goal"]["title"], "Ship it")
        with self.assertRaises(ValueError):
            set_goal(self.data, "sample", title="Changed", actor="owner", expected_revision=0)

    def test_milestones_order_update_and_drop(self):
        self.goal()
        add_milestone(self.data, "sample", milestone_id="later", title="Later", order=5, actor="owner")
        value = update_milestone(
            self.data,
            "sample",
            milestone_id="later",
            order=-1,
            status="dropped",
            actor="owner",
            expected_revision=3,
        )
        self.assertEqual([row["milestone_id"] for row in value["milestones"]], ["later", "m"])
        self.assertEqual(value["milestones"][0]["status"], "dropped")

    def test_card_link_unknown_refused_and_progress_excludes_closed(self):
        self.goal()
        with self.assertRaises(ValueError):
            self.card("unknown", milestone="missing")
        self.card("queued")
        self.card("active", assignee="worker")
        self.card("closed")
        ledger = json.loads((_ledger_path(self.data, "sample")).read_text())
        ledger["tasks"][2]["status"] = "superseded"
        ledger["archived_tasks"] = {
            "archived": {"status": "merged", "milestone_id": "m"},
            "orphan": {"status": "rejected"},
        }
        _atomic_write(_ledger_path(self.data, "sample"), ledger)
        value = progress(self.data, "sample")
        counts = value["milestones"][0]["counts"]
        self.assertEqual(counts, {"done": 1, "in_progress": 1, "queued": 1, "closed": 1})
        self.assertEqual(value["milestones"][0]["total"], 3)
        update_task(self.data, project_id="sample", task_id="queued", milestone_id="none", actor="owner")
        self.assertEqual(progress(self.data, "sample")["unassigned"]["counts"]["queued"], 1)

    def test_owner_allowed_worker_refused(self):
        with self.assertRaises(ValueError):
            set_goal(self.data, "sample", title="No", actor="worker")
        set_goal(self.data, "sample", title="Yes", actor="owner")

    def test_prompt_and_controller_start_goal_line(self):
        self.goal()
        self.card("card")
        assembled = prompt(self.data, project_id="sample", task_id="card")
        self.assertIn("Goal: Ship it · milestone: Build (0/1)", assembled["prompt"])
        started = start(self.root, self.data, "sample", "controller", refresh_native=False)
        self.assertEqual(started["goal_line"], "Goal: Ship it · milestone: Build (0/1)")

    def test_import_master_dry_run(self):
        master = Path(self.tmp.name) / "MASTER.md"
        master.write_text("# Ship the project\n\n## 目标\n\n### First\n\n### Second\n", encoding="utf-8")
        preview = import_master(master, data_root=self.data, project_id="sample", actor="owner")
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["title"], "Ship the project")
        self.assertEqual([item["title"] for item in preview["milestones"]], ["First", "Second"])

    def test_cli_goal_and_task_show(self):
        output = StringIO()
        with redirect_stdout(output):
            main(["goal", "set", "--data-root", str(self.data), "--project-id", "sample", "--actor", "owner", "--title", "CLI goal"])
        self.assertIn('"revision": 1', output.getvalue())
        with redirect_stdout(output := StringIO()):
            main(["goal", "show", "--data-root", str(self.data), "--project-id", "sample"])
        self.assertIn("CLI goal", output.getvalue())


if __name__ == "__main__":
    unittest.main()
