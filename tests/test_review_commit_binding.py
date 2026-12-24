"""Reviews bind to the commit they judged (verification_gate VI-4)."""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import agent_tools, review_binding as rb, verification_gate as vg
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _ledger_path,
    _load_ledger,
    add_task,
    list_changes,
    list_tasks,
    register_project,
    update_task,
)
from continuity_plane.controller_lease import acquire
from continuity_plane.project_context import context_set

TOKEN = "review-test-token-0123456789"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


POLICY = """
[[checklist]]
id = "tmp-age-cleaning"
paths = ["**/*.sh"]
pattern = "/var/tmp"
check = "Long-lived files under /var/tmp are age-cleaned after 30 days"
source = "2026-11-29 dispatch scripts deleted"

[[checklist]]
id = "src-changes"
paths = ["src/**"]
check = "src changes need a unit test"

[[checklist]]
id = "py-files"
paths = ["**/*.py"]
check = "Python changes pass ruff"

[[checklist]]
id = "tmp-anywhere"
pattern = "/var/tmp"
check = "Anything under /var/tmp is age-cleaned"

[[checklist]]
id = "workflows"
paths = [".github/workflows/**"]
check = "CI workflow changes need the controller"
"""


class ReviewCase(unittest.TestCase):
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
        for key in (
            "CONTINUITY_TASK_ID",
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_ASSIGNEE",
            "CONTINUITY_ROLE",
            "CONTINUITY_CONTROLLER",
            "CONTINUITY_CONTROLLER_TOKEN",
        ):
            os.environ.pop(key, None)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("print('v1')\n")
        (self.root / vg.POLICY_FILE).write_text(POLICY)
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "base")
        self.base = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "-b", "feat")
        self.commit = self.change("feat work")
        register_project(self.data, project_id="sample", control_root=self.root)
        acquire(self.data, "sample", owner="ctl", token=TOKEN, ttl_seconds=3600)
        add_task(self.data, project_id="sample", task_id="card", lane_id="lane", mode="patch",
                 priority="p1", title="Fix parser", objective="Fix", next_action="Run",
                 exit_criteria=["PASS"], assignee="worker", body="Fix the parser")
        update_task(self.data, project_id="sample", task_id="card", branch="feat",
                    commit=self.commit, actor="worker")

    def change(self, message):
        """One more commit on feat: a shell script and a src change under /var/tmp."""
        (self.root / "scripts").mkdir(exist_ok=True)
        (self.root / "scripts" / "run.sh").write_text(
            f"#!/bin/sh\n# {message}\nrm -rf /var/tmp/old\n", encoding="utf-8"
        )
        (self.root / "src" / "app.py").write_text(f"print('v2')  # {message} /var/tmp/cache\n")
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "notes.md").write_text("notes\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", message)
        return git(self.root, "rev-parse", "HEAD")

    # -- helpers -------------------------------------------------------------

    def request(self, task_id="card", **extra):
        return agent_tools.handle(
            "continuity_review_request",
            {"project_id": "sample", "task_id": task_id, "brief": "Check the parser edge cases",
             "reviewer": "rev", **extra},
        )

    @contextlib.contextmanager
    def reviewer(self):
        # report_final inspects the checkout it runs in; run it in the authority
        # repository so nothing is fetched back from the test runner's checkout.
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, {"CONTINUITY_ASSIGNEE": "rev", "CONTINUITY_ROLE": "worker"}):
                yield
        finally:
            os.chdir(previous)

    def file_review(self, review_id, summary, **extra):
        with self.reviewer():
            return agent_tools.handle(
                "continuity_report_final",
                {"project_id": "sample", "task_id": review_id, "summary": summary, "notify": "", **extra},
            )

    def card(self, task_id):
        return rb.card(self.data, "sample", task_id)

    def details(self, task_id="card"):
        return self.card(task_id)["details"]

    def show(self, task_id="card"):
        return agent_tools.handle("continuity_task_show", {"project_id": "sample", "task_id": task_id})

    def events(self, name):
        changes = list_changes(self.data, project_id="sample", max_results=500)["changes"]
        return [c for c in changes if c.get("event") == name]

    def review_cards(self):
        return [t for t in list_tasks(self.data, project_id="sample") if t["lane_id"] == "review"]

    def mode(self, value):
        context_set(self.data, "sample", str(self.root), verification_gate=value,
                    controller="ctl", controller_token=TOKEN)

    def put(self, **fields):
        ledger = _load_ledger(self.data, "sample")
        ledger["task_details"]["card"].update(fields)
        _atomic_write(_ledger_path(self.data, "sample"), ledger)

    def observed(self):
        return {"commit": self.commit, "actor": "dispatcher",
                "authority": vg.DISPATCHER_AUTHORITY,
                "checks": [{"name": "unit", "command": "python -m unittest", "result": "ok",
                            "status": "pass", "required": True}]}

    def attempt_completion(self):
        return update_task(self.data, project_id="sample", task_id="card", status="completed",
                           actor="ctl", controller_token=TOKEN)

    def reopen(self):
        update_task(self.data, project_id="sample", task_id="card", status="ready-for-review", actor="ctl")


