"""Tests for B: deterministic read-only test/check integrity scanner (WARN only)."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from continuity_plane import cli
from continuity_plane import collaboration_registry as reg
from continuity_plane import integrity_scan
from continuity_plane import project_context
from continuity_plane import verification_gate

FIXTURES_FILE = Path(__file__).parent / "fixtures" / "integrity-scan" / "cases.json"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-m", "base")
    return _git(repo, "rev-parse", "HEAD")


def _commit_state(repo: Path, base_files: dict[str, str], commit_files: dict[str, str]) -> str:
    for rel in base_files:
        if rel not in commit_files:
            target = repo / rel
            if target.exists():
                target.unlink()
    for rel, content in commit_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


class IntegrityScanTests(unittest.TestCase):
    def test_fixture_cases_and_tiering(self) -> None:
        cases = json.loads(FIXTURES_FILE.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 20)
        warn_high_cases = 0

        for case in cases:
            with self.subTest(case=case["id"]):
                with tempfile.TemporaryDirectory() as tmp:
                    repo = Path(tmp) / "repo"
                    base = _init_repo(repo, case["base_files"])
                    commit = _commit_state(repo, case["base_files"], case["commit_files"])
                    result = integrity_scan.scan_diff(repo, base, commit)

                    self.assertEqual(result["status"], case["expected_status"])
                    self.assertEqual(result["scanner_version"], integrity_scan.SCANNER_VERSION)
                    got_rules = sorted({item["rule_id"] for item in result["findings"]})
                    self.assertEqual(got_rules, sorted(case["expected_rules"]))

                    for rule_id, expected_tier in case["expected_tiers"].items():
                        matched = [f for f in result["findings"] if f["rule_id"] == rule_id]
                        self.assertTrue(matched, f"missing finding for {rule_id}")
                        self.assertEqual(matched[0]["tier"], expected_tier)
                        self.assertTrue(matched[0]["evidence_ref"].startswith("integrity-finding://"))

                    if result["warn_high_count"] > 0:
                        warn_high_cases += 1

        self.assertGreater(warn_high_cases, 0)

    def test_unsupported_language_explicitly_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"tests/app_test.go": "package app\n"})
            commit = _commit_state(
                repo,
                {"tests/app_test.go": "package app\n"},
                {"tests/app_test.go": "package app\nfunc TestA() {}\n"},
            )
            result = integrity_scan.scan_diff(repo, base, commit)
            self.assertEqual(result["status"], "indeterminate")
            self.assertEqual(len(result["unsupported_files"]), 1)
            self.assertEqual(result["unsupported_files"][0]["language"], "go")

    def test_unsupported_language_outside_tests_stays_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"src/app.go": "package app\n"})
            commit = _commit_state(
                repo,
                {"src/app.go": "package app\n"},
                {"src/app.go": "package app\nfunc A() {}\n"},
            )
            result = integrity_scan.scan_diff(repo, base, commit)
            self.assertEqual(result["status"], "clean")
            self.assertEqual(result["unsupported_files"], [])

    def test_binary_change_never_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"README.md": "hello\n"})
            bin_path = repo / "assets" / "logo.bin"
            bin_path.parent.mkdir(parents=True, exist_ok=True)
            bin_path.write_bytes(b"\x00\x01\x02\x03binary-payload")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "add binary")
            commit = _git(repo, "rev-parse", "HEAD")

            result = integrity_scan.scan_diff(repo, base, commit)
            self.assertEqual(result["status"], "warn")
            rules = [f["rule_id"] for f in result["findings"]]
            self.assertIn("binary_file_changed", rules)
            self.assertEqual(result["findings"][0]["tier"], "warn-low")

    def test_git_cat_file_and_raw_diff_failures_return_indeterminate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"tests/test_ok.py": "def test_a():\n    assert 1 == 1\n"})
            commit = _commit_state(
                repo,
                {"tests/test_ok.py": "def test_a():\n    assert 1 == 1\n"},
                {"tests/test_ok.py": "def test_a():\n    assert 2 == 2\n"},
            )
            real_git_run = integrity_scan._git_run

            def fake_git_run(repo_root: Path, args: list[str]):
                if args[:2] == ["diff", "--raw"]:
                    return 128, b"", "simulated raw diff failure"
                if args[:2] == ["cat-file", "-s"]:
                    return 128, b"", "simulated cat-file failure"
                return real_git_run(repo_root, args)

            with mock.patch.object(integrity_scan, "_git_run", side_effect=fake_git_run):
                result = integrity_scan.scan_diff(repo, base, commit)
            self.assertEqual(result["status"], "indeterminate")
            self.assertIn("diff_failure", result["indeterminate_breakdown"])
            self.assertIn("unreadable_blob", result["indeterminate_breakdown"])

    def test_scan_task_integrity_unknown_base_returns_indeterminate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_root = tmp_path / "data"
            repo = tmp_path / "repo"
            _init_repo(repo, {"tests/test_a.py": "def test_a():\n    assert True\n"})
            commit = _commit_state(
                repo,
                {"tests/test_a.py": "def test_a():\n    assert True\n"},
                {"tests/test_a.py": "def test_a():\n    assert 1 == 1\n"},
            )
            reg.register_project(data_root, project_id="p-nobase", control_root=str(repo))
            project_context.context_set(data_root, "p-nobase", str(repo), "refs/heads/main")
            reg.add_task(
                data_root,
                project_id="p-nobase",
                task_id="t-nobase",
                title="no base task",
                assignee="worker-1",
                lane_id="default",
                mode="patch",
                priority="p1",
                objective="test missing base",
                next_action="scan",
                exit_criteria=["ok"],
            )
            reg.update_task(data_root, project_id="p-nobase", task_id="t-nobase", commit=commit)
            result = reg.scan_task_integrity(data_root, project_id="p-nobase", task_id="t-nobase")
            self.assertEqual(result["status"], "indeterminate")
            self.assertEqual(result["indeterminate_reasons"], ["missing_base_commit"])
            self.assertEqual(result["indeterminate_breakdown"], {"missing_base_commit": 1})

    def test_scan_task_integrity_uses_top_level_integration_commit_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_root = tmp_path / "data"
            repo = tmp_path / "repo"
            base = _init_repo(repo, {"tests/test_a.py": "def test_a():\n    assert True\n"})
            commit = _commit_state(
                repo,
                {"tests/test_a.py": "def test_a():\n    assert True\n"},
                {"tests/test_a.py": "def test_a():\n    assert 1 == 1\n"},
            )
            reg.register_project(data_root, project_id="p-binding", control_root=str(repo))
            project_context.context_set(data_root, "p-binding", str(repo), "refs/heads/main")
            reg.add_task(
                data_root,
                project_id="p-binding",
                task_id="card-0",
                title="bound base task",
                assignee="worker-1",
                lane_id="default",
                mode="patch",
                priority="p1",
                objective="use integration commit",
                next_action="scan",
                exit_criteria=["ok"],
            )
            reg.update_task(data_root, project_id="p-binding", task_id="card-0", commit=commit)
            ledger_path = reg.project_data_dir(data_root, "p-binding") / "dispatch.json"
            ledger = reg._load_ledger(data_root, "p-binding")
            ledger.setdefault("execution_bindings", {})["card-0"] = {
                "integration_commit": base
            }
            reg.write_json_atomic(ledger_path, ledger)

            result = reg.scan_task_integrity(
                data_root, project_id="p-binding", task_id="card-0"
            )
            self.assertEqual(result["base"], base)
            self.assertEqual(result["status"], "clean")

    def test_size_caps_fail_safe_to_indeterminate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"tests/test_big.py": "def test_a():\n    assert 1 == 1\n"})
            big_body = "def test_a():\n" + ("    x = 1\n" * 200) + "    assert 1 == 1\n"
            commit = _commit_state(
                repo,
                {"tests/test_big.py": "def test_a():\n    assert 1 == 1\n"},
                {"tests/test_big.py": big_body},
            )
            policy = integrity_scan.ScanPolicy(max_diff_bytes=64, max_file_bytes=64)
            result = integrity_scan.scan_diff(repo, base, commit, policy=policy)
            self.assertEqual(result["status"], "indeterminate")
            self.assertTrue(result["truncated"])
            self.assertTrue(result["indeterminate_reasons"])

    def test_policy_modes_and_block_rejected(self) -> None:
        with self.assertRaises(ValueError):
            integrity_scan.normalize_policy({"mode": "block"})

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"tests/test_a.py": "def test_a():\n    assert True\n"})
            commit = _commit_state(repo, {"tests/test_a.py": "def test_a():\n    assert True\n"}, {})
            off_result = integrity_scan.scan_diff(
                repo, base, commit, policy=integrity_scan.ScanPolicy(mode="off")
            )
            self.assertEqual(off_result["status"], "off")
            self.assertEqual(off_result["findings"], [])

    def test_project_context_policy_and_cli_read_only_and_evidence_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_root = tmp_path / "data"
            repo = tmp_path / "repo"
            base = _init_repo(
                repo,
                {
                    "continuity-checks.toml": "version = 1\n",
                    "tests/test_demo.py": "def test_x():\n    assert 1 == 1\n",
                },
            )
            commit = _commit_state(
                repo,
                {
                    "continuity-checks.toml": "version = 1\n",
                    "tests/test_demo.py": "def test_x():\n    assert 1 == 1\n",
                },
                {
                    "continuity-checks.toml": "version = 1\n",
                    "tests/test_demo.py": "import pytest\n\n@pytest.mark.skip\ndef test_x():\n    assert 1 == 1\n",
                },
            )
            reg.register_project(
                data_root,
                project_id="demo-proj",
                control_root=str(repo),
            )
            project_context.context_set(
                data_root,
                "demo-proj",
                str(repo),
                "refs/heads/main",
                integrity_scan={"mode": "warn", "max_files": 50},
            )
            loaded_policy = integrity_scan.load_project_scan_policy(data_root, "demo-proj")
            self.assertEqual(loaded_policy.mode, "warn")
            self.assertEqual(loaded_policy.max_files, 50)

            reg.add_task(
                data_root,
                project_id="demo-proj",
                task_id="t-1",
                title="demo task",
                assignee="worker-1",
                lane_id="default",
                mode="patch",
                priority="p1",
                objective="test integrity scan",
                next_action="run scan",
                exit_criteria=["scan passes"],
            )
            reg.update_task(
                data_root,
                project_id="demo-proj",
                task_id="t-1",
                commit=commit,
            )

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(
                    [
                        "collaboration",
                        "integrity-scan",
                        "--data-root",
                        str(data_root),
                        "--project-id",
                        "demo-proj",
                        "--task-id",
                        "t-1",
                        "--base",
                        base,
                        "--commit",
                        commit,
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())

            text_buf = io.StringIO()
            with contextlib.redirect_stdout(text_buf):
                rc_text = cli.main(
                    [
                        "collaboration",
                        "integrity-scan",
                        "--data-root",
                        str(data_root),
                        "--project-id",
                        "demo-proj",
                        "--task-id",
                        "t-1",
                        "--base",
                        base,
                        "--commit",
                        commit,
                        "--format",
                        "text",
                    ]
                )
            self.assertEqual(rc_text, 0)
            self.assertIn("skip_xfail_only_marker_added", text_buf.getvalue())
            self.assertEqual(payload["status"], "warn")
            self.assertEqual(payload["warn_high_count"], 1)
            self.assertEqual(payload["findings"][0]["rule_id"], "skip_xfail_only_marker_added")

            # Verify read-only: task status is unchanged
            record = reg.load_task_record(data_root, project_id="demo-proj", task_id="t-1")
            self.assertIsNotNone(record)
            self.assertEqual(record["task"]["status"], "active")

            # Verify attaching finding refs to evidence_bundle
            details = dict(record["details"])
            refs = verification_gate.attach_integrity_scan_refs(details, payload)
            self.assertEqual(len(refs), 1)
            bundle = verification_gate.evidence_bundle(
                data_root, "demo-proj", record["task"], details
            )
            self.assertEqual(bundle["finding_refs"], refs)


if __name__ == "__main__":
    unittest.main()
