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
        self.assertEqual([item["pack"] for item in value["items"]], ["humanize-code", "writing"])
        item = value["items"][0]
        self.assertEqual(item["version"], "1")
        self.assertEqual(item["audience"], "reviewer")
        self.assertEqual(item["rule_count"], 7)
        self.assertEqual(item["enabled_count"], 0)
        writing = value["items"][1]
        self.assertEqual(writing["audience"], "worker")
        self.assertEqual(writing["rule_count"], 2)
        self.assertEqual(writing["enabled_count"], 0)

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

    def test_writing_pack_attachment_is_delivered_and_disabled(self):
        enabled = enable(self.data, project_id="demo", name="writing")
        self.assertEqual(enabled["changed"], 2)
        result = prompt(self.data, project_id="demo", task_id="worker-card", assignee="worker-a")
        self.assertIn("writing-reader-first", result["prompt"])
        self.assertIn("writing-interface-copy", result["prompt"])
        self.assertIn("policy_attachments", result["prompt"])
        from continuity_plane.rules_delivery import attachment
        from continuity_plane.rules_governance import context
        delivered = context(self.data, project_id="demo", role="worker", task_id="worker-card")
        self.assertEqual(
            delivered["included_ids"], ["writing-interface-copy", "writing-reader-first"]
        )
        # Each rule is metered on its own line and the pair stays well below
        # the worker rule budget.
        self.assertEqual(len(delivered["always_text"].splitlines()), 2)
        self.assertLessEqual(delivered["always_bytes"], 1024)
        self.assertFalse(delivered["over_budget"])
        attached = [row for row in delivered["included_rules"] if row.get("attachment")]
        self.assertEqual([row["rule_id"] for row in attached], ["writing-reader-first"])
        metadata = attached[0]["attachment"]
        self.assertIn("Source:", attachment(self.data, project_id="demo", sha256=metadata["sha256"])["text"])
        self.assertEqual(disable(self.data, project_id="demo", name="writing")["changed"], 2)

    def test_copy_domain_adds_options_and_project_vocabulary_is_carried(self):
        from continuity_plane.vocabulary_memory import add_entity
        self.card("copy-card", lane_id="main", mode="patch", domains=["copy"])
        add_entity(
            self.data, project_id="demo", entity_id="save-label", aliases=["Review"],
            statement="Review the change using Save changes", scope="project", source="copy-options", confidence="confirmed",
        )
        result = prompt(self.data, project_id="demo", task_id="copy-card", assignee="worker-a")
        self.assertIn("copy-options.<lang>.md", result["prompt"])
        self.assertIn("concise, friendly, and precise", result["prompt"])
        self.assertIn("--confidence confirmed", result["prompt"])
        self.assertIn("Review the change using Save changes", result["prompt"])
        ordinary = prompt(self.data, project_id="demo", task_id="worker-card", assignee="worker-a")
        self.assertNotIn("copy-options.<lang>.md", ordinary["prompt"])

    def test_projects_without_the_writing_pack_are_unchanged(self):
        result = prompt(self.data, project_id="demo", task_id="worker-card", assignee="worker-a")
        self.assertNotIn("writing-reader-first", result["prompt"])
        self.assertNotIn("writing-interface-copy", result["prompt"])
        self.assertNotIn("copy_options", result["prompt"])
        self.assertEqual(catalog(self.data, "demo")["items"][1]["enabled_count"], 0)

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
        self.assertEqual(command(base)["count"], 2)
        base.pack_action = "enable"
        base.pack_name = "humanize-code"
        base.domain = None
        self.assertTrue(command(base)["enabled"])
        base.pack_action = "disable"
        self.assertFalse(command(base)["enabled"])


if __name__ == "__main__":
    unittest.main()
