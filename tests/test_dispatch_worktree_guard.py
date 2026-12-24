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
        # These tests cover the refusal and its suggested commands; dispatch
        # creates the worktree itself unless told not to (WorktreeAutoCreateTests).
        options.setdefault("create_worktree", False)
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

    def test_context_set_and_show_report_worker_memory_limits(self):
        code, out, err = self.entry(
            "collaboration", "context-show", *self.common()
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out)["worker_memory_scope"], {"enabled": False, "limits": {}}
        )
        code, out, err = self.entry(
            "collaboration",
            "context-set",
            *self.common(
                "--integration-root",
                str(self.root),
                "--worker-memory-max",
                "4G",
                "--worker-memory-swap-max",
                "8G",
            ),
        )
        self.assertEqual(code, 0, err)
        expected = {"MemoryMax": "4G", "MemorySwapMax": "8G"}
        self.assertEqual(json.loads(out)["worker_memory_scope"]["limits"], expected)
        code, out, err = self.entry(
            "collaboration", "context-show", *self.common()
        )
        self.assertEqual(code, 0, err)
        scope = json.loads(out)["worker_memory_scope"]
        self.assertTrue(scope["enabled"])
        self.assertEqual(scope["limits"], expected)

    def test_context_show_uses_the_default_data_root(self):
        # setUp points CONTINUITY_DATA_ROOT at self.data; no --data-root here.
        code, out, err = self.entry(
            "collaboration", "context-show", "--project-id", "sample"
        )
        self.assertEqual(code, 0, err)
        shown = json.loads(out)
        self.assertIn("mode", shown["integrity_scan"])
        self.assertEqual(shown["review_submission_gate"], {"mode": "off"})

    def test_context_set_keeps_fields_it_was_not_given(self):
        code, out, err = self.entry(
            "collaboration",
            "context-set",
            *self.common(
                "--integration-root",
                str(self.root),
                "--integrity-scan-mode",
                "off",
                "--verification-gate",
                "observe",
            ),
        )
        self.assertEqual(code, 0, err)
        code, out, err = self.entry(
            "collaboration",
            "context-set",
            *self.common(
                "--integration-root",
                str(self.root),
                "--review-submission-gate",
                "observe",
            ),
        )
        self.assertEqual(code, 0, err)
        code, out, err = self.entry(
            "collaboration", "context-show", *self.common()
        )
        self.assertEqual(code, 0, err)
        shown = json.loads(out)
        self.assertEqual(shown["review_submission_gate"], {"mode": "observe"})
        self.assertEqual(shown["integrity_scan"]["mode"], "off")
        self.assertEqual(shown["verification_gate"]["mode"], "observe")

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
    def test_queue_launch_creates_the_card_worktree(self):
        from continuity_plane import dispatch_queue
        from continuity_plane.collaboration_registry import _load_ledger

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
        self.assertEqual(result["blocked"], [], result)
        created = Path(f"{self.root}.wt/task")
        self.assertTrue(created.is_dir())
        card = next(t for t in _load_ledger(self.data, "sample")["tasks"] if t["task_id"] == "task")
        self.assertEqual(card["worktree"], str(created))


