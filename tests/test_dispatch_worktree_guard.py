"""Dispatch refuses a card whose worker would run outside an isolated Git worktree.

A worker may switch branches, so a card without a worktree, a card pointing at
the project's own checkout, or a card pointing at a directory that is not a
linked Git worktree is refused before any provider process starts. The
refusal names the gate, the reason and the commands that fix the card.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    add_task,
    register_project,
    update_task,
)
from continuity_plane.project_context import context_set, _path
from continuity_plane.worker_dispatch import configure, dispatch

from tests import test_agent_tools


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class WorktreeGuardBase(unittest.TestCase):
    """A registered Git project on one commit and a recorder adapter."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.data = self.tmp / "data"
        patcher = mock.patch.dict(
            os.environ,
            {"CONTINUITY_DATA_ROOT": str(self.data), "TMPDIR": str(self.tmp)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "CONTINUITY_TASK_ID",
            "CONTINUITY_ROLE",
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_ASSIGNEE",
            "CONTINUITY_CONTROLLER",
            "CONTINUITY_CONTROLLER_TOKEN",
        ):
            os.environ.pop(key, None)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / "a.txt").write_text("one\n")
        git(self.root, "add", "a.txt")
        git(self.root, "commit", "-qm", "init")
        register_project(self.data, project_id="sample", control_root=self.root)
        self.cwd_out = self.tmp / "cwd.out"
        # The recorder reports nothing but the directory it ran in.
        configure(
            self.data,
            model="recorder",
            provider="custom",
            argv=[
                sys.executable,
                "-c",
                "import os,pathlib;pathlib.Path("
                f"{str(self.cwd_out)!r}).write_text(os.getcwd())",
                "{prompt}",
            ],
        )

    def make_worktree(self, name):
        """A linked worktree of the project checkout on a new branch `name`."""
        worktree = self.tmp / f"repo.wt/{name}"
        git(self.root, "worktree", "add", "-q", "-b", name, str(worktree))
        return worktree

    def card(self, task_id="task", **overrides):
        values = dict(
            project_id="sample",
            task_id=task_id,
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Implement parser",
            objective="Focused fix",
            next_action="Run tests",
            exit_criteria=["PASS"],
            assignee="worker",
            body="Implement the bounded parser",
        )
        values.update(overrides)
        return add_task(self.data, **values)

    def dispatch(self, **options):
        return dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            model="recorder",
            **options,
        )

    def refused(self, **options):
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.dispatch(**options)
        return caught.exception

    def entry(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint(list(argv))
        return code, out.getvalue().strip(), err.getvalue().strip()


class WorktreeGuardTests(WorktreeGuardBase):
    def test_card_without_worktree_is_refused(self):
        self.card(worktree=None)
        error = self.refused()
        self.assertEqual(error.details["failed_gate"], "worktree_required")
        self.assertEqual(error.details["reason"], "worktree-unset")
        self.assertIsNone(error.details["worktree"])
        self.assertIn("no worker started", str(error))
        self.assertIn(str(self.root), str(error))
        self.assertEqual(
            error.details["worktree_command"],
            f"git -C {self.root} worktree add {self.root}.wt/task -b task",
        )
        self.assertEqual(
            error.details["task_update_command"],
            f"continuity collaboration task update --project-id sample "
            f"--task-id task --worktree {self.root}.wt/task",
        )
        self.assertFalse((self.data / "projects" / "sample" / "worker-jobs").exists())
        self.assertFalse(self.cwd_out.exists())

    def test_preview_of_a_card_without_worktree_is_refused_too(self):
        self.card(worktree=None)
        error = self.refused(dry_run=True)
        self.assertEqual(error.details["failed_gate"], "worktree_required")

    def test_suggested_commands_give_the_card_a_worktree_that_passes(self):
        self.card(worktree=None)
        error = self.refused()
        subprocess.run(
            shlex.split(error.details["worktree_command"]),
            check=True,
            capture_output=True,
            text=True,
        )
        created = Path(error.details["worktree_path"])
        self.assertEqual(git(created, "rev-parse", "--abbrev-ref", "HEAD"), "task")
        update_task(
            self.data, project_id="sample", task_id="task", worktree=created, actor="worker"
        )
        preview = self.dispatch(dry_run=True)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["worktree"], str(created))

    def test_card_branch_checked_out_in_a_worktree_is_reused(self):
        worktree = self.make_worktree("task")
        self.card(worktree=None, branch="refs/heads/task")
        error = self.refused()
        self.assertEqual(error.details["reason"], "worktree-unset")
        self.assertNotIn("worktree_command", error.details)
        self.assertEqual(error.details["worktree_path"], str(worktree))
        self.assertEqual(
            error.details["task_update_command"],
            f"continuity collaboration task update --project-id sample "
            f"--task-id task --worktree {worktree}",
        )
        self.assertIn(f"linked worktree {worktree}", str(error))

    def test_card_branch_checked_out_in_the_project_checkout_gets_its_own(self):
        self.card(worktree=None, branch="main")
        error = self.refused()
        self.assertEqual(
            error.details["worktree_command"],
            f"git -C {self.root} worktree add {self.root}.wt/task -b main-task",
        )
        subprocess.run(
            shlex.split(error.details["worktree_command"]),
            check=True,
            capture_output=True,
            text=True,
        )
        created = Path(error.details["worktree_path"])
        self.assertEqual(git(created, "rev-parse", "--abbrev-ref", "HEAD"), "main-task")
        self.assertEqual(git(created, "rev-parse", "main"), git(self.root, "rev-parse", "main"))

    def test_card_on_the_main_checkout_is_refused(self):
        self.card(worktree=self.root)
        error = self.refused()
        self.assertEqual(error.details["failed_gate"], "worktree_required")
        self.assertEqual(error.details["reason"], "main-checkout")
        self.assertEqual(error.details["main_checkout"], str(self.root))
        self.assertEqual(error.details["worktree"], str(self.root))
        self.assertIn("worktree add", error.details["worktree_command"])
        self.assertIn("no worker started", str(error))
        self.assertFalse(self.cwd_out.exists())

    def test_card_inside_the_main_checkout_is_refused(self):
        docs = self.root / "docs"
        docs.mkdir()
        self.card(worktree=docs)
        error = self.refused()
        self.assertEqual(error.details["reason"], "main-checkout")

    def test_card_on_the_integration_root_is_refused(self):
        control = self.tmp / "control"
        control.mkdir()
        register_project(self.data, project_id="sample", control_root=control)
        context_set(
            self.data, "sample", self.root, "refs/heads/main", controller="controller"
        )
        self.card(worktree=self.root)
        error = self.refused()
        self.assertEqual(error.details["reason"], "main-checkout")
        self.assertEqual(error.details["main_checkout"], str(self.root))

    def test_card_on_a_separate_clone_is_refused(self):
        clone = self.tmp / "clone"
        git(self.root, "clone", "-q", str(self.root), str(clone))
        self.card(worktree=clone)
        error = self.refused()
        self.assertEqual(error.details["reason"], "not-a-worktree")
        self.assertIn("not a linked worktree", str(error))

    def test_card_on_a_plain_directory_is_refused(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.card(worktree=plain)
        error = self.refused()
        self.assertEqual(error.details["reason"], "not-a-repository")
        self.assertIn("not a Git working tree", str(error))

    def test_card_on_a_missing_directory_is_refused(self):
        self.card(worktree=self.tmp / "no-such-checkout")
        error = self.refused()
        self.assertEqual(error.details["reason"], "worktree-missing")
        self.assertIn("does not exist", str(error))

    def test_card_on_a_linked_worktree_runs_there(self):
        self.worktree = self.make_worktree("task")
        self.card(worktree=self.worktree)
        preview = self.dispatch(dry_run=True)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["worktree"], str(self.worktree))
        result = self.dispatch()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(Path(self.cwd_out.read_text()), self.worktree)

    def test_card_inside_a_linked_worktree_passes(self):
        self.worktree = self.make_worktree("task")
        docs = self.worktree / "docs"
        docs.mkdir()
        self.card(worktree=docs)
        self.assertEqual(self.dispatch(dry_run=True)["status"], "preview")

    def test_worktree_of_the_main_checkout_nested_inside_it_passes(self):
        nested = self.root / ".worktrees" / "nested"
        git(self.root, "worktree", "add", "-q", "-b", "nested", str(nested))
        self.card(worktree=nested)
        self.assertEqual(self.dispatch(dry_run=True)["status"], "preview")

    def test_invalid_guard_configuration_blocks_dispatch(self):
        self.card(worktree=self.make_worktree("task"))
        _path(self.data, "sample").write_text(
            json.dumps({"worker_checkout_guard": {"policy": "anything-goes"}})
        )
        with self.assertRaisesRegex(ValueError, "checkout guard configuration is invalid"):
            self.dispatch(dry_run=True)


