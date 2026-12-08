"""Rule metadata, scoped delivery and lint coverage."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.collaboration_registry import add_task, register_project
from continuity_plane.collaboration_workflow import prompt
from continuity_plane.rules_delivery import put_rule
from continuity_plane.rules_governance import context, lint


class RulesGovernanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.root = self.base / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="demo", control_root=self.root)

    def card(self, task_id="task", domains=None):
        return add_task(
            self.data,
            project_id="demo",
            task_id=task_id,
            lane_id="fallback-lane",
            mode="patch",
            priority="p1",
            title="Task",
            objective="Test rule context",
            next_action="Run tests",
            exit_criteria=["tests pass"],
            worktree=self.root,
            body="Use the scoped rules",
            domains=domains,
        )

    def test_metadata_is_stored_and_validated(self):
        row = put_rule(
            self.data,
            project_id="demo",
            rule_id="domain-rule",
            text="Use the parser domain",
            rule_class="domain",
            domains=["parser"],
            kind="judgement",
            source="review",
            evidence_at="2026-12-01",
        )
        self.assertEqual(row["domains"], ["parser"])
        history = self.data.joinpath("projects", "demo", "rule-history", "domain-rule", "1.json")
        self.assertEqual(json.loads(history.read_text(encoding="utf-8"))["class"], "domain")
        with self.assertRaises(ValueError):
            put_rule(
                self.data,
                project_id="demo",
                rule_id="bad",
                text="bad",
                rule_class="domain",
            )

    def test_enforced_rule_requires_registry_and_is_not_injected(self):
        with mock.patch("continuity_plane.rules_governance.check_registry", return_value={}):
            with self.assertRaisesRegex(ValueError, "integration check registry"):
                put_rule(
                    self.data,
                    project_id="demo",
                    rule_id="enforced",
                    text="The check catches this",
                    kind="enforced",
                    enforced_by="check-id",
                )
        with mock.patch(
            "continuity_plane.rules_governance.check_registry",
            return_value={"check-id": {"id": "check-id"}},
        ):
            put_rule(
                self.data,
                project_id="demo",
                rule_id="enforced",
                text="The check catches this",
                kind="enforced",
                enforced_by="check-id",
            )
            value = context(self.data, project_id="demo", role="worker")
        self.assertNotIn("enforced", value["included_ids"])
        self.assertEqual(value["cut_ids"][0]["reason"], "enforced by check")

    def test_context_selects_domains_and_reports_budget_cuts(self):
        put_rule(self.data, project_id="demo", rule_id="always", text="Always", rule_class="always")
        put_rule(
            self.data,
            project_id="demo",
            rule_id="parser",
            text="Parser only",
            rule_class="domain",
            domains=["parser"],
        )
        put_rule(
            self.data,
            project_id="demo",
            rule_id="other",
            text="Other only",
            rule_class="domain",
            domains=["other"],
        )
        self.card(domains=["parser"])
        value = context(self.data, project_id="demo", role="worker", task_id="task", budget=128)
        self.assertEqual(value["included_ids"], ["always", "parser"])
        self.assertTrue(any(item["rule_id"] == "other" and item["reason"] == "domain not matched" for item in value["cut_ids"]))
        self.assertLessEqual(value["bytes"], 128)

    def test_over_budget_rules_are_delivered_and_flagged(self):
        for index in range(6):
            put_rule(self.data, project_id="demo", rule_id=f"rule-{index}",
                     text=f"Rule number {index} " + "x" * 40, rule_class="always")
        value = context(self.data, project_id="demo", role="worker", budget=128)
        self.assertEqual(len(value["included_ids"]), 6, "no rule is dropped by id order")
        self.assertTrue(value["over_budget"])
        self.assertFalse(any(item["reason"] == "over budget" for item in value["cut_ids"]))

    def test_lint_reads_only_files_that_could_copy_rules(self):
        from unittest import mock

        from continuity_plane import rules_governance

        import subprocess

        for name, text in (("AGENTS.md", "agents\n"), ("src/big.py", "x = 1\n")):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "."],
                     ["-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        (self.root / "CLAUDE.md").write_text("Use the board.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.email=t@example.test", "-c",
                        "user.name=t", "commit", "-qm", "y"], check=True, capture_output=True)
        with mock.patch.object(rules_governance, "_batch_read", wraps=rules_governance._batch_read) as reader:
            lint(self.data, project_id="demo")
        self.assertEqual(reader.call_args.args[2], ["AGENTS.md", "CLAUDE.md"])
        self.assertEqual(
            set(rules_governance._batch_read(self.root, "HEAD", ["AGENTS.md", "CLAUDE.md"]).values()),
            {"agents\n", "Use the board.\n"},
        )

    def test_controller_start_points_to_the_rules_instead_of_inlining_them(self):
        from continuity_plane.controller_session import start

        for index in range(60):
            put_rule(self.data, project_id="demo", rule_id=f"rule-{index:02}",
                     text=f"Controller rule {index} " + "y" * 300, rule_class="always")
        started = start(self.root, self.data, "demo", "controller", budget=4096, refresh_native=False)
        self.assertTrue(started["complete"], started)
        self.assertEqual(started["rules_context"]["rules"], 60)
        self.assertTrue(started["rules_context"]["over_budget"])
        self.assertIn("rules context", started["rules_context"]["next"])
        self.assertNotIn("Controller rule 0", json.dumps(started))

    def test_prompt_uses_the_single_context_selector(self):
        put_rule(self.data, project_id="demo", rule_id="always", text="Always", rule_class="always")
        put_rule(
            self.data,
            project_id="demo",
            rule_id="parser",
            text="Parser only",
            rule_class="domain",
            domains=["parser"],
        )
        self.card(domains=["parser"])
        value = prompt(self.data, project_id="demo", task_id="task")
        self.assertIn("always: Always", value["prompt"])
        self.assertIn("Domain rules", value["prompt"])
        self.assertIn("parser: Parser only", value["prompt"])

    def test_lint_reports_metadata_normative_and_dead_reference_findings(self):
        path = self.data / "projects" / "demo" / "rules.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                [
                    {"rule_id": "legacy", "text": "must use `missing/path.py`", "audience": "all", "status": "active", "revision": 1},
                    {"rule_id": "copy", "text": "same", "audience": "all", "status": "active", "revision": 1},
                    {"rule_id": "copy2", "text": "same", "audience": "all", "status": "active", "revision": 1},
                ]
            ),
            encoding="utf-8",
        )
        value = lint(self.data, project_id="demo")
        codes = {item["code"] for item in value["findings"]}
        self.assertIn("missing-class", codes)
        self.assertIn("normative-without-check", codes)
        self.assertIn("dead-reference", codes)
        self.assertIn("duplicate", codes)


    def write_rules(self):
        path = self.data / "projects" / "demo" / "rules.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"rule_id": "copy", "text": "same", "audience": "all", "status": "active", "revision": 1, "class": "always", "kind": "judgement"},
            {"rule_id": "copy2", "text": "same", "audience": "all", "status": "active", "revision": 1, "class": "always", "kind": "judgement"},
            {"rule_id": "legacy", "text": "must use `missing/path.py`", "audience": "all", "status": "active", "revision": 1},
        ]
        path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        return path

    def lint_cli(self, *args):
        import contextlib
        import io

        from continuity_plane.cli import main

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["rules", "lint", "--project-id", "demo", "--data-root", str(self.data), "--root", str(self.root), *args])
        return code, output.getvalue()

    def test_lint_text_is_default_with_location_reason_and_summary(self):
        path = self.write_rules()
        code, text = self.lint_cli()
        self.assertEqual(code, 1, "errors keep the failing exit code")
        lines = text.splitlines()
        duplicate = next(line for line in lines if "[duplicate]" in line)
        self.assertEqual(
            duplicate,
            f"{path}:11: warning [duplicate] rule copy2: duplicates active rule copy; fix: retire one copy; "
            "why: two copies drift apart and both cost tokens",
        )
        dead = next(line for line in lines if "[dead-reference]" in line)
        self.assertTrue(dead.startswith(f"{path}:20: error [dead-reference] rule legacy: "), dead)
        self.assertIn("; why: agents are sent to a path that does not exist", dead)
        value = lint(self.data, project_id="demo")
        self.assertEqual(lines[-1], f"{value['errors']} errors, {value['warnings']} warnings")
        self.assertEqual(len(lines), len(value["findings"]) + 1)
        code, raw = self.lint_cli("--format", "json")
        self.assertEqual(code, 1)
        finding = next(item for item in json.loads(raw)["findings"] if item["code"] == "duplicate")
        self.assertEqual((finding["path"], finding["line"]), (str(path), 11))

    def test_clean_lint_prints_only_the_summary_and_mcp_stays_json(self):
        from continuity_plane.planning_api import handle_tool

        put_rule(self.data, project_id="demo", rule_id="plain", text="Prefer small diffs", rule_class="always", kind="judgement")
        code, text = self.lint_cli()
        self.assertEqual((code, text), (0, "0 errors, 0 warnings\n"))
        call = {"action": "rules.lint", "project_id": "demo", "root": str(self.root), "data_root": str(self.data), "parameters": {}}
        result = handle_tool("continuity_plan", {**call, "format": "json"})
        self.assertTrue(json.loads(result["content"][0]["text"])["clean"])
        brief = handle_tool("continuity_plan", call)
        self.assertEqual(brief["content"][0]["text"], "0 errors, 0 warnings")

    def test_project_wide_findings_point_at_rules_json_or_the_copy(self):
        import subprocess

        path = self.data / "projects" / "demo" / "rules.json"
        texts = ["Keep commits small", "Write tests first", "Explain every flag"]
        for index, text in enumerate(texts):
            put_rule(self.data, project_id="demo", rule_id=f"rule-{index}", text=text, rule_class="always", kind="judgement")
        (self.root / "AGENTS.md").write_text("# Agents\n\n" + "\n".join(texts) + "\n", encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "."],
                     ["-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        with mock.patch("continuity_plane.rules_governance.ROLE_BUDGETS", {"worker": 64}):
            value = lint(self.data, project_id="demo")
        from continuity_plane.rules_governance import format_lint

        lines = format_lint(value).splitlines()
        copy = next(line for line in lines if "[generated-copy]" in line)
        self.assertTrue(copy.startswith(f"{self.root / 'AGENTS.md'}:3: error [generated-copy] project: "), copy)
        budget = next(line for line in lines if "[always-budget]" in line)
        self.assertTrue(budget.startswith(f"{path}:1: warning [always-budget] always-on set: "), budget)


if __name__ == "__main__":
    unittest.main()