class WorktreeAutoCreateTests(WorktreeGuardBase):
    """A card without a worktree gets one, prepared by the project recipe."""

    def commit_recipe(self, text):
        (self.root / "continuity-worktree.toml").write_text(text, encoding="utf-8")
        git(self.root, "add", "continuity-worktree.toml")
        git(self.root, "commit", "-qm", "recipe")

    def card_row(self):
        from continuity_plane.collaboration_registry import _load_ledger

        return next(t for t in _load_ledger(self.data, "sample")["tasks"] if t["task_id"] == "task")

    def test_preview_says_what_it_would_create_and_creates_nothing(self):
        self.card(worktree=None)
        preview = self.dispatch(dry_run=True)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["worktree_setup"],
                         {"status": "will-create", "worktree": f"{self.root}.wt/task"})
        self.assertFalse(Path(f"{self.root}.wt/task").exists())
        self.assertIsNone(self.card_row()["worktree"])

    def test_launch_creates_the_worktree_and_runs_there(self):
        self.card(worktree=None)
        result = self.dispatch()
        created = Path(f"{self.root}.wt/task")
        self.assertEqual(result["worktree_setup"]["status"], "created")
        self.assertEqual(git(created, "rev-parse", "--abbrev-ref", "HEAD"), "task")
        self.assertEqual(self.card_row()["worktree"], str(created))
        self.assertEqual(self.card_row()["branch"], "task")

    def test_recipe_copies_links_and_runs_setup(self):
        self.commit_recipe(
            "[worktree]\n"
            'copy = ["deps", "pkgs/*/built"]\n'
            'link = ["local.env"]\n'
            "setup = [\"python3 -c 'import pathlib; pathlib.Path(\\\"ready\\\").write_text(\\\"yes\\\")'\"]\n"
        )
        (self.root / "deps" / "lib").mkdir(parents=True)
        (self.root / "deps" / "lib" / "x.js").write_text("x\n", encoding="utf-8")
        (self.root / "pkgs" / "one" / "built").mkdir(parents=True)
        (self.root / "pkgs" / "one" / "built" / "out.bin").write_text("b\n", encoding="utf-8")
        (self.root / "local.env").write_text("KEY=1\n", encoding="utf-8")
        from continuity_plane.worktree_setup import create

        self.card(worktree=None)
        value = create(self.data, "sample", task_id="task", actor="ctl")
        target = Path(value["worktree"])
        self.assertEqual(value["status"], "created", value)
        self.assertTrue((target / "deps" / "lib" / "x.js").is_file())
        self.assertTrue((target / "pkgs" / "one" / "built" / "out.bin").is_file())
        self.assertTrue((target / "local.env").is_symlink())
        self.assertEqual((target / "ready").read_text(encoding="utf-8"), "yes")
        self.assertEqual([row["status"] for row in value["setup"]], ["pass"])

    def test_the_recipe_in_the_worker_checkout_is_not_read(self):
        self.card(worktree=None)
        (self.root / "continuity-worktree.toml").write_text(
            '[worktree]\nsetup = ["python3 -c \'raise SystemExit(1)\'"]\n', encoding="utf-8"
        )
        from continuity_plane.worktree_setup import create

        value = create(self.data, "sample", task_id="task", actor="ctl")
        self.assertEqual(value["status"], "created")
        self.assertFalse(value["recipe"]["present"])

    def test_a_failing_setup_refuses_the_launch_and_keeps_the_worktree(self):
        self.commit_recipe("[worktree]\nsetup = [\"python3 -c 'raise SystemExit(3)'\"]\n")
        self.card(worktree=None)
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.dispatch()
        self.assertEqual(caught.exception.details["failed_gate"], "worktree_setup")
        self.assertTrue(Path(caught.exception.details["worktree"]).is_dir())
        self.assertFalse(self.cwd_out.exists())

    def test_a_branch_in_another_worktree_is_reused(self):
        existing = self.make_worktree("feature")
        self.card(worktree=None, branch="feature")
        result = self.dispatch()
        self.assertEqual(result["worktree_setup"]["status"], "reused")
        self.assertEqual(self.card_row()["worktree"], str(existing))

    def test_resume_never_creates_a_fresh_worktree(self):
        self.card(worktree=None)
        with self.assertRaises((CollaborationRegistryError, ValueError)):
            self.dispatch(resume=True)
        self.assertFalse(Path(f"{self.root}.wt/task").exists())

    def test_cli_create_prints_a_summary(self):
        self.card(worktree=None)
        code, out, err = self.entry(
            "worktree", "create", "--project-id", "sample", "--task", "task", "--data-root", str(self.data)
        )
        self.assertEqual(code, 0, err)
        self.assertIn(f"created: {self.root}.wt/task", out)
        self.assertIn("no continuity-worktree.toml", out)


class OneStepDispatchTests(WorktreeGuardBase):
    """`--title/--body` create the card, its worktree, and launch, in one call."""

    def card_row(self, task_id):
        from continuity_plane.collaboration_registry import _load_ledger

        return next(t for t in _load_ledger(self.data, "sample")["tasks"] if t["task_id"] == task_id)

    def test_cli_creates_the_card_and_its_worktree_and_runs_the_worker(self):
        code, out, err = self.entry(
            "worker", "dispatch", "--root", str(self.root), "--data-root", str(self.data),
            "--project-id", "sample", "--task-id", "fix-parser", "--model", "recorder",
            "--title", "Fix the parser", "--body", "Handle empty input; add a test.",
        )
        self.assertEqual(code, 0, err)
        value = json.loads(out)
        self.assertTrue(value["card_created"])
        created = Path(f"{self.root}.wt/fix-parser")
        self.assertEqual(self.cwd_out.read_text(), str(created))
        row = self.card_row("fix-parser")
        self.assertEqual(row["title"], "Fix the parser")
        self.assertEqual(row["worktree"], str(created))

    def test_an_existing_card_is_not_overwritten(self):
        self.card(worktree=None)
        code, _, err = self.entry(
            "worker", "dispatch", "--root", str(self.root), "--data-root", str(self.data),
            "--project-id", "sample", "--task-id", "task", "--model", "recorder",
            "--title", "Other", "--body", "Other body",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("already exists", err)
        self.assertEqual(self.card_row("task")["title"], "Implement parser")

    def test_mcp_tool_accepts_title_and_body(self):
        from continuity_plane import agent_tools

        properties = {
            tool["name"]: tool["inputSchema"]["properties"] for tool in agent_tools.definitions()
        }["continuity_worker_dispatch"]
        self.assertIn("title", properties)
        self.assertIn("body", properties)
        value = agent_tools.handle(
            "continuity_worker_dispatch",
            {"project_id": "sample", "root": str(self.root), "task_id": "via-mcp", "model": "recorder",
             "title": "Write docs", "body": "Document the flag."},
        )
        self.assertEqual(value.get("status"), "preview", value)
        self.assertEqual(self.card_row("via-mcp")["status"], "queued")
        self.assertEqual(value["worktree_setup"]["status"], "will-create")


if __name__ == "__main__":
    unittest.main()
