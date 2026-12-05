"""Card commands name the real problem: an unregistered project or an archived card."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.cli import entrypoint as main
from continuity_plane.collaboration_registry import add_task, register_project, update_task
from continuity_plane.task_lifecycle import archive_tasks


class CardCommandErrorsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")}
        env["CONTINUITY_DATA_ROOT"] = str(self.data)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.tmp / "repo").mkdir()
        register_project(self.data, project_id="real", control_root=self.tmp / "repo")
        add_task(self.data, project_id="real", task_id="done-card", lane_id="l", mode="patch",
                 priority="p1", title="Done", objective="Done", next_action="-", exit_criteria=["x"],
                 assignee="w", body="b", actor="ctl")
        update_task(self.data, project_id="real", task_id="done-card", status="completed", actor="owner")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        text = (out.getvalue() or err.getvalue()).strip()
        return code, (json.loads(text) if text.startswith("{") else text)

    def test_an_unregistered_project_is_named_not_treated_as_empty(self):
        for argv in (["task", "list", "--project-id", "ghost"],
                     ["task", "show", "--project-id", "ghost", "--task-id", "x"],
                     ["task", "archive", "--project-id", "ghost", "--task-id", "x", "--actor", "owner"],
                     ["collaboration", "task", "list", "--project-id", "ghost"],
                     ["goal", "show", "--project-id", "ghost"]):
            code, value = self.run_cli(*argv)
            self.assertNotEqual(code, 0, argv)
            self.assertEqual(value["failed_gate"], "project_not_registered", argv)
            self.assertIn("registered here: real", value["message"])
            self.assertIn("--remote", value["message"])

    def test_a_registered_project_still_works(self):
        code, value = self.run_cli("task", "show", "--project-id", "real", "--task-id", "done-card")
        self.assertEqual(code, 0)

    def test_archiving_an_archived_card_says_so(self):
        archive_tasks(self.data, project_id="real", task_ids=["done-card"], apply=True, actor="owner")
        code, value = self.run_cli("task", "archive", "--project-id", "real", "--task-id", "done-card", "--actor", "owner")
        self.assertNotEqual(code, 0)
        self.assertEqual(value["failed_gate"], "already_archived")
        self.assertIn("already archived: done-card", value["message"])


if __name__ == "__main__":
    unittest.main()
