"""A wrapper script's own cwd is not the checkout; the supervisor still finds the worker's."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from continuity_plane.supervisor import _observed_workspace


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
class WrapperWorkspaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.test")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "a.txt").write_text("a\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-qm", "init")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.outside = self.tmp / "scripts"
        self.outside.mkdir()

    def spawn(self, child_cwd):
        # A wrapper running from a non-Git directory that starts the agent elsewhere.
        code = (
            "import subprocess,sys,time;"
            f"p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],cwd={str(child_cwd)!r});"
            "time.sleep(30)"
        )
        process = subprocess.Popen([sys.executable, "-c", code], cwd=self.outside)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        import time

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            children = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text(encoding="utf-8").split()
            if children:
                self.addCleanup(lambda c=int(children[0]): subprocess.run(["kill", str(c)], check=False))
                return process
            time.sleep(0.05)
        self.fail("wrapper child never started")

    def test_the_card_worktree_replaces_a_wrapper_cwd_outside_git(self):
        process = self.spawn(self.repo)
        observed = _observed_workspace(process.pid, self.repo)
        self.assertEqual(observed["observed_source"], "card-worktree")
        self.assertEqual(observed["observed_head"], self.head)
        self.assertEqual(Path(observed["process_cwd"]).resolve(), self.outside.resolve())

    def test_a_helper_in_another_repository_is_never_taken(self):
        other = self.tmp / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.email", "t@example.test")
        git(other, "config", "user.name", "t")
        (other / "b.txt").write_text("b\n")
        git(other, "add", "b.txt")
        git(other, "commit", "-qm", "other")
        process = self.spawn(other)
        without = _observed_workspace(process.pid)
        self.assertEqual(without["observed_source"], "process")
        self.assertIsNone(without["observed_head"])
        with_card = _observed_workspace(process.pid, self.repo)
        self.assertEqual(with_card["observed_head"], self.head)

    def test_a_process_inside_a_checkout_is_observed_as_is(self):
        process = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"], cwd=self.repo)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        time_ = __import__("time")
        time_.sleep(0.2)
        observed = _observed_workspace(process.pid, self.outside)
        self.assertEqual(observed["observed_source"], "process")
        self.assertEqual(observed["observed_head"], self.head)


if __name__ == "__main__":
    unittest.main()
