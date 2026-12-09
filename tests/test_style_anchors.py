"""Style anchors in the task prompt: bounded history and a nearby module."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from continuity_plane.collaboration_registry import add_task, register_project
from continuity_plane.collaboration_workflow import _TASK_MARK, prompt
from continuity_plane.style_anchors import MAX_BYTES, anchors


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class StyleAnchorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.repo = self.base / "repo"
        package = self.repo / "continuity_plane"
        package.mkdir(parents=True)
        (package / "worker_dispatch.py").write_text(
            "import json\nimport os\n\ndef run():\n    return 1\n", encoding="utf-8"
        )
        (package / "worker_queue.py").write_text(
            "import json\nimport os\n\ndef tick():\n    return 2\n", encoding="utf-8"
        )
        (package / "unrelated.py").write_text("import sys\n", encoding="utf-8")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "fixture@example.test")
        git(self.repo, "config", "user.name", "fixture")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "add worker dispatch")
        (package / "worker_dispatch.py").write_text(
            "import json\nimport os\n\ndef run():\n    return 3\n", encoding="utf-8"
        )
        git(self.repo, "commit", "-qam", "fix worker dispatch retry")
        register_project(self.data, project_id="demo", control_root=self.repo)
        self.add_card("card-one", "Change the retry path in continuity_plane/worker_dispatch.py")
        self.add_card("card-two", "Adjust continuity_plane/worker_queue.py prompt text")

    def add_card(self, task_id, body, *, allowed_files=()):
        add_task(
            self.data,
            project_id="demo",
            task_id=task_id,
            lane_id="main",
            mode="patch",
            priority="p1",
            title=task_id,
            objective="Test style anchors",
            next_action="Start",
            exit_criteria=["Done"],
            assignee="worker-a",
            body=body,
            worktree=self.repo,
            branch="fix/" + task_id,
            allowed_files=list(allowed_files),
        )

    def assembled(self, task_id="card-one"):
        value = prompt(
            self.data,
            project_id="demo",
            task_id=task_id,
            assignee="worker-a",
        )
        head, separator, tail = value["prompt"].partition("\n\n" + _TASK_MARK + "\n\n")
        self.assertTrue(separator)
        return value, head, tail

    def test_allowed_files_produce_recent_subjects_and_a_sibling(self):
        value, head, tail = self.assembled()
        self.assertIn("Style anchors:", tail)
        self.assertIn("fix worker dispatch retry", tail)
        self.assertIn("add worker dispatch", tail)
        self.assertIn("continuity_plane/worker_queue.py", tail)
        self.assertIn("same directory", tail)
        self.assertIn("reuse existing helpers before adding new ones", tail)
        self.assertNotIn("Style anchors:", head)
        self.assertNotIn("fix worker dispatch retry", head)
        self.assertEqual(value, prompt(
            self.data, project_id="demo", task_id="card-one", assignee="worker-a"
        ))

    def test_cards_keep_one_stable_shared_prefix(self):
        _one, head_one, tail_one = self.assembled("card-one")
        _two, head_two, tail_two = self.assembled("card-two")
        self.assertEqual(head_one, head_two)
        self.assertIn("Style anchors:", tail_one)
        self.assertIn("Style anchors:", tail_two)

    def test_anchors_are_omitted_without_git_history(self):
        bare = self.base / "bare"
        (bare / "continuity_plane").mkdir(parents=True)
        (bare / "continuity_plane" / "worker_dispatch.py").write_text(
            "import json\n", encoding="utf-8"
        )
        value = anchors(
            str(bare), allowed_files=["continuity_plane/worker_dispatch.py"]
        )
        self.assertEqual(value["text"], "")
        self.assertEqual(value["commits"], [])

    def test_unknown_allowed_files_fall_back_to_body_paths(self):
        self.add_card(
            "card-three",
            "Also review continuity_plane/worker_queue.py",
            allowed_files=["continuity_plane/not_yet_created.py"],
        )
        _value, _head, tail = self.assembled("card-three")
        self.assertIn("Style anchors:", tail)
        self.assertIn("continuity_plane/worker_dispatch.py", tail)

    def test_anchors_stay_within_the_byte_bound(self):
        for index in range(5):
            (self.repo / "continuity_plane" / "worker_dispatch.py").write_text(
                "import json\n# " + str(index) + " " + "x" * 400 + "\n", encoding="utf-8"
            )
            git(self.repo, "commit", "-qam", "refactor dispatch " + "y" * 90)
        value = anchors(
            str(self.repo),
            allowed_files=["continuity_plane/worker_dispatch.py"],
        )
        self.assertLessEqual(len(value["text"].encode("utf-8")), MAX_BYTES)
        self.assertIn("Style anchors:", value["text"])


if __name__ == "__main__":
    unittest.main()
