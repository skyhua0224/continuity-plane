"""Guarded checks a job changed are recorded from the integration ref's policy."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import commit_fetch_back, verification_gate as vg, worker_dispatch
from continuity_plane.check_changes import after_job, parse_name_status, report_section
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    _load_ledger,
    add_task,
    iter_changes,
    register_project,
    update_task,
)
from continuity_plane.controller_lease import acquire
from continuity_plane.project_context import context_set

TOKEN = "checks-test-token-0123456789"
JOB = {"project_id": "sample", "task_id": "card", "job_id": "job-1"}


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class CheckChangesBase(unittest.TestCase):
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
        for name, text in {
            "base.txt": "base\n",
            "tests/test_a.py": "assert True\n",
            "schemas/keep.json": "{}\n",
            "CLAUDE.md": "rules\n",
            vg.POLICY_FILE: 'unguarded = ["CLAUDE.md"]\n',
        }.items():
            self.write(self.authority, name, text)
        git(self.authority, "add", ".")
        git(self.authority, "commit", "-qm", "base")
        register_project(
            self.data,
            project_id="sample",
            control_root=self.authority,
            repository_roots=[self.authority],
        )
        acquire(self.data, "sample", owner="ctl", token=TOKEN, ttl_seconds=3600)
        add_task(self.data, project_id="sample", task_id="card", lane_id="lane", mode="patch",
                 priority="p1", title="Fix parser", objective="Fix", next_action="Run",
                 exit_criteria=["PASS"], assignee="worker", body="Fix the parser")

    def write(self, root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def main_head(self):
        return git(self.authority, "rev-parse", "main")

    def worker(self, name="worker"):
        clone = self.tmp / name
        git(self.tmp, "clone", "-q", str(self.authority), str(clone))
        git(clone, "config", "user.email", "t@example.test")
        git(clone, "config", "user.name", "t")
        git(clone, "checkout", "-q", "-b", "feat-x")
        return clone

    def commit_on(self, repo, files, *, remove=()):
        for name, text in files.items():
            self.write(repo, name, text)
        for name in remove:
            git(repo, "rm", "-q", name)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "work")
        return git(repo, "rev-parse", "HEAD")

    def fetched(self, clone, tip):
        """The worker's commits fetched back, as the post-job hook receives them."""
        return commit_fetch_back.fetch_back(
            self.data, "sample", "card", source=clone, branch="feat-x", commit=tip,
            job_id="job-1",
        )

    def check(self, clone, tip):
        job = {**JOB, "data_root": str(self.data)}
        return after_job(job, {}, self.fetched(clone, tip))

    def details(self):
        return _load_ledger(self.data, "sample")["task_details"]["card"]

    def events(self, name):
        return [row for row in iter_changes(self.data, project_id="sample") if row.get("event") == name]

    def observed(self, commit):
        return {"commit": commit, "actor": "dispatcher", "authority": vg.DISPATCHER_AUTHORITY,
                "checks": [{"name": "unit", "command": "python -m unittest", "result": "ok",
                            "status": "pass", "required": True}]}

    def put(self, **fields):
        from continuity_plane.collaboration_registry import _atomic_write, _ledger_path

        ledger = _load_ledger(self.data, "sample")
        ledger["task_details"]["card"].update(fields)
        _atomic_write(_ledger_path(self.data, "sample"), ledger)

    def task_update(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint(argv)
        return code, out.getvalue(), err.getvalue()


class RecordingTests(CheckChangesBase):
    def test_a_modified_test_is_recorded_and_a_new_test_is_not(self):
        clone = self.worker()
        tip = self.commit_on(clone, {
            "tests/test_a.py": "assert False\n",
            "tests/test_new.py": "assert True\n",
            "src/feature.py": "value = 1\n",
        })
        job = {**JOB, "data_root": str(self.data)}
        hook = worker_dispatch._verification_after_job(job, {}, self.fetched(clone, tip))
        self.assertEqual(hook["check_changes"]["status"], "ok")
        self.assertEqual(
            hook["check_changes"]["files"], [{"status": "M", "path": "tests/test_a.py"}]
        )
        record = self.details()["check_changes"][-1]
        self.assertEqual(
            {k: v for k, v in record.items() if k != "recorded_at"},
            {"commit": tip, "base": self.main_head(),
             "files": [{"status": "M", "path": "tests/test_a.py"}],
             "policy_commit": self.main_head(), "job_id": "job-1"},
        )
        self.assertTrue(record["recorded_at"])
        events = self.events("worker.checks-changed")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["task_id"], "card")
        self.assertEqual(events[0]["commit"], tip)
        self.assertEqual(events[0]["job_id"], "job-1")
        self.assertEqual(events[0]["file_count"], 1)
        self.assertEqual(events[0]["paths"], ["tests/test_a.py"])

    def test_a_rename_of_a_guarded_file_is_recorded_with_its_old_path(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"src/renamed.py": "assert True\n"}, remove=["tests/test_a.py"])
        out = self.check(clone, tip)
        self.assertEqual(
            out["files"], [{"status": "R", "path": "src/renamed.py", "old_path": "tests/test_a.py"}]
        )

    def test_policy_on_main_guards_extra_paths(self):
        self.write(self.authority, vg.POLICY_FILE, 'guarded = ["schemas/**"]\nunguarded = ["CLAUDE.md"]\n')
        git(self.authority, "commit", "-qam", "guard schemas")
        clone = self.worker()
        tip = self.commit_on(clone, {"schemas/keep.json": '{"changed": true}\n'})
        out = self.check(clone, tip)
        self.assertEqual(out["files"], [{"status": "M", "path": "schemas/keep.json"}])
        self.assertEqual(out["policy_commit"], self.main_head())

    def test_a_policy_edit_on_the_worker_branch_only_records_the_policy_file(self):
        clone = self.worker()
        tip = self.commit_on(clone, {
            vg.POLICY_FILE: 'guarded = ["schemas/**"]\nunguarded = ["tests/**", "CLAUDE.md"]\n',
            "schemas/keep.json": '{"changed": true}\n',
            "tests/test_a.py": "assert False\n",
        })
        out = self.check(clone, tip)
        self.assertEqual(out["files"], [
            {"status": "M", "path": vg.POLICY_FILE},
            {"status": "M", "path": "tests/test_a.py"},
        ])

    def test_a_clean_tip_is_recorded_without_a_journal_event(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"src/feature.py": "value = 2\n"})
        out = self.check(clone, tip)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["files"], [])
        self.assertEqual(self.details()["check_changes"][-1]["commit"], tip)
        self.assertEqual(self.events("worker.checks-changed"), [])

    def test_nothing_fetched_is_skipped_and_nothing_recorded(self):
        job = {**JOB, "data_root": str(self.data)}
        self.assertEqual(after_job(job, {}, None)["status"], "skipped")
        failed = commit_fetch_back.fetch_back(
            self.data, "sample", "card", source=self.tmp / "missing", branch="feat-x",
            commit="0" * 40, job_id="job-1",
        )
        out = after_job(job, {}, failed)
        self.assertEqual(out["status"], "skipped")
        self.assertTrue(out["reason"])
        self.assertNotIn("check_changes", self.details())

    def test_the_same_fetch_twice_keeps_one_record_and_its_acceptance(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"tests/test_a.py": "assert False\n"})
        self.check(clone, tip)
        update_task(self.data, project_id="sample", task_id="card", commit=tip, actor="worker")
        update_task(self.data, project_id="sample", task_id="card", actor="ctl",
                    controller_token=TOKEN, accept_check_changes="expected output changed")
        self.check(clone, tip)
        changes = self.details()["check_changes"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["accepted"]["by"], "ctl")
        self.assertEqual(len(self.events("worker.checks-changed")), 1)


