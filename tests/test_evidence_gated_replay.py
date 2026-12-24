"""Evidence-gated submission contracts and frozen replay."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from continuity_plane import verification_gate as vg


class EvidenceContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.project = "sample"
        self.commit = "a" * 40
        self.task = {"task_id": "task", "commit": self.commit}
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
                    "integration": {
                        "root": str(self.repo),
                        "ref": "refs/heads/main",
                    },
                }
            ),
            encoding="utf-8",
        )

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def bundle(self, details=None):
        return vg.evidence_bundle(
            self.data,
            self.project,
            self.task,
            details or {"verification_records": []},
            attempt_id="attempt-1",
        )

    def test_bundle_has_contract_fields_and_schema_accepts_it(self):
        bundle = self.bundle()
        self.assertEqual(bundle["schema_version"], vg.EVIDENCE_BUNDLE_SCHEMA)
        self.assertEqual(bundle["commit"], self.commit)
        self.assertEqual(len(bundle["check_definition_sha256"]), 64)
        self.assertEqual(bundle["required_check_ids"], ["unit"])
        self.assertNotIn("required_checks", bundle)
        self.assertNotIn("findings_refs", bundle)
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads(
            Path("schemas/egat/evidence-bundle.schema.json").read_text(encoding="utf-8")
        )
        jsonschema.Draft202012Validator(schema).validate(
            bundle
        )

    def test_bundle_rejects_unknown_integration_commit(self):
        from continuity_plane.collaboration_registry import project_data_dir

        (project_data_dir(self.data, self.project) / "project-context.json").write_text(
            json.dumps({"integration": {"root": str(Path(self.tmp.name) / "missing"), "ref": "refs/heads/main"}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "not evaluable"):
            self.bundle()

    def test_bundle_ignores_worker_check_definitions_and_deduplicates_evidence(self):
        details = {
            "verification_records": [
                {
                    "authority": vg.DISPATCHER_AUTHORITY,
                    "commit": self.commit,
                    "job_id": "job-1",
                    "checks": [{"name": "attacker", "required": True}],
                },
                {
                    "authority": vg.DISPATCHER_AUTHORITY,
                    "commit": self.commit,
                    "job_id": "job-1",
                    "checks": [{"name": "attacker", "required": True}],
                },
            ]
        }
        bundle = self.bundle(details)
        self.assertEqual(bundle["required_check_ids"], ["unit"])
        self.assertEqual(len(bundle["dispatcher_evidence_refs"]), 1)

    def test_observe_evaluation_does_not_change_card_status(self):
        details = {
            "verification_records": [
                {
                    "authority": vg.DISPATCHER_AUTHORITY,
                    "commit": self.commit,
                    "checks": [{"name": "unit", "required": True, "status": "fail"}],
                }
            ]
        }
        result = vg.record_review_submission(
            self.data, self.project, {**self.task, "status": "active"}, details, actor="worker"
        )
        self.assertEqual(result["mode"], "off")
        self.assertTrue(result["would_hold"])
        self.assertEqual(self.task.get("status"), None)

    def test_observe_events_are_idempotent(self):
        from continuity_plane.collaboration_registry import project_data_dir

        project_dir = project_data_dir(self.data, self.project)
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "project-context.json").write_text(
            json.dumps(
                {
                    "review_submission_gate": "observe",
                    "integration": {"root": str(self.repo), "ref": "refs/heads/main"},
                }
            ),
            encoding="utf-8",
        )
        details = {
            "verification_records": [
                {
                    "authority": vg.DISPATCHER_AUTHORITY,
                    "commit": self.commit,
                    "job_id": "job-1",
                    "checks": [{"name": "unit", "required": True, "status": "pass"}],
                }
            ]
        }
        first = vg.record_review_submission(self.data, self.project, self.task, details, attempt_id="a1")
        second = vg.record_review_submission(self.data, self.project, self.task, details, attempt_id="a1")
        self.assertEqual(first["submission"]["event_id"], second["submission"]["event_id"])
        rows = (project_dir / "changes.jsonl").read_text().splitlines()
        self.assertEqual(sum(json.loads(row)["event"] == "worker.review-submitted" for row in rows), 1)
        self.assertEqual(sum(json.loads(row)["event"] == "worker.evidence-gate-evaluated" for row in rows), 1)

    def test_report_view_event_contains_metadata_but_no_report_text(self):
        from continuity_plane.review_binding import record_report_viewed

        event = record_report_viewed(
            self.data,
            self.project,
            actor="controller",
            subject_task="task",
            report_digest="c" * 64,
            bytes=123,
            redaction_state="complete",
        )
        self.assertEqual(event["event"], "controller.report-viewed")
        self.assertEqual(event["bytes"], 123)
        self.assertNotIn("text", event)

    def test_machine_checkable_finding_requires_evidence_binding(self):
        from continuity_plane.review_binding import validate_verdict_block

        valid, error = validate_verdict_block(
            '{"verdict":"accept","findings":[{"severity":"low","file":"x.py",'
            '"summary":"covered","machine_checkable":true,"check_id":"unit",'
            '"evidence_ref":"dispatcher-verification://x"}],"not_verified":[]}'
        )
        self.assertIsNone(error)
        self.assertEqual(valid["findings"][0]["check_id"], "unit")
        invalid, error = validate_verdict_block(
            '{"verdict":"accept","findings":[{"severity":"low","file":"x.py",'
            '"summary":"covered","machine_checkable":true}],"not_verified":[]}'
        )
        self.assertIsNone(invalid)
        self.assertIn("require check_id", error)


class ReplayTest(unittest.TestCase):
    def test_replay_is_deterministic_and_separates_unjoinable(self):
        commit = "a" * 40
        rows = [
            {
                "cursor": 1,
                "event": "worker.review-submitted",
                "task_id": "task",
                "submission_id": "submission:task",
                "commit": commit,
                "observed_at": "2026-12-19T00:00:00Z",
            },
            {
                "cursor": 2,
                "event": "worker.verification-recorded",
                "task_id": "task",
                "commit": commit,
                "outcome": "pass",
                "required_failed": [],
                "dirty": True,
                "observed_at": "2026-12-19T00:00:01Z",
            },
            {
                "cursor": 3,
                "event": "worker.review-submitted",
                "task_id": "bad",
                "commit": "short",
                "observed_at": "2026-12-19T00:00:02Z",
            },
        ]
        first = vg.replay_evidence_gate(
            Path(self._temp_data()), "sample", as_of="2026-12-19T00:00:10Z", events=rows
        )
        second = vg.replay_evidence_gate(
            Path(self._temp_data()), "sample", as_of="2026-12-19T00:00:10Z", events=rows
        )
        self.assertEqual(first, second)
        self.assertEqual(first["submissions"][0]["result"], "fail")
        self.assertEqual(len(first["unjoinable_events"]), 1)

    def test_replay_uses_captured_policy_commit_not_live_ref(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
            (root / vg.POLICY_FILE).write_text('[[verify]]\nname = "old"\ncommand = "true"\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", vg.POLICY_FILE], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "old policy"], check=True)
            policy_commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            (root / vg.POLICY_FILE).write_text('[[verify]]\nname = "new"\ncommand = "false"\n', encoding="utf-8")
            data = Path(temp) / "data"
            from continuity_plane.collaboration_registry import project_data_dir

            project_dir = project_data_dir(data, "sample")
            project_dir.mkdir(parents=True, exist_ok=True)
            (project_dir / "project-context.json").write_text(
                json.dumps({"integration": {"root": str(root), "ref": "refs/heads/main"}}), encoding="utf-8"
            )
            rows = [
                {
                    "cursor": 1,
                    "event": "worker.review-submitted",
                    "task_id": "task",
                    "submission_id": "submission:task",
                    "commit": "a" * 40,
                    "integration_ref": "refs/heads/main",
                    "integration_commit": policy_commit,
                    "observed_at": "2026-12-19T00:00:00Z",
                }
            ]
            first = vg.replay_evidence_gate(data, "sample", events=rows)
            second = vg.replay_evidence_gate(data, "sample", events=rows)
            self.assertEqual(first["policy_sha256"], second["policy_sha256"])
            self.assertEqual(first["policy_sha256"], vg._policy_digest(
                data, "sample", integration_commit=policy_commit, integration_ref="refs/heads/main"
            ))

    def _temp_data(self):
        if not hasattr(self, "temp_data"):
            self.temp_data = tempfile.mkdtemp()
            self.addCleanup(lambda: __import__("shutil").rmtree(self.temp_data, ignore_errors=True))
        return self.temp_data


if __name__ == "__main__":
    unittest.main()