class WorktreeGuardPolicyTests(WorktreeGuardBase):
    def opt_out(self):
        return context_set(
            self.data,
            "sample",
            self.root,
            "refs/heads/main",
            worker_checkout_policy="any-checkout",
            controller="controller",
        )

    def test_context_set_reports_the_policy(self):
        shown = self.opt_out()
        self.assertEqual(shown["worker_checkout_guard"]["policy"], "any-checkout")

    def test_project_opt_out_keeps_the_previous_behaviour(self):
        self.opt_out()
        self.card(worktree=None)
        preview = self.dispatch(dry_run=True)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["worktree"], str(self.root))

    def test_project_opt_out_allows_the_main_checkout(self):
        self.opt_out()
        self.card(worktree=self.root)
        result = self.dispatch()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(Path(self.cwd_out.read_text()), self.root)

    def test_restoring_the_default_refuses_again(self):
        self.opt_out()
        context_set(
            self.data,
            "sample",
            self.root,
            "refs/heads/main",
            worker_checkout_policy="isolated-worktree",
            controller="controller",
        )
        self.card(worktree=self.root)
        self.assertEqual(self.refused(dry_run=True).details["reason"], "main-checkout")

    def test_context_set_rejects_an_unknown_policy(self):
        with self.assertRaisesRegex(ValueError, "worker-checkout-policy must be"):
            context_set(
                self.data,
                "sample",
                self.root,
                "refs/heads/main",
                worker_checkout_policy="anything-goes",
                controller="controller",
            )


