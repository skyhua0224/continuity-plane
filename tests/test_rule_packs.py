"""Packaged review rule packs: catalog, idempotent enable/disable, delivery."""

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from continuity_plane.collaboration_registry import add_task, register_project
from continuity_plane.collaboration_workflow import prompt
from continuity_plane.rule_packs import catalog, command, disable, enable
from continuity_plane.rules_delivery import put_rule
from continuity_plane.rules_governance import context


class RulePackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.root = self.base / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="demo", control_root=self.root)
        self.review = self.card("review-card", lane_id="review", mode="scout")
        self.worker = self.card("worker-card", lane_id="main", mode="patch")
        self.domain = self.card(
            "domain-card", lane_id="main", mode="patch", domains=["upstream-pr"]
        )

    def card(self, task_id, *, lane_id, mode, domains=None):
        return add_task(
            self.data,
            project_id="demo",
            task_id=task_id,
            lane_id=lane_id,
            mode=mode,
            priority="p1",
            title=task_id,
            objective="Test rule packs",
            next_action="Start",
            exit_criteria=["Done"],
            assignee="worker-a",
            body="Review the change",
            worktree=self.root,
            domains=domains,
        )

    def test_catalog_lists_the_packaged_pack(self):
        value = catalog(self.data, "demo")
        self.assertEqual([item["pack"] for item in value["items"]], ["humanize-code"])
        item = value["items"][0]
        self.assertEqual(item["version"], "1")
        self.assertEqual(item["audience"], "reviewer")
        self.assertEqual(item["rule_count"], 7)
        self.assertEqual(item["enabled_count"], 0)

    def test_enable_and_disable_are_idempotent(self):
        first = enable(
            self.data, project_id="demo", name="humanize-code", domains=["upstream-pr"]
        )
        self.assertEqual(first["changed"], 7)
        self.assertEqual(first["domains"], ["review", "upstream-pr"])
        second = enable(
            self.data, project_id="demo", name="humanize-code", domains=["upstream-pr"]
        )
        self.assertEqual(second["changed"], 0)
        self.assertEqual(
            [row["revision"] for row in first["rules"]],
            [row["revision"] for row in second["rules"]],
        )
        self.assertEqual(catalog(self.data, "demo")["items"][0]["enabled_count"], 7)
        disabled = disable(self.data, project_id="demo", name="humanize-code")
        self.assertEqual(disabled["changed"], 7)
        again = disable(self.data, project_id="demo", name="humanize-code")
        self.assertEqual(again["changed"], 0)
        self.assertEqual(catalog(self.data, "demo")["items"][0]["enabled_count"], 0)

    def test_reviewer_prompt_receives_the_pack_but_a_worker_does_not(self):
        enable(self.data, project_id="demo", name="humanize-code")
        reviewer = prompt(
            self.data,
            project_id="demo",
            task_id="review-card",
            assignee="worker-a",
            audience="reviewer",
        )
        self.assertIn("humanize-code-read-neighbours", reviewer["prompt"])
        self.assertIn("read the recent log", reviewer["prompt"])
        worker = prompt(
            self.data,
            project_id="demo",
            task_id="worker-card",
            assignee="worker-a",
            audience="worker",
        )
        self.assertNotIn("humanize-code-read-neighbours", worker["prompt"])

    def test_review_context_covers_domain_cards(self):
        enable(self.data, project_id="demo", name="humanize-code", domains=["upstream-pr"])
        value = context(
            self.data, project_id="demo", role="collaborator", task_id="domain-card"
        )
        self.assertIn("humanize-code-final-diff", value["included_ids"])
        worker = context(
            self.data, project_id="demo", role="worker", task_id="worker-card"
        )
        self.assertNotIn("humanize-code-final-diff", worker["included_ids"])

    def test_enable_refuses_to_overwrite_a_foreign_rule(self):
        put_rule(
            self.data,
            project_id="demo",
            rule_id="humanize-code-final-diff",
            text="A hand-written rule",
            audience="worker",
        )
        with self.assertRaisesRegex(ValueError, "not owned by pack"):
            enable(self.data, project_id="demo", name="humanize-code")

    def test_cli_actions_return_the_same_records(self):
        base = SimpleNamespace(
            data_root=self.data,
            project_id="demo",
            pack_action="list",
        )
        self.assertEqual(command(base)["count"], 1)
        base.pack_action = "enable"
        base.pack_name = "humanize-code"
        base.domain = None
        self.assertTrue(command(base)["enabled"])
        base.pack_action = "disable"
        self.assertFalse(command(base)["enabled"])


if __name__ == "__main__":
    unittest.main()
