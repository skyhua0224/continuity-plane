"""The verification gate: rules from the integration ref, three modes, audited overrides."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import verification_gate as vg
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    _load_ledger,
    add_task,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.controller_lease import acquire
from continuity_plane.project_context import context_set

TOKEN = "gate-test-token-0123456789"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


POLICY = """
guarded = ["schemas/**"]
unguarded = ["CLAUDE.md"]

[[verify]]
name = "unit"
command = "python -m unittest -q"
timeout_seconds = 600

[[verify]]
name = "lint"
command = "ruff check ."
required = false

[[checklist]]
id = "tmp-age-cleaning"
paths = ["**/*.sh"]
pattern = "/var/tmp"
check = "Long-lived files under /var/tmp are age-cleaned after 30 days"
source = "2026-11-29 dispatch scripts deleted"
"""


class HistoricalEvidenceTest(unittest.TestCase):
    def test_a_review_reading_a_commit_needs_no_job_or_new_start_record(self):
        task = {"mode": "review", "commit": "a" * 40}
        for details in ({}, {"report": {"job_id": "earlier"}}):
            self.assertEqual(vg.completion_gaps(task, details), [])
            self.assertEqual(vg.stamp(task, details)["by"], "none")
            for mode in ("patch", "scout"):
                self.assertEqual(vg.completion_gaps({**task, "mode": mode}, details),
                                 ["no dispatcher-run verification at " + "a" * 12])


class PolicyParsingTest(unittest.TestCase):
    def test_globs_cover_nested_tests_and_exact_files(self):
        patterns = vg.DEFAULT_GUARDED
        for path in ("tests/test_a.py", "pkg/tests/x/y.py", "src/foo_test.go", "web/a.test.ts",
                     "AGENTS.md", ".github/workflows/ci.yml", vg.POLICY_FILE, "x/conftest.py"):
            self.assertTrue(vg.matches(path, patterns), path)
        for path in ("src/testing.py", "docs/AGENTS.md.bak", "src/latest.py", "README.md"):
            self.assertFalse(vg.matches(path, patterns), path)

    def test_policy_extends_and_trims_defaults_but_always_guards_itself(self):
        policy, errors = vg.parse_policy(POLICY + '\nunguarded_extra = 1\n')
        self.assertEqual(errors, [])
        self.assertIn("schemas/**", policy["guarded"])
        self.assertNotIn("CLAUDE.md", policy["guarded"])
        policy, _ = vg.parse_policy(f'unguarded = ["{vg.POLICY_FILE}"]')
        self.assertIn(vg.POLICY_FILE, policy["guarded"])

    def test_verify_and_checklist_entries_are_validated(self):
        policy, errors = vg.parse_policy(POLICY)
        self.assertEqual([v["name"] for v in policy["verify"]], ["unit", "lint"])
        self.assertEqual(policy["verify"][1]["required"], False)
        self.assertEqual(policy["verify"][0]["timeout_seconds"], 600)
        self.assertEqual(policy["checklist"][0]["id"], "tmp-age-cleaning")
        bad = """
