"""Worker commits are fetched back into the project's authority repository."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import commit_fetch_back, controller_wake
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    add_task,
    iter_changes,
    load_task_record,
    register_project,
)
from continuity_plane.controller_wake import (
    list_wake_deliveries,
    relay_once,
    set_host_policy,
    set_target,
)
from continuity_plane.supervisor import run_attempt
from continuity_plane.worker_dispatch import configure, dispatch
from tests import allow_any_checkout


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
        # skipped because the branch is checked out, but the commit is on it
        self.assertNotIn("undelivered", result)
        self.assertNotIn(
            "NOT BROUGHT BACK", "\n".join(commit_fetch_back.report_section(result))
        )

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
        section = "\n".join(commit_fetch_back.report_section(result))
        self.assertIn("COMMIT NOT BROUGHT BACK", section)
        self.assertIn(sha, section)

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


class DeliveryGapTests(FetchBackBase):
    """Early returns leave branch_action None; the warning must not depend on it."""

    def test_a_failing_delivery_check_keeps_the_fetch_result(self):
        clone = self.clone("worker")
        sha = self.commit_on(clone, branch="feat-x")
        with mock.patch.object(
            commit_fetch_back, "delivery_gap", side_effect=RuntimeError("boom")
        ):
            result = self.fetch(clone, sha)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["verified"], [sha])
        self.assertNotIn("undelivered", result)
        self.assertIn("delivery check failed: boom", result["notes"])

    def fetch(self, source, commit, branch="feat-x"):
        return commit_fetch_back.fetch_back(
            self.data, "sample", self.task_id, source=source, branch=branch,
            commit=commit, job_id="job-1",
        )

    def test_missing_source_warns_only_for_a_commit_off_the_branch(self):
        git(self.authority, "branch", "feat-x")
        on_branch = git(self.authority, "rev-parse", "feat-x")
        gone = self.tmp / "gone"
        self.assertNotIn("undelivered", self.fetch(gone, on_branch))
        self.assertNotIn("undelivered", self.fetch(gone, None))
        result = self.fetch(gone, "0" * 40)
        self.assertIsNone(result["branch_action"])
        self.assertEqual(result["undelivered"]["commits"], ["0" * 40])

    def test_no_branch_warns_when_the_commit_is_on_none(self):
        clone = self.clone("worker")
        git(clone, "checkout", "-q", "--detach")
        sha = self.commit_on(clone)
        result = self.fetch(clone, sha, branch=None)
        self.assertIsNone(result["branch_action"])
        self.assertEqual(result["undelivered"]["commits"], [sha])

    def test_report_text_alone_does_not_count_commits_that_are_on_a_branch(self):
        git(self.authority, "branch", "feat-x")
        later = self.commit_on(self.authority, filename="main-only.txt")
        self.assertIsNone(
            commit_fetch_back.delivery_gap(
                self.data, "sample", self.task_id, branch="feat-x", commits=[],
                text="main is at " + later,
            )
        )
        git(self.authority, "update-ref", "refs/remotes/origin/main", later)
        git(self.authority, "reset", "-q", "--hard", "HEAD~1")
        self.assertIsNone(
            commit_fetch_back.delivery_gap(
                self.data, "sample", self.task_id, branch="feat-x", commits=[],
                text="upstream is at " + later,
            )
        )


class RunnerBase(FetchBackBase):
    """A task worktree on feat-x, a stub worker and a relayed wake."""

    def setUp(self):
        super().setUp()
        allow_any_checkout(self.data, "sample")
        self.worktree = self.tmp / "wt"
        git(self.authority, "worktree", "add", "-q", "-b", "feat-x", str(self.worktree))
        self.old = git(self.worktree, "rev-parse", "HEAD")
        self.sent = self.tmp / "wake.txt"
        set_target(
            self.data,
            "sample",
            target_type="command",
            argv=[
                sys.executable,
                "-c",
                f"import sys;open({str(self.sent)!r},'a').write(sys.stdin.read()+chr(10))",
            ],
        )
        set_host_policy(allow_command_targets=True)
        self.addCleanup(set_host_policy)

    def run_job(self, program, worktree=None, mode="patch"):
        add_task(
            self.data, project_id="sample", task_id=self.task_id, lane_id="lane",
            mode=mode, priority="p1", title="Fix", objective="Fix", next_action="Run",
            exit_criteria=["PASS"], assignee="worker-fake", body="Fix it",
            branch="feat-x", worktree=worktree or self.worktree,
        )
        script = self.tmp / "worker.py"
        script.write_text(textwrap.dedent(program))
        configure(
            self.data, model="fake", provider="custom",
            argv=[sys.executable, str(script), "{prompt}"],
        )
        return dispatch(
            worktree or self.worktree, data_root=self.data, project_id="sample",
            task_id=self.task_id, model="fake",
        )

    def relayed(self):
        relay_once(self.data, project_ids=["sample"], consumer="test")
        return self.sent.read_text()

    def worker(self, body):
        head = f"""
        import json, pathlib, subprocess
        def git(*args, check=True):
            return subprocess.run(["git", *args], check=check, capture_output=True, text=True)
        def done(text):
            print(json.dumps({{"type": "thread.started", "thread_id": "t-1"}}))
            item = {{"type": "agent_message", "text": text}}
            print(json.dumps({{"type": "item.completed", "item": item}}))
        mirror = {str(self.tmp / "mirror")!r}
        """
        return textwrap.dedent(head) + textwrap.dedent(body)

class RunnerFastForwardFailureTests(RunnerBase):
    """A wrapper commits elsewhere and its ff into the task worktree fails."""

    MIRROR_COMMIT = """
        git("clone", "-q", ".", mirror)
        git("-C", mirror, "checkout", "-q", "--detach")
        pathlib.Path(mirror, "work.txt").write_text("work")
        git("-C", mirror, "add", "work.txt")
        git("-C", mirror, "-c", "user.name=t", "-c", "user.email=t@example.test",
            "commit", "-qm", "work")
        sha = git("-C", mirror, "rev-parse", "HEAD").stdout.strip()
    """

    def test_index_lock_blocking_the_ff_is_reported_in_the_wake(self):
        lock = Path(git(self.worktree, "rev-parse", "--absolute-git-dir")) / "index.lock"
        result = self.run_job(
            self.worker(
                textwrap.dedent(self.MIRROR_COMMIT)
                + textwrap.dedent(
                    f"""
                    git("fetch", "-q", mirror, "HEAD")
                    pathlib.Path({str(lock)!r}).touch()
                    assert git("merge", "--ff-only", "FETCH_HEAD", check=False).returncode
                    done("Fixed the parser. Commit: " + sha)
                    """
                )
            )
        )
        sha = git(self.tmp / "mirror", "rev-parse", "HEAD")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(git(self.authority, "rev-parse", "feat-x"), self.old)
        fetch = result["commits_fetch"]
        # what fetch_back itself sees: nothing failed, only the old tip is its own
        self.assertEqual(fetch["status"], "ok")
        self.assertEqual(fetch["branch_action"], "skipped")
        self.assertEqual(fetch["missing"], [])
        self.assertIn(sha, fetch["verified"])
        self.assertEqual(
            fetch["notes"],
            ["commits already shared with the authority repository",
             "feat-x is checked out in a worktree; left unchanged"],
        )
        self.assertEqual(fetch["undelivered"]["commits"], [sha])
        message = self.relayed()
        self.assertEqual(message.count("report_summary="), 1, message)
        summary = message.split("report_summary=")[1].splitlines()[0]
        self.assertTrue(summary.startswith("COMMIT NOT BROUGHT BACK: " + sha), summary)
        self.assertIn(f"index.lock: {lock} (0 bytes, 0 min old)", summary)
        self.assertIn("only if it is empty, older than 10 minutes", summary)
        self.assertIn("no other host or container may use the repository", summary)
        # the grouped form cuts the summary to a fixed length; the hash survives
        row = list_wake_deliveries(self.data, "sample")[0]
        grouped = controller_wake._group_message("sample", [row, row])
        self.assertEqual(grouped.count("COMMIT NOT BROUGHT BACK: " + sha), 2, grouped)
        report = load_task_record(
            self.data, project_id="sample", task_id=self.task_id
        )["details"]["report"]["text"]
        self.assertIn("COMMIT NOT BROUGHT BACK to the task branch feat-x: " + sha, report)
        self.assertTrue(lock.exists())

    def test_no_warning_when_the_commit_is_on_the_branch(self):
        result = self.run_job(
            self.worker(
                """
                pathlib.Path("work.txt").write_text("work")
                git("add", "work.txt")
                git("commit", "-qm", "work")
                done("Commit: " + git("rev-parse", "HEAD").stdout.strip())
                """
            )
        )
        self.assertNotEqual(git(self.authority, "rev-parse", "feat-x"), self.old)
        self.assertNotIn("undelivered", result["commits_fetch"])
        self.assertNotIn("NOT BROUGHT BACK", self.relayed())

    def test_no_warning_when_the_run_has_no_commit(self):
        self.run_job(self.worker('done("Nothing to change at " + git("rev-parse", "HEAD").stdout)'))
        self.assertNotIn("NOT BROUGHT BACK", self.relayed())

    def test_a_clone_left_behind_by_fetch_back_gets_a_second_wake(self):
        clone = self.clone("worker")
        git(clone, "checkout", "-q", "feat-x")
        self.commit_on(self.worktree, filename="other.txt")  # the branch moved on
        result = self.run_job(
            self.worker(
                """
                pathlib.Path("work.txt").write_text("work")
                git("add", "work.txt")
                git("commit", "-qm", "work")
                done("done")
                """
            ),
            worktree=clone,
        )
        sha = git(clone, "rev-parse", "HEAD")
        self.assertEqual(result["commits_fetch"]["undelivered"]["commits"], [sha])
        rows = list_wake_deliveries(self.data, "sample")
        warned = [r for r in rows if "NOT BROUGHT BACK" in (r["report_summary"] or "")]
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual(len(warned), 1, rows)
        self.assertTrue(warned[0]["wake_event_id"].endswith(":commit-not-delivered"))
        self.assertIn(sha, warned[0]["report_summary"])


class CheckoutHeadTests(RunnerBase):
    """Where the worker's HEAD ended up, and what its reflog still shows."""

    COMMIT = """
        pathlib.Path("work.txt").write_text("work")
        git("add", "work.txt")
        git("commit", "-qm", "work")
    """

    def main_moves_ahead(self):
        sha = self.commit_on(self.authority, filename="main-only.txt")
        git(self.authority, "checkout", "-q", "--detach")  # frees main for wt
        return sha

    def assert_quiet(self, result):
        self.assertNotIn("undelivered", result["commits_fetch"])
        message = self.relayed()
        self.assertNotIn("NOT BROUGHT BACK", message)
        self.assertNotIn("Made during this run", message)

    def test_a_reviewer_detached_at_the_main_tip_is_quiet(self):
        tip = self.main_moves_ahead()
        self.assert_quiet(
            self.run_job(
                self.worker(
                    f"""
                    git("checkout", "-q", "--detach", {tip!r})
                    done("Reviewed, compared with main.")
                    """
                ),
                mode="review",
            )
        )

    def test_a_card_commit_that_is_only_the_reviewers_head_is_quiet(self):
        """report_final without a commit records the checkout HEAD on the card."""
        upstream = self.main_moves_ahead()
        for recorded in (upstream, upstream[:12]):
            with self.subTest(recorded=recorded):
                self.assertIsNone(self.gap(recorded, upstream))

    def test_a_card_commit_that_is_an_unpublished_head_is_reported(self):
        git(self.worktree, "checkout", "-q", "--detach")
        sha = self.commit_on(self.worktree)
        self.assertEqual(self.gap(sha, sha)["commits"], [sha])

    def test_an_unreadable_reflog_keeps_the_card_commit_check(self):
        git(self.worktree, "checkout", "-q", "--detach")
        sha = self.commit_on(self.worktree)
        git(self.worktree, "checkout", "-q", "feat-x")
        with mock.patch.object(
            commit_fetch_back, "_dropped_commits", side_effect=ValueError("bad")
        ):
            gap = self.gap(sha, None)
        self.assertEqual(gap["commits"], [sha])

    def gap(self, card_commit, head):
        card = {"commit": card_commit, "branch": "feat-x", "worktree": str(self.worktree)}
        with mock.patch.object(commit_fetch_back, "_task_card", return_value=card):
            return commit_fetch_back.job_delivery_gap(
                self.data, "sample", self.task_id,
                observed={"observed_head": head, "observed_cwd": str(self.worktree)},
                baseline=[], before_fetch=True, since=0,
            )

    def test_a_reviewer_who_checks_out_main_is_quiet(self):
        self.main_moves_ahead()
        self.assert_quiet(
            self.run_job(
                self.worker(
                    """
                    git("checkout", "-q", "main")
                    done("Reviewed on main.")
                    """
                ),
                mode="review",
            )
        )

    def test_a_detached_own_commit_is_still_reported(self):
        result = self.run_job(
            self.worker(
                'git("checkout", "-q", "--detach")\n'
                + textwrap.dedent(self.COMMIT)
                + 'done("See the branch.")'
            )
        )
        sha = git(self.worktree, "rev-parse", "HEAD")
        self.assertEqual(result["commits_fetch"]["undelivered"]["commits"], [sha])
        self.assertIn("COMMIT NOT BROUGHT BACK: " + sha, self.relayed())

    def left_behind(self, before, after):
        """A run that commits, moves away and writes no hash anywhere."""
        self.run_job(
            self.worker(
                before
                + textwrap.dedent(self.COMMIT)
                + 'pathlib.Path("made").write_text(git("rev-parse", "HEAD").stdout)\n'
                + after
                + '\ndone("Rework done, see the branch.")'
            )
        )
        sha = (self.worktree / "made").read_text().strip()
        message = self.relayed()
        self.assertIn("Made during this run, not on the branch: " + sha, message)
        self.assertNotIn("NOT BROUGHT BACK", message)

    def test_a_commit_left_detached_without_a_hash_is_listed(self):
        self.left_behind(
            'git("checkout", "-q", "--detach")\n', 'git("checkout", "-q", "feat-x")'
        )

    def test_a_commit_dropped_by_reset_is_listed_not_called_lost(self):
        self.left_behind("", 'git("reset", "-q", "--hard", "HEAD~1")')

    def test_amend_and_rebase_originals_are_quiet(self):
        upstream = self.main_moves_ahead()
        self.assert_quiet(
            self.run_job(
                self.worker(
                    textwrap.dedent(self.COMMIT)
                    + textwrap.dedent(
                        f"""
                        git("commit", "-q", "--amend", "-m", "work, amended")
                        git("rebase", "-q", {upstream!r})
                        done("Done.")
                        """
                    )
                )
            )
        )

    def test_a_commit_kept_on_another_branch_is_quiet(self):
        self.assert_quiet(
            self.run_job(
                self.worker(
                    'git("checkout", "-q", "-b", "side")\n'
                    + textwrap.dedent(self.COMMIT)
                    + 'git("checkout", "-q", "feat-x")\ndone("Done.")'
                )
            )
        )


class WorkerOptionalLocksTests(FetchBackBase):
    def launched_value(self, environment):
        add_task(
            self.data, project_id="sample", task_id=self.task_id, lane_id="lane",
            mode="patch", priority="p1", title="Env", objective="Env", next_action="Run",
            exit_criteria=["PASS"], assignee="worker",
        )
        out = self.tmp / "env.txt"
        with mock.patch.dict(os.environ, environment):
            if not environment:
                os.environ.pop("GIT_OPTIONAL_LOCKS", None)
            run_attempt(
                self.data, project_id="sample", task_id=self.task_id, assignee="worker",
                command=[
                    sys.executable, "-c",
                    f"import os;open({str(out)!r},'w').write(os.environ['GIT_OPTIONAL_LOCKS'])",
                ],
            )
        return out.read_text()

    def test_workers_default_to_no_optional_locks(self):
        self.assertEqual(self.launched_value({}), "0")

    def test_a_value_set_by_the_user_wins(self):
        self.assertEqual(self.launched_value({"GIT_OPTIONAL_LOCKS": "1"}), "1")
