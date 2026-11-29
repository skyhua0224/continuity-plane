"""Worker commits are fetched back into the project's authority repository."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import commit_fetch_back
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    add_task,
    iter_changes,
    register_project,
)


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class FetchBackBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.authority = self.tmp / "authority"
        self.authority.mkdir()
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
        git(self.authority, "init", "-q", "-b", "main")
        git(self.authority, "config", "user.email", "t@example.test")
        git(self.authority, "config", "user.name", "t")
        (self.authority / "base.txt").write_text("base\n")
        git(self.authority, "add", "base.txt")
        git(self.authority, "commit", "-qm", "base")
        register_project(
            self.data,
            project_id="sample",
            control_root=self.authority,
            repository_roots=[self.authority],
        )
        self.task_id = "task-1"

    def clone(self, name):
        clone = self.tmp / name
        git(self.tmp, "clone", "-q", str(self.authority), str(clone))
        git(clone, "config", "user.email", "t@example.test")
        git(clone, "config", "user.name", "t")
        return clone

    def commit_on(self, repo, branch=None, filename="work.txt", message="work"):
        if branch:
            git(repo, "checkout", "-q", "-b", branch)
        (Path(repo) / filename).write_text(message + "\n")
        git(repo, "add", filename)
        git(repo, "commit", "-qm", message)
        return git(repo, "rev-parse", "HEAD")

    def cat_file(self, repo, sha):
        completed = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", sha + "^{commit}"],
            capture_output=True,
            text=True,
        )
        return completed.returncode == 0


class CommitFetchBackTests(FetchBackBase):
    def test_independent_clone_fetches_branch_and_commit(self):
        clone = self.clone("worker")
        sha = self.commit_on(clone, branch="feat-x")
        result = commit_fetch_back.fetch_back(
            self.data,
            "sample",
            self.task_id,
            source=clone,
            branch="feat-x",
            commit=sha,
            text="fixed at " + sha,
            job_id="job-1",
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(self.cat_file(self.authority, sha))
        self.assertEqual(
            git(self.authority, "rev-parse", "refs/continuity/task-1/job-1"), sha
        )
        self.assertEqual(git(self.authority, "rev-parse", "refs/heads/feat-x"), sha)
        self.assertEqual(result["branch_action"], "fast-forwarded")

    def test_linked_worktree_uses_shared_object_store(self):
        worktree = self.tmp / "wt"
        git(self.authority, "worktree", "add", "-q", "-b", "feat-x", str(worktree))
        sha = self.commit_on(worktree)
        result = commit_fetch_back.fetch_back(
            self.data,
            "sample",
            self.task_id,
            source=worktree,
            branch="feat-x",
            commit=sha,
            text="done " + sha,
            job_id="job-1",
        )
        self.assertTrue(result["same_object_store"])
        self.assertEqual(result["status"], "ok")
        self.assertTrue(self.cat_file(self.authority, sha))
        self.assertEqual(result["branch_action"], "skipped")

    def test_non_fast_forward_keeps_existing_branch(self):
        clone = self.clone("worker")
        sha = self.commit_on(clone, branch="feat-x")
        git(self.authority, "checkout", "-q", "-b", "feat-x")
        (self.authority / "adv.txt").write_text("advance\n")
        git(self.authority, "add", "adv.txt")
        git(self.authority, "commit", "-qm", "advance")
        git(self.authority, "checkout", "-q", "main")
        current = git(self.authority, "rev-parse", "refs/heads/feat-x")
        result = commit_fetch_back.fetch_back(
            self.data,
            "sample",
            self.task_id,
            source=clone,
            branch="feat-x",
            commit=sha,
            text="done " + sha,
            job_id="job-1",
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["branch_action"], "not-fast-forward")
        self.assertEqual(git(self.authority, "rev-parse", "refs/heads/feat-x"), current)
        self.assertTrue(self.cat_file(self.authority, sha))
        self.assertEqual(
            git(self.authority, "rev-parse", "refs/continuity/task-1/job-1"), sha
        )

    def test_detached_head_fetches_into_job_ref(self):
        clone = self.clone("worker")
        git(clone, "checkout", "-q", "--detach", "main")
        (clone / "work.txt").write_text("detached\n")
        git(clone, "add", "work.txt")
        git(clone, "commit", "-qm", "detached work")
        sha = git(clone, "rev-parse", "HEAD")
        result = commit_fetch_back.fetch_back(
            self.data,
            "sample",
            self.task_id,
            source=clone,
            branch=None,
            commit=sha,
            text="done " + sha,
            job_id="job-1",
        )
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(result["branch_ref"])
        self.assertTrue(self.cat_file(self.authority, sha))
        self.assertEqual(
            git(self.authority, "rev-parse", "refs/continuity/task-1/job-1"), sha
        )

    def test_missing_source_fails_and_records_event(self):
        result = commit_fetch_back.fetch_back(
            self.data,
            "sample",
            self.task_id,
            source=self.tmp / "does-not-exist",
            branch="feat-x",
            commit="0" * 40,
            text="done",
            job_id="job-1",
        )
        self.assertEqual(result["status"], "failed")
        events = [
            row
            for row in iter_changes(self.data, project_id="sample")
            if row.get("event") == "worker.commits-fetch-failed"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["task_id"], self.task_id)

    def test_with_section_appends_and_respects_limit(self):
        result = {
            "authority": "/authority",
            "same_object_store": False,
            "job_ref": "refs/continuity/task-1/job-1",
            "branch_ref": "refs/heads/feat-x",
            "branch_action": "fast-forwarded",
            "verified": ["a" * 40],
            "missing": [],
            "notes": ["fetched"],
        }
        report = {"text": "hello\n", "bytes": 6, "sha256": "ignored"}
        augmented = commit_fetch_back.with_section(report, result)
        self.assertIn("## Commits fetched to authority", augmented["text"])
        self.assertIn("refs/continuity/task-1/job-1", augmented["text"])
        oversized = {"text": "x" * 65536, "bytes": 65536, "sha256": "ignored"}
        self.assertIs(commit_fetch_back.with_section(oversized, result), oversized)

    def test_cli_task_update_report_fetches_commit(self):
        add_task(
            self.data,
            project_id="sample",
            task_id=self.task_id,
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Implement",
            objective="Focused fix",
            next_action="Run tests",
            exit_criteria=["PASS"],
            assignee="worker",
            body="Implement the bounded parser",
        )
        clone = self.clone("worker")
        sha = self.commit_on(clone, branch="feat-x")
        report_file = clone / "report.md"
        report_file.write_text("fixed at " + sha + "\n")
        argv = [
            "collaboration",
            "task",
            "update",
            "--project-id",
            "sample",
            "--task-id",
            self.task_id,
            "--status",
            "ready-for-review",
            "--branch",
            "feat-x",
            "--commit",
            sha,
            "--report-file",
            str(report_file),
        ]
        previous = os.getcwd()
        os.chdir(clone)
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = entrypoint(argv)
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, err.getvalue())
        self.assertTrue(self.cat_file(self.authority, sha))
        self.assertIn(
            "## Commits fetched to authority", report_file.read_text(encoding="utf-8")
        )