class ChecklistTest(unittest.TestCase):
    def items(self, text=POLICY):
        policy, errors = vg.parse_policy(text)
        self.assertEqual(errors, [])
        return policy["checklist"]

    def test_items_trigger_on_paths_pattern_or_both_most_specific_first(self):
        items = self.items()
        files = ["src/app.py", "scripts/run.sh", "docs/notes.md"]
        added = ["print('v2')  # /var/tmp/cache", "rm -rf /var/tmp/old", "notes"]
        matched = rb.checklist_matches(items, files, added)
        # both triggers first, then path items in policy order, then pattern-only
        self.assertEqual(
            [item["id"] for item in matched], ["tmp-age-cleaning", "src-changes", "py-files", "tmp-anywhere"]
        )

    def test_paths_only_needs_a_changed_file_and_pattern_only_an_added_line(self):
        items = self.items()
        self.assertEqual([i["id"] for i in rb.checklist_matches(items, ["src/app.py"], [])],
                         ["src-changes", "py-files"])
        self.assertEqual([i["id"] for i in rb.checklist_matches(items, [".github/workflows/ci.yml"], [])],
                         ["workflows"])
        self.assertEqual([i["id"] for i in rb.checklist_matches(items, [], ["x = '/var/tmp'"])],
                         ["tmp-anywhere"])

    def test_an_item_with_both_triggers_needs_both(self):
        items = self.items()
        self.assertEqual(rb.checklist_matches(items, ["scripts/run.sh"], ["echo clean"]), [])
        self.assertEqual([i["id"] for i in rb.checklist_matches(items, ["src/app.py"], ["/var/tmp"])],
                         ["src-changes", "py-files", "tmp-anywhere"])
        self.assertEqual([i["id"] for i in rb.checklist_matches(items, ["scripts/run.sh"], ["/var/tmp"])],
                         ["tmp-age-cleaning", "tmp-anywhere"])

    def test_only_ten_items_are_attached_and_the_rest_are_counted(self):
        policy = "".join(
            f'\n[[checklist]]\nid = "item-{n}"\npaths = ["src/**"]\ncheck = "check {n}"\n'
            for n in range(13)
        )
        self.assertEqual(len(rb.checklist_matches(self.items(policy), ["src/app.py"], [])), 13)
        with tempfile.TemporaryDirectory() as tmp:
            data, root = Path(tmp) / "data", Path(tmp) / "repo"
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            git(root, "config", "user.email", "t@example.test")
            git(root, "config", "user.name", "t")
            (root / vg.POLICY_FILE).write_text(policy)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("a = 1\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "base")
            git(root, "checkout", "-q", "-b", "feat")
            (root / "src" / "a.py").write_text("a = 2\n")
            git(root, "commit", "-qam", "work")
            commit = git(root, "rev-parse", "HEAD")
            register_project(data, project_id="many", control_root=root)
            binding = rb.prepare_review(data, "many", "card", commit)
        self.assertEqual(len(binding["checklist"]), rb.MAX_CHECKLIST_ITEMS)
        self.assertEqual(binding["checklist_matched"], 13)
        body = rb.body_for(binding, "brief")
        self.assertIn("13 of 13 checklist items", body)
        self.assertIn("3 more matched and are not listed", body)
        self.assertNotIn("**item-12**", body)


class VerdictParsingTest(unittest.TestCase):
    def test_the_first_content_line_states_the_verdict(self):
        for text, expected in (
            ("Verdict: accept", "accept"),
            ("Verdict: ACCEPT. No blocking findings.", "accept"),
            ("Verdict: changes-needed", "changes-needed"),
            ("Verdict: changes needed", "changes-needed"),
            ("## Verdict: accept\nFine.", "accept"),
            ("**Verdict:** changes-needed\n", "changes-needed"),
            ("Verdict：accept", "accept"),
            ("# Report: review-card-1202\n\nVerdict: accept\nDetails", "accept"),
            ("Verdict: accept with comments\n", "accept"),
            ("## Summary\nFine.\n## Verdict: changes-needed", "changes-needed"),
        ):
            with self.subTest(text=text):
                self.assertEqual(rb.parse_verdict(text), expected)

    def test_anything_else_is_no_verdict(self):
        for text in ("", "Looks good overall.", "# Report: x\nRead the diff; the test is missing."):
            with self.subTest(text=text):
                self.assertIsNone(rb.parse_verdict(text))

    def test_without_a_verdict_line_the_reconcile_convention_applies(self):
        # reconcile reads a completed review as an accept unless it asks for changes.
        self.assertEqual(rb.parse_verdict("ACCEPT"), "accept")
        self.assertEqual(rb.parse_verdict("Changes needed; do not accept before the parser fix."),
                         "changes-needed")
        self.assertEqual(rb.parse_verdict("Verdict: changes-needed\nThe earlier round did accept the design."),
                         "changes-needed")
        self.assertEqual(rb.parse_verdict("Verdict: accept\nTwo nits, no changes needed."), "accept")


class ReviewBindingTest(ReviewCase):
    def test_review_request_records_subject_commit_diff_base_and_checklist(self):
        result = self.request()
        review_id = result["review_task_id"]
        self.assertEqual(result["diff_base"], self.base)
        self.assertEqual(result["subject_commit"], self.commit)
        self.assertEqual([c["id"] for c in result["checklist"]],
                         ["tmp-age-cleaning", "src-changes", "py-files", "tmp-anywhere"])
        self.assertEqual(result["checklist_more"], 0)
        self.assertEqual(result["checklist"][0]["source"], "2026-11-29 dispatch scripts deleted")
        card = self.card(review_id)
        self.assertEqual(card["task"]["status"], "active")
        self.assertEqual(card["task"]["assignee"], "rev")
        self.assertEqual(card["details"]["subject_task"], "card")
        self.assertEqual(card["details"]["subject_commit"], self.commit)
        self.assertEqual(card["details"]["diff_base"], self.base)
        body = card["details"]["body"]
        self.assertIn("Check the parser edge cases", body)
        self.assertIn(f"subject_commit: `{self.commit}`", body)
        self.assertIn(f"diff_base: `{self.base}`", body)
        self.assertIn("scripts/run.sh", body)  # git diff --stat base..commit
        self.assertIn("**tmp-age-cleaning** — Long-lived files under /var/tmp", body)
        self.assertIn("4 of 5 checklist items", body)
        self.assertIn("`Verdict: accept`", card["task"]["exit_criteria"][0])

    def test_a_requested_review_carries_the_review_instruction_once(self):
        from continuity_plane.collaboration_workflow import prompt

        review_id = self.request()["review_task_id"]
        self.assertEqual(self.card(review_id)["task"]["mode"], "scout")
        for audience in ("worker", "reviewer"):
            text = prompt(self.data, project_id="sample", task_id=review_id, audience=audience)["prompt"]
            self.assertEqual(text.count("Independent repository review"), 1, audience)

    def test_verdict_written_back_to_the_subject_card_and_journaled(self):
        review_id = self.request()["review_task_id"]
        result = self.file_review(review_id, "Verdict: changes-needed\n- src/app.py: off-by-one")
        self.assertEqual(result["card"]["review_verdict"]["verdict"], "changes-needed")
        record = self.details()["reviews"][0]
        self.assertEqual(record["review_task_id"], review_id)
        self.assertEqual(record["subject_commit"], self.commit)
        self.assertEqual(record["verdict"], "changes-needed")
        self.assertEqual(record["reviewer"], "rev")
        self.assertTrue(record["at"])
        self.assertEqual(self.details(review_id)["verdict"], record)
        recorded = self.events("task.review-recorded")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["task_id"], "card")
        self.assertEqual(recorded[0]["review_task_id"], review_id)
        self.assertEqual(recorded[0]["verdict"], "changes-needed")
        self.assertEqual(recorded[0]["reviewer"], "rev")

        # The CLI path (task update --report-file) records the same way.
        second = self.request(force_new=True)["review_task_id"]
        update_task(self.data, project_id="sample", task_id=second, status="ready-for-review",
                    actor="rev", report={"text": "Verdict: accept\n\nFine.", "bytes": 22, "sha256": "0" * 64})
        self.assertEqual([r["verdict"] for r in self.details()["reviews"]], ["changes-needed", "accept"])
        self.assertEqual(len(self.events("task.review-recorded")), 2)

    def test_a_report_without_a_verdict_is_kept_and_counts_as_a_gap(self):
        review_id = self.request()["review_task_id"]
        self.file_review(review_id, "Looks good overall.\n")
        self.assertEqual(self.details()["reviews"][-1]["verdict"], "unstated")
        self.assertIn("report", self.details(review_id))
        from continuity_plane.verification_gate import completion_gaps

        gaps = completion_gaps({"commit": self.commit}, self.details())
        self.assertTrue(any("states no verdict" in gap for gap in gaps), gaps)
        # A blocked review has no verdict to record.
        blocked = self.request(force_new=True)["review_task_id"]
        self.file_review(blocked, "Could not review: the commit is missing.", status="blocked")
        self.assertEqual(len(self.details()["reviews"]), 1)

    def test_review_goes_stale_after_a_new_commit(self):
        review_id = self.request()["review_task_id"]
        self.file_review(review_id, "Verdict: accept\n\nFine.")
        self.assertEqual(self.show()["review"]["state"], "accept")
        self.assertFalse(self.show()["review"]["stale"])
        self.commit = self.change("follow-up")
        update_task(self.data, project_id="sample", task_id="card", commit=self.commit, actor="worker")
        shown = self.show()
        self.assertTrue(shown["review"]["stale"])
        self.assertEqual(shown["review"]["state"], "stale")
        self.assertNotEqual(shown["review"]["subject_commit"], self.commit)
        brief = agent_tools.result(
            "continuity_task_show", {"project_id": "sample", "task_id": "card"}
        )["content"][0]["text"]
        self.assertIn("review stale", brief)
        # The review card itself says the reviewed card moved on.
        self.assertTrue(self.show(review_id)["review"]["stale"])

    def test_enforce_refuses_stale_and_changes_needed_and_passes_on_a_fresh_accept(self):
        self.mode("enforce")
        self.put(verification_records=[self.observed()])
        first = self.request()["review_task_id"]
        self.file_review(first, "Verdict: accept\n\nFine.")
        self.attempt_completion()
        self.assertEqual(self.details()["completion_gate"]["outcome"], "clean")

        self.commit = self.change("follow-up")
        update_task(self.data, project_id="sample", task_id="card", commit=self.commit, actor="worker")
        self.put(verification_records=[self.observed()])
        self.reopen()
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.attempt_completion()
        self.assertIn("last review covers", str(caught.exception))

        second = self.request()["review_task_id"]
        self.file_review(second, "Verdict: changes-needed\n- fix the boundary")
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.attempt_completion()
        self.assertIn("asked for changes", str(caught.exception))

        third = self.request(force_new=True)["review_task_id"]
        self.file_review(third, "Verdict: accept\n\nFine.")
        self.attempt_completion()
        self.assertEqual(self.details()["completion_gate"]["outcome"], "clean")

    def test_a_second_request_for_the_same_commit_returns_the_existing_review(self):
        first = self.request()
        again = self.request()
        self.assertTrue(again["existing"])
        self.assertFalse(again["recorded"])
        self.assertEqual(again["review_task_id"], first["review_task_id"])
        self.assertEqual(len(self.review_cards()), 1)
        self.file_review(first["review_task_id"], "Verdict: accept\n\nFine.")
        recorded = self.request()
        self.assertTrue(recorded["existing"])
        self.assertTrue(recorded["recorded"])
        self.assertEqual(recorded["verdict"], "accept")
        self.assertEqual(len(self.review_cards()), 1)
        forced = self.request(force_new=True)
        self.assertFalse(forced.get("existing"))
        self.assertNotEqual(forced["review_task_id"], first["review_task_id"])
        self.assertEqual(len(self.review_cards()), 2)

    def test_a_card_without_a_commit_gets_an_unbound_review(self):
        add_task(self.data, project_id="sample", task_id="research", lane_id="lane", mode="scout",
                 priority="p2", title="Research", objective="Read", next_action="Read",
                 exit_criteria=["Notes"], assignee="worker", body="Read the docs")
        allowed = self.request("research")
        card = self.card(allowed["review_task_id"])
        self.assertIsNone(card["details"]["subject_commit"])
        self.assertIsNone(card["details"]["diff_base"])
        self.assertIn("no commit", card["details"]["body"])
        self.file_review(allowed["review_task_id"], "Verdict: accept\n\nNotes are fine.")
        self.assertIsNone(self.details("research")["reviews"][0]["subject_commit"])
        update_task(self.data, project_id="sample", task_id="research", commit=self.commit, actor="worker")
        self.assertTrue(self.show("research")["review"]["stale"])

    def test_a_commit_missing_from_the_authority_repository_binds_without_a_diff(self):
        clone = self.tmp / "clone"
        # A clone has its own object store, so its commit is unknown to the authority repository.
        git(self.tmp, "clone", "-q", str(self.root), str(clone))
        git(clone, "config", "user.email", "t@example.test")
        git(clone, "config", "user.name", "t")
        (clone / "src" / "app.py").write_text("print('side')\n")
        git(clone, "commit", "-qam", "side work")
        unknown = git(clone, "rev-parse", "HEAD")
        update_task(self.data, project_id="sample", task_id="card", commit=unknown, actor="worker")
        result = self.request()
        self.assertIsNone(result["diff_base"])
        self.assertEqual(result["checklist"], [])
        self.assertIn("not in the authority repository", result["note"])
        self.assertEqual(self.card(result["review_task_id"])["details"]["subject_commit"], unknown)

    def test_reviews_keep_the_last_sixteen(self):
        ledger = _load_ledger(self.data, "sample")
        review_task = {"assignee": "rev"}
        for n in range(17):
            details = {"subject_task": "card", "subject_commit": self.commit}
            rb.record_verdict(ledger, f"review-{n}", review_task, details,
                              text="Verdict: accept", status="ready-for-review", actor="rev")
        reviews = ledger["task_details"]["card"]["reviews"]
        self.assertEqual(len(reviews), 16)
        self.assertEqual(reviews[0]["review_task_id"], "review-1")
        self.assertEqual(reviews[-1]["review_task_id"], "review-16")

    def test_the_tool_schema_exposes_the_new_switches(self):
        schema = next(t for t in agent_tools.definitions() if t["name"] == "continuity_review_request")
        properties = schema["inputSchema"]["properties"]
        for name in ("allow_no_commit", "force_new"):
            self.assertEqual(properties[name], {"type": "boolean", "default": False})
        self.assertIn("force_new", schema["description"])


if __name__ == "__main__":
    unittest.main()