class UpdatePathTests(CheckChangesBase):
    """`task update --commit X` records the same way the post-job hook does."""

    def ready_for_review(self, clone, tip, *extra):
        report_file = clone / "report.md"
        report_file.write_text(f"# Report: card\n\nfixed at {tip}\n", encoding="utf-8")
        previous = os.getcwd()
        os.chdir(clone)
        try:
            return self.task_update([
                "task", "update", "--project-id", "sample", "--task-id", "card",
                "--status", "ready-for-review", "--branch", "feat-x", "--commit", tip,
                "--report-file", str(report_file), *extra,
            ])
        finally:
            os.chdir(previous)

    def test_task_update_records_the_fetched_tip(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"tests/test_a.py": "assert False\n"})
        code, out, err = self.ready_for_review(clone, tip)
        self.assertEqual(code, 0, err)
        printed = json.loads(out)
        self.assertEqual(printed["check_changes"]["files"], [{"status": "M", "path": "tests/test_a.py"}])
        record = self.details()["check_changes"][-1]
        self.assertEqual((record["commit"], record["base"]), (tip, self.main_head()))
        self.assertIsNone(record["job_id"])

    def test_a_dry_run_compares_without_recording(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"tests/test_a.py": "assert False\n"})
        code, out, err = self.ready_for_review(clone, tip, "--dry-run")
        self.assertEqual(code, 0, err)
        printed = json.loads(out)
        self.assertEqual(printed["check_changes"]["files"], [{"status": "M", "path": "tests/test_a.py"}])
        self.assertNotIn("check_changes", self.details())

    def test_enforce_refuses_completion_until_the_controller_accepts_the_changes(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"tests/test_a.py": "assert False\n"})
        code, _, err = self.ready_for_review(clone, tip)
        self.assertEqual(code, 0, err)
        context_set(self.data, "sample", str(self.authority), verification_gate="enforce",
                    controller="ctl", controller_token=TOKEN)
        self.put(verification_records=[self.observed(tip)])
        with self.assertRaises(CollaborationRegistryError) as caught:
            update_task(self.data, project_id="sample", task_id="card", status="completed",
                        actor="ctl", controller_token=TOKEN)
        self.assertEqual(caught.exception.details["failed_gate"], "verification_gate")
        self.assertIn("tests/test_a.py", str(caught.exception))
        update_task(self.data, project_id="sample", task_id="card", actor="ctl",
                    controller_token=TOKEN, accept_check_changes="expected output changed")
        update_task(self.data, project_id="sample", task_id="card", status="completed",
                    actor="ctl", controller_token=TOKEN)
        self.assertEqual(self.details()["completion_gate"]["outcome"], "clean")

    def test_worker_report_lists_the_changed_checks_and_the_accept_command(self):
        clone = self.worker()
        tip = self.commit_on(clone, {"tests/test_a.py": "assert False\n"})
        code, _, err = self.ready_for_review(clone, tip)
        self.assertEqual(code, 0, err)
        code, out, err = self.task_update([
            "worker", "report", "--project-id", "sample", "--task-id", "card",
            "--data-root", str(self.data),
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("## Checks changed by this job", out)
        self.assertIn("- M tests/test_a.py", out)
        self.assertIn(
            "continuity task update --project-id sample --task-id card "
            '--accept-check-changes "<reason>" --actor <controller> --controller-token-file PATH',
            out,
        )
        self.assertLess(out.index("## Checks changed by this job"), out.index("fixed at"))

    def test_report_section_shows_a_clean_or_accepted_check(self):
        clean = [{"commit": "a" * 40, "base": "b" * 40, "files": []}]
        text = "\n".join(report_section("sample", "card", clean))
        self.assertIn("none at aaaaaaaaaaaa", text)
        self.assertNotIn("--accept-check-changes", text)
        accepted = [{"commit": "a" * 40, "files": [{"status": "R", "path": "src/x.py", "old_path": "tests/x.py"}],
                     "accepted": {"by": "ctl", "reason": "moved"}}]
        text = "\n".join(report_section("sample", "card", accepted))
        self.assertIn("- R src/x.py (from tests/x.py)", text)
        self.assertIn("accepted by ctl: moved", text)
        self.assertNotIn("--accept-check-changes", text)
        self.assertEqual(report_section("sample", "card", []), [])


class ParsingTests(unittest.TestCase):
    def test_name_status_entries_keep_rename_sources(self):
        entries = parse_name_status(
            "M\x00src/a.py\x00A\x00src/new.py\x00R100\x00tests/old.py\x00src/moved.py\x00D\x00tests/gone.py\x00"
        )
        self.assertEqual(entries, [
            ("M", "src/a.py", None),
            ("A", "src/new.py", None),
            ("R100", "src/moved.py", "tests/old.py"),
            ("D", "tests/gone.py", None),
        ])


if __name__ == "__main__":
    unittest.main()