class WorktreeGuardCliTests(WorktreeGuardBase):
    def common(self, *argv):
        return ("--data-root", str(self.data), "--project-id", "sample", *argv)

    def test_dispatch_reports_the_gate_as_json(self):
        self.card(worktree=self.root)
        code, out, err = self.entry(
            "dispatch",
            *self.common("--task-id", "task", "--model", "recorder", "--dry-run"),
        )
        self.assertEqual(code, 2)
        error = json.loads(err)
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["failed_gate"], "worktree_required")
        self.assertEqual(error["reason"], "main-checkout")
        self.assertIn("worktree add", error["worktree_command"])

    def test_worker_resume_reports_the_gate_as_json(self):
        self.card(worktree=self.root)
        code, out, err = self.entry(
            "worker",
            "resume",
            *self.common("--task-id", "task", "--model", "recorder", "--dry-run"),
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["failed_gate"], "worktree_required")

    def test_context_set_accepts_the_policy_on_the_cli(self):
        code, out, err = self.entry(
            "collaboration",
            "context-set",
            *self.common(
                "--integration-root", str(self.root), "--worker-checkout-policy", "any-checkout"
            ),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out)["worker_checkout_guard"]["policy"], "any-checkout"
        )

    def test_context_set_rejects_an_unknown_policy_on_the_cli(self):
        with self.assertRaises(SystemExit) as caught:
            self.entry(
                "collaboration",
                "context-set",
                *self.common(
                    "--integration-root",
                    str(self.root),
                    "--worker-checkout-policy",
                    "anything-goes",
                ),
            )
        self.assertEqual(caught.exception.code, 2)

    def test_context_show_reports_the_default_policy(self):
        code, out, err = self.entry(
            "collaboration", "context-show", *self.common()
        )
        self.assertEqual(code, 0, err)
        guard = json.loads(out)["worker_checkout_guard"]
        self.assertEqual(guard["policy"], "isolated-worktree")


class WorktreeGuardMcpTests(WorktreeGuardBase):
    def test_mcp_dispatch_preview_reports_the_gate(self):
        self.card(worktree=self.root)
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("CONTINUITY_")
        }
        env["CONTINUITY_DATA_ROOT"] = str(self.data)
        session = test_agent_tools.McpSession(env)
        self.addCleanup(session.close)
        session.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test"}},
        )
        reply = session.call(
            "continuity_worker_dispatch",
            project_id="sample",
            task_id="task",
            model="recorder",
        )
        self.assertTrue(reply["error"])
        value = reply["value"]
        self.assertEqual(value["status"], "error")
        self.assertEqual(value["failed_gate"], "worktree_required")
        self.assertEqual(value["reason"], "main-checkout")
        self.assertEqual(value["error_type"], "CollaborationRegistryError")
        self.assertIn("worktree add", value["worktree_command"])
        self.assertIn("no worker started", value["message"])


class WorktreeGuardQueueTests(WorktreeGuardBase):
    def test_queue_launch_is_blocked_with_the_worktree_commands(self):
        from continuity_plane import dispatch_queue

        self.card(worktree=None)
        dispatch_queue.enqueue(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            model="recorder",
            request_id="queued",
        )
        result = dispatch_queue.run(
            self.root, data_root=self.data, project_id="sample", max_launches=1
        )
        self.assertEqual(len(result["blocked"]), 1, result)
        self.assertEqual(result["blocked"][0]["gate"], None)
        self.assertIn("worktree add", result["blocked"][0]["reason"])
        self.assertIn("cannot dispatch card task", result["blocked"][0]["reason"])
        self.assertFalse((self.data / "projects" / "sample" / "worker-jobs").exists())


if __name__ == "__main__":
    unittest.main()
