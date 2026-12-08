"""Controller start packet: handoff age, stale-state summary and wake routing."""

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from continuity_plane import controller_session
from continuity_plane.collaboration_registry import add_task, register_project
from continuity_plane.planning_api import render
from continuity_plane.project_context import _atomic_write, _load, _path, handoff

_GIT_ID = ["-c", "user.email=t@example.test", "-c", "user.name=t"]


class ControllerStartFreshnessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.data = base / "data"
        self.root = base / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)
        self.git("init", "-q", "-b", "main")
        handoff(self.root, self.data, "sample", plan="Ship the parser", next_action="Run tests")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def commit(self, count):
        for index in range(count):
            (self.root / "file.txt").write_text(str(index), encoding="utf-8")
            self.git("add", ".")
            self.git(*_GIT_ID, "commit", "-qm", f"change number {index}")

    def edit_doc(self, **fields):
        path = _path(self.data, "sample")
        document = _load(path)
        for key, value in fields.items():
            if key == "handoff_updated_at":
                document["handoff"]["updated_at"] = value
            else:
                document[key] = value
        _atomic_write(path, document)

    def backdate(self, days=35):
        self.edit_doc(
            handoff_updated_at=(datetime.now(UTC) - timedelta(days=days)).isoformat(),
            integration={"root": str(self.root), "ref": "refs/heads/main"},
        )

    def card(self):
        add_task(
            self.data,
            project_id="sample",
            task_id="card",
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Card",
            objective="Changed after the handoff",
            next_action="Work",
            exit_criteria=["done"],
            worktree=self.root,
        )

    def start(self, budget=8192):
        return controller_session.start(
            self.root, self.data, "sample", "alice", budget=budget, refresh_native=False
        )

    def test_fresh_handoff_reports_age_without_warning(self):
        packet = self.start()
        self.assertTrue(packet["complete"])
        self.assertLess(packet["handoff_age_days"], 1)
        self.assertNotIn("handoff_stale", packet)

    def test_stale_handoff_lists_commits_and_changed_cards(self):
        self.backdate()
        self.commit(10)
        self.card()
        packet = self.start()
        self.assertTrue(packet["complete"], packet)
        self.assertGreaterEqual(packet["handoff_age_days"], 34)
        stale = packet["handoff_stale"]
        self.assertEqual(stale["commits_since"], 10)
        self.assertEqual(stale["cards_changed_since"], 1)
        self.assertEqual(len(stale["commit_subjects"]), 8)
        self.assertIn("change number 9", stale["commit_subjects"][0])
        self.assertEqual(stale["commit_subjects_omitted"], 2)
        self.assertIn("35 days old", stale["warning"])
        self.assertIn("10 commits on refs/heads/main", stale["warning"])
        brief = render(packet, format="brief", max_output_bytes=4096)
        self.assertIn("STALE HANDOFF | handoff is 35 days old", brief)
        self.assertIn("  commit ", brief)
        self.assertLessEqual(len(brief.encode()), 4096)

    def test_missing_wake_target_names_the_setup_command(self):
        packet = self.start()
        wake = packet["wake_relay"]
        self.assertFalse(wake["configured"])
        self.assertIn("will not be pushed to this session", wake["warning"])
        self.assertIn("continuity controller wake-relay setup --project-id sample", wake["warning"])
        self.assertIn("wake-target set --project-id sample", wake["set_target_command"])
        self.assertIn("NO WAKE TARGET | ", render(packet, format="brief", max_output_bytes=4096))
        self.edit_doc(controller_wake_target={"type": "t3-thread", "thread": "thread-1"})
        self.assertNotIn("wake_relay", self.start())

    def test_optional_facts_are_dropped_before_the_packet_fails(self):
        self.backdate()
        self.commit(10)
        full = self.start(budget=131072)
        optional = ("handoff_age_days", "handoff_stale", "wake_relay")
        required = {k: v for k, v in full.items() if k not in optional}
        size = len(json.dumps(required, ensure_ascii=False, sort_keys=True).encode())
        tight = self.start(budget=size + 128 + 40)
        self.assertTrue(tight["complete"], tight)
        self.assertNotIn("handoff_stale", tight)
        self.assertNotIn("wake_relay", tight)
        headline = {**full, "handoff_stale": {**full["handoff_stale"], "commit_subjects": []}}
        headline.pop("commit_subjects_omitted", None)
        size = len(json.dumps(headline, ensure_ascii=False, sort_keys=True).encode())
        partial = self.start(budget=size + 128 + 60)
        self.assertTrue(partial["complete"], partial)
        self.assertIn("warning", partial["handoff_stale"])
        self.assertIn("wake_relay", partial)
        self.assertLess(len(partial["handoff_stale"]["commit_subjects"]), 8)
        self.assertLessEqual(partial["returned_bytes"], size + 128 + 60)

    def test_required_content_that_does_not_fit_still_needs_expansion(self):
        handoff(self.root, self.data, "sample", plan="P" * 1500, next_action="N")
        self.backdate()
        packet = self.start(budget=1024)
        self.assertEqual(packet["status"], "needs-expansion")
        self.assertNotIn("handoff_stale", packet)


if __name__ == "__main__":
    unittest.main()
