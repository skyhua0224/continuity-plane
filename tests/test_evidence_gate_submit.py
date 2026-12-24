"""Submission evidence must match trusted dispatcher checks."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from continuity_plane import verification_gate as vg


class SubmissionEvidenceGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.project = "sample"
        self.commit = "a" * 40
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "test@example.test")
        self._git("config", "user.name", "test")
        (self.repo / vg.POLICY_FILE).write_text(
            '[[verify]]\nname = "unit"\ncommand = "true"\n', encoding="utf-8"
        )
        self._git("add", vg.POLICY_FILE)
        self._git("commit", "-qm", "policy")
        from continuity_plane.collaboration_registry import project_data_dir

        project_dir = project_data_dir(self.data, self.project)
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "project-context.json").write_text(
            json.dumps(
                {
                    "schema_version": "context.project-context/v1",
                    "integration": {"root": str(self.repo), "ref": "refs/heads/main"},
                }
            ),
            encoding="utf-8",
        )
        self.task = {"task_id": "task", "commit": self.commit}
        self.policy = vg.load_policy(self.data, self.project)
        self.ids, self.digest = vg._policy_check_contract(self.policy)

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def details(self, *, commit=None, status="pass", dirty=False, policy=None):
        return {
            "verification_records": [
                {
                    "authority": vg.DISPATCHER_AUTHORITY,
                    "commit": commit or self.commit,
                    "dirty": dirty,
                    "policy": policy or {
                        **self.policy["source"],
                        "required_check_ids": self.ids,
                        "check_definition_sha256": self.digest,
                    },
                    "checks": [
                        {
                            "name": "unit",
                            "command": "true",
                            "required": True,
                            "status": status,
                        }
                    ],
                }
            ]
        }

    def test_only_same_commit_required_pass_is_eligible(self):
        self.assertEqual(
            vg.review_submission_gaps(self.task, self.details(), self.data, self.project),
            [],
        )

    def test_wrong_commit_and_dirty_checkout_are_held(self):
        wrong = self.details(commit="b" * 40)
        dirty = self.details(dirty=True)
        self.assertIn("stale", vg.review_submission_gaps(self.task, wrong, self.data, self.project)[0])
        self.assertIn("dirty", vg.review_submission_gaps(self.task, dirty, self.data, self.project)[0])

    def test_unknown_checkout_cleanliness_is_held(self):
        unknown = self.details(dirty=None)
        self.assertIn(
            "cleanliness is unknown",
            vg.review_submission_gaps(self.task, unknown, self.data, self.project)[0],
        )

    def test_failed_and_not_run_checks_are_held(self):
        for status in ("fail", "not-run"):
            with self.subTest(status=status):
                self.assertTrue(
                    vg.review_submission_gaps(
                        self.task, self.details(status=status), self.data, self.project
                    )
                )

    def test_policy_digest_mismatch_is_held(self):
        policy = {
            **self.policy["source"],
            "required_check_ids": self.ids,
            "check_definition_sha256": "0" * 64,
        }
        gaps = vg.review_submission_gaps(
            self.task, self.details(policy=policy), self.data, self.project
        )
        self.assertIn("digest", gaps[0])

    def test_no_required_check_profile_is_not_an_implicit_pass(self):
        (self.repo / vg.POLICY_FILE).write_text("", encoding="utf-8")
        self._git("add", vg.POLICY_FILE)
        self._git("commit", "-qm", "empty checks")
        self.policy = vg.load_policy(self.data, self.project)
        self.ids, self.digest = vg._policy_check_contract(self.policy)
        evidence = self.details(
            policy={
                **self.policy["source"],
                "required_check_ids": self.ids,
                "check_definition_sha256": self.digest,
            }
        )
        gaps = vg.review_submission_gaps(self.task, evidence, self.data, self.project)
        self.assertEqual(gaps[0], "no-required-checks")

    def test_enforce_promotes_only_after_same_sha_dispatcher_pass(self):
        from continuity_plane.collaboration_registry import (
            add_task,
            project_data_dir,
            register_project,
            update_task,
        )
        from continuity_plane.execution_lifecycle import (
            bind_execution,
            mark_execution_submitted,
        )

        register_project(self.data, project_id=self.project, control_root=str(self.tmp.name))
        context_path = project_data_dir(self.data, self.project) / "project-context.json"
        context = json.loads(context_path.read_text(encoding="utf-8"))
        context["integration"] = {"root": str(self.repo), "ref": "refs/heads/main"}
        context["review_submission_gate"] = {"mode": "enforce"}
        context_path.write_text(json.dumps(context), encoding="utf-8")
        add_task(
            self.data,
            project_id=self.project,
            task_id="task",
            lane_id="scope",
            mode="patch",
            priority="p1",
            title="Gate test",
            objective="Verify submit gate",
            next_action="Run checks",
            exit_criteria=["checks pass"],
            assignee="worker",
        )
        update_task(
            self.data,
            project_id=self.project,
            task_id="task",
            branch="feat/test",
            commit=self.commit,
        )
        bind_execution(
            self.data,
            project_id=self.project,
            task_id="task",
            assignee="worker",
            attempt_id="attempt-1",
        )
        self.assertTrue(
            mark_execution_submitted(
                self.data, project_id=self.project, task_id="task", assignee="worker"
            )
        )
        from continuity_plane.collaboration_registry import record_dispatcher_verification

        record_dispatcher_verification(
            self.data,
            self.project,
            "task",
            {
                "commit": self.commit,
                "actor": "dispatcher",
                "dirty": False,
                "policy": {
                    **self.policy["source"],
                    "required_check_ids": self.ids,
                    "check_definition_sha256": self.digest,
                },
                "checks": [
                    {
                        "name": "unit",
                        "command": "true",
                        "required": True,
                        "status": "pass",
                        "result": "0",
                    }
                ],
            },
        )
        result = vg.finalize_review_submission(self.data, self.project, "task")
        self.assertEqual(result["state"], "eligible")
        from continuity_plane.collaboration_registry import load_task_record

        self.assertEqual(
            load_task_record(self.data, project_id=self.project, task_id="task")["task"]["status"],
            "ready-for-review",
        )

    def test_submission_write_error_holds_instead_of_reusing_old_submission(self):
        from continuity_plane.collaboration_registry import (
            add_task, project_data_dir, register_project,
        )
        from continuity_plane.execution_lifecycle import bind_execution

        register_project(self.data, project_id=self.project, control_root=str(self.tmp.name))
        context_path = project_data_dir(self.data, self.project) / "project-context.json"
        context = json.loads(context_path.read_text(encoding="utf-8"))
        context["review_submission_gate"] = {"mode": "observe"}
        context_path.write_text(json.dumps(context), encoding="utf-8")
        add_task(
            self.data, project_id=self.project, task_id="task", lane_id="scope",
            mode="patch", priority="p1", title="Gate", objective="Test",
            next_action="Retry", exit_criteria=["checks"], assignee="worker",
        )
        bind_execution(
            self.data, project_id=self.project, task_id="task", assignee="worker",
            attempt_id="attempt-new",
        )
        from continuity_plane.collaboration_registry import (
            _atomic_write, _ledger_path, _load_ledger, _locked,
        )

        path = _ledger_path(self.data, self.project)
        with _locked(path):
            ledger = _load_ledger(self.data, self.project)
            ledger["task_details"]["task"]["submission"] = {
                "attempt_id": "attempt-old", "commit": self.commit,
                "state": "requested", "evidence_refs": [],
            }
            ledger["execution_bindings"]["task"]["submission_write_error"] = "disk full"
            _atomic_write(path, ledger)
        result = vg.finalize_review_submission(self.data, self.project, "task")
        self.assertEqual(result["state"], "would-hold")
        self.assertEqual(result["reason"], "evidence-write-failed")
        with _locked(path):
            ledger = _load_ledger(self.data, self.project)
            ledger["execution_bindings"]["task"].pop("submission_write_error")
            _atomic_write(path, ledger)
        result = vg.finalize_review_submission(self.data, self.project, "task")
        self.assertEqual(result["state"], "would-hold")
        self.assertEqual(result["reason"], "submission-attempt-mismatch")

    def test_submission_commit_must_match_current_task_commit(self):
        from continuity_plane.collaboration_registry import (
            add_task, project_data_dir, register_project, update_task,
        )
        from continuity_plane.execution_lifecycle import (
            bind_execution, mark_execution_submitted,
        )

        register_project(self.data, project_id=self.project, control_root=str(self.tmp.name))
        context_path = project_data_dir(self.data, self.project) / "project-context.json"
        context = json.loads(context_path.read_text(encoding="utf-8"))
        context["review_submission_gate"] = {"mode": "enforce"}
        context_path.write_text(json.dumps(context), encoding="utf-8")
        add_task(
            self.data, project_id=self.project, task_id="task", lane_id="scope",
            mode="patch", priority="p1", title="Gate", objective="Test",
            next_action="Run", exit_criteria=["checks"], assignee="worker",
        )
        update_task(self.data, project_id=self.project, task_id="task", commit=self.commit)
        bind_execution(self.data, project_id=self.project, task_id="task", assignee="worker", attempt_id="attempt-1")
        mark_execution_submitted(self.data, project_id=self.project, task_id="task", assignee="worker")
        from continuity_plane.collaboration_registry import update_task as update

        update(self.data, project_id=self.project, task_id="task", commit="b" * 40)
        result = vg.finalize_review_submission(self.data, self.project, "task")
        self.assertEqual(result["state"], "held")
        self.assertIn("commit-mismatch", result["reason"])


if __name__ == "__main__":
    unittest.main()