[[verify]]
name = "Bad Name"
command = "x"
[[verify]]
name = "slow"
command = "x"
timeout_seconds = 99999
[[checklist]]
id = "no-trigger"
check = "x"
[[checklist]]
id = "bad-regex"
pattern = "("
check = "x"
"""
        policy, errors = vg.parse_policy(bad)
        self.assertEqual(policy["verify"], [])
        self.assertEqual(policy["checklist"], [])
        self.assertEqual(len(errors), 4)

    def test_invalid_toml_falls_back_to_defaults_with_an_error(self):
        policy, errors = vg.parse_policy("guarded = [")
        self.assertEqual(policy["guarded"], list(vg.DEFAULT_GUARDED))
        self.assertIn("not valid TOML", errors[0])


class GateBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        self.root = self.tmp / "repo"
        self.root.mkdir()
        patcher = mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("CONTINUITY_TASK_ID", "CONTINUITY_PROJECT_ID", "CONTINUITY_ASSIGNEE",
                    "CONTINUITY_CONTROLLER", "CONTINUITY_CONTROLLER_TOKEN"):
            os.environ.pop(key, None)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / vg.POLICY_FILE).write_text(POLICY)
        git(self.root, "add", vg.POLICY_FILE)
        git(self.root, "commit", "-qm", "policy")
        register_project(self.data, project_id="sample", control_root=self.root)
        acquire(self.data, "sample", owner="ctl", token=TOKEN, ttl_seconds=3600)
        self.commit = "a" * 40
        add_task(self.data, project_id="sample", task_id="card", lane_id="lane", mode="patch",
                 priority="p1", title="Fix parser", objective="Fix", next_action="Run",
                 exit_criteria=["PASS"], assignee="worker", body="Fix the parser")
        update_task(self.data, project_id="sample", task_id="card", branch="fix",
                    commit=self.commit, actor="worker")

    def mode(self, value):
        context_set(self.data, "sample", str(self.root), verification_gate=value,
                    controller="ctl", controller_token=TOKEN)

    def test_review_submission_gate_has_a_validated_context_setter(self):
        context_set(
            self.data,
            "sample",
            str(self.root),
            review_submission_gate="observe",
            controller="ctl",
            controller_token=TOKEN,
        )
        self.assertEqual(vg.review_submission_gate_mode(self.data, "sample"), "observe")
        with self.assertRaisesRegex(ValueError, "review-submission-gate"):
            context_set(
                self.data,
                "sample",
                str(self.root),
                review_submission_gate="invalid",
                controller="ctl",
                controller_token=TOKEN,
            )

    def details(self):
        return _load_ledger(self.data, "sample")["task_details"]["card"]

    def put(self, **fields):
        ledger_details = self.details()
        ledger_details.update(fields)
        from continuity_plane.collaboration_registry import _atomic_write, _ledger_path

        ledger = _load_ledger(self.data, "sample")
        ledger["task_details"]["card"] = ledger_details
        _atomic_write(_ledger_path(self.data, "sample"), ledger)

    def observed(self, status="pass", commit=None):
        return {"commit": commit or self.commit, "actor": "dispatcher",
                "authority": vg.DISPATCHER_AUTHORITY,
                "checks": [{"name": "unit", "command": "python -m unittest", "result": "ok",
                            "status": status, "required": True}]}

    def complete(self, **kwargs):
        kwargs.setdefault("actor", "ctl")
        return update_task(self.data, project_id="sample", task_id="card", status="completed",
                           controller_token=TOKEN, **kwargs)


class PolicySourceTest(GateBase):
    def test_policy_is_read_from_the_integration_ref_not_a_checkout(self):
        git(self.root, "checkout", "-q", "-b", "loosen")
        (self.root / vg.POLICY_FILE).write_text('unguarded = ["tests/**"]\n')
        git(self.root, "commit", "-qam", "loosen the checks")
        policy = vg.load_policy(self.data, "sample")
        self.assertTrue(policy["source"]["present"])
        self.assertEqual(policy["source"]["commit"], git(self.root, "rev-parse", "main"))
        self.assertIn("tests/**", policy["guarded"])
        self.assertEqual([v["name"] for v in policy["verify"]], ["unit", "lint"])

    def test_a_missing_policy_file_means_defaults(self):
        git(self.root, "rm", "-q", vg.POLICY_FILE)
        git(self.root, "commit", "-qm", "drop policy")
        policy = vg.load_policy(self.data, "sample")
        self.assertFalse(policy["source"]["present"])
        self.assertEqual(policy["verify"], [])
        self.assertEqual(policy["errors"], [])


class GateModesTest(GateBase):
    def test_observe_is_the_default_and_records_what_it_would_refuse(self):
        self.assertEqual(vg.gate_mode(self.data, "sample"), "observe")
        self.complete()
        gate = self.details()["completion_gate"]
        self.assertEqual(gate["outcome"], "would-refuse")
        self.assertIn("no dispatcher-run verification", gate["gaps"][0])
        changes = list_changes(self.data, project_id="sample", max_results=200)["changes"]
        events = [c for c in changes if c.get("event") == "task.verification-gate"]
        self.assertEqual(events[-1]["outcome"], "would-refuse")

    def test_off_records_nothing(self):
        self.mode("off")
        self.complete()
        self.assertNotIn("completion_gate", self.details())

    def test_enforce_refuses_without_dispatcher_verification(self):
        self.mode("enforce")
        before = _load_ledger(self.data, "sample")["tasks"][0]["status"]
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.complete()
        self.assertEqual(caught.exception.details["failed_gate"], "verification_gate")
        self.assertEqual(_load_ledger(self.data, "sample")["tasks"][0]["status"], before)

    def test_a_self_declared_record_does_not_satisfy_the_gate(self):
        self.mode("enforce")
        declared = {**self.observed()}
        declared["authority"] = "executor-declared-evidence"
        self.put(verification_records=[declared])
        with self.assertRaises(CollaborationRegistryError):
            self.complete()

    def test_enforce_passes_with_a_passing_dispatcher_record_at_the_commit(self):
        self.mode("enforce")
        self.put(verification_records=[self.observed()])
        self.complete()
        self.assertEqual(self.details()["completion_gate"]["outcome"], "clean")

    def test_a_record_at_an_older_commit_or_a_failure_does_not_count(self):
        self.mode("enforce")
        self.put(verification_records=[self.observed(commit="b" * 40)])
        with self.assertRaises(CollaborationRegistryError):
            self.complete()
        self.put(verification_records=[self.observed(status="fail")])
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.complete()
        self.assertIn("verification failed", str(caught.exception))

    def test_changed_checks_must_be_accepted_by_the_controller(self):
        self.mode("enforce")
        self.put(verification_records=[self.observed()],
                 check_changes=[{"commit": self.commit, "files": [{"status": "M", "path": "tests/test_a.py"}]}])
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.complete()
        self.assertIn("tests/test_a.py", str(caught.exception))
        with self.assertRaises(ValueError):
            update_task(self.data, project_id="sample", task_id="card", actor="worker",
                        accept_check_changes="looks fine", controller_token="wrong-token-000000")
        update_task(self.data, project_id="sample", task_id="card", actor="ctl",
                    controller_token=TOKEN, accept_check_changes="expected output changed with the format")
        self.complete()
        accepted = self.details()["check_changes"][-1]["accepted"]
        self.assertEqual(accepted["by"], "ctl")

    def test_a_stale_review_or_a_changes_needed_verdict_blocks(self):
        self.mode("enforce")
        self.put(verification_records=[self.observed()],
                 reviews=[{"subject_commit": "b" * 40, "verdict": "accept"}])
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.complete()
        self.assertIn("last review covers bbbbbbbbbbbb", str(caught.exception))
        self.put(reviews=[{"subject_commit": self.commit, "verdict": "changes-needed"}])
        with self.assertRaises(CollaborationRegistryError):
            self.complete()
        self.put(reviews=[{"subject_commit": self.commit, "verdict": "accept"}])
        self.complete()

    def test_an_audited_reason_or_the_owner_completes_anyway(self):
        self.mode("enforce")
        self.complete(unverified_reason="docs-only change, verified by reading")
        gate = self.details()["completion_gate"]
        self.assertEqual(gate["outcome"], "overridden")
        self.assertIn("docs-only", gate["reason"])
        update_task(self.data, project_id="sample", task_id="card", status="ready-for-review", actor="ctl")
        update_task(self.data, project_id="sample", task_id="card", status="completed", actor="owner-telegram")
        self.assertEqual(self.details()["completion_gate"]["outcome"], "accepted-by-owner")

    def test_the_override_needs_the_controller_lease(self):
        self.mode("enforce")
        with self.assertRaises(ValueError):
            update_task(self.data, project_id="sample", task_id="card", status="completed",
                        actor="worker", unverified_reason="trust me")

    def test_a_card_without_a_commit_has_nothing_to_verify(self):
        self.mode("enforce")
        add_task(self.data, project_id="sample", task_id="research", lane_id="lane", mode="scout",
                 priority="p2", title="Research", objective="Read", next_action="Read",
                 exit_criteria=["Notes"], assignee="worker", body="Read the docs")
        update_task(self.data, project_id="sample", task_id="research", status="completed", actor="ctl")

    def test_stamp_names_who_verified_the_commit(self):
        task = {"commit": self.commit}
        self.assertEqual(vg.stamp(task, {})["by"], "none")
        self.assertEqual(vg.stamp(task, {"verification_records": [self.observed()]})["summary"],
                         "1/1 checks passed (dispatcher)")


if __name__ == "__main__":
    unittest.main()
