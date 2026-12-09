"""Worker commits carry the project's identity, even when the executing account's does not."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from continuity_plane import commit_identity
from continuity_plane.collaboration_registry import _load_ledger
from continuity_plane.worker_dispatch import configure, dispatch

try:
    from tests.test_dispatch_worktree_guard import WorktreeGuardBase, git
except ImportError:  # run from the tests directory
    from test_dispatch_worktree_guard import WorktreeGuardBase, git

OWNER = {"name": "t", "email": "t@example.test"}
STRANGER = ("Someone Else", "someone@elsewhere.test")


def commit_as(root, name, email, message, filename):
    (Path(root) / filename).write_text(message + "\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    subprocess.run(["git", "-C", str(root), "add", filename], check=True, env=env)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", message], check=True, env=env)
    return git(root, "rev-parse", "HEAD")


class RewriteTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", OWNER["email"])
        git(self.root, "config", "user.name", OWNER["name"])
        self.base = commit_as(self.root, OWNER["name"], OWNER["email"], "base", "a.txt")

    def identities(self, rev_range):
        return git(self.root, "log", "--format=%an <%ae>|%cn <%ce>", rev_range).splitlines()

    def test_foreign_commits_are_recreated_with_the_same_trees_messages_and_dates(self):
        first = commit_as(self.root, *STRANGER, "first change", "b.txt")
        commit_as(self.root, *STRANGER, "second change", "c.txt")
        head = commit_as(self.root, OWNER["name"], OWNER["email"], "own change", "d.txt")
        before = git(self.root, "log", "--format=%T|%s|%ad|%cd", f"{self.base}..{head}")
        value = commit_identity.rewrite(self.root, "main", self.base, head, OWNER)
        self.assertEqual(value["status"], "rewritten", value)
        self.assertEqual(value["rewritten"], 2)
        self.assertEqual(value["identities"], ["Someone Else <someone@elsewhere.test>"])
        self.assertIn(first, value["mapping"])
        new_head = git(self.root, "rev-parse", "main")
        self.assertEqual(new_head, value["new_head"])
        self.assertEqual(git(self.root, "log", "--format=%T|%s|%ad|%cd", f"{self.base}..{new_head}"), before)
        self.assertEqual(set(self.identities(f"{self.base}..{new_head}")), {"t <t@example.test>|t <t@example.test>"})
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

    def test_a_collaborators_pulled_commits_are_never_rewritten(self):
        # A collaborator's commit lands on main; the worker's branch pulls it in.
        COLLAB = ("Pat Collab", "pat@collab.test")
        git(self.root, "checkout", "-q", "-b", "work")
        mine = commit_as(self.root, *STRANGER, "worker change", "w.txt")
        git(self.root, "checkout", "-q", "main")
        theirs = commit_as(self.root, *COLLAB, "collaborator change", "c.txt")
        git(self.root, "checkout", "-q", "work")
        # Rebase keeps the collaborator's commit as it is and moves the worker's on top.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_COMMITTER_NAME=STRANGER[0], GIT_COMMITTER_EMAIL=STRANGER[1])
        subprocess.run(["git", "-C", str(self.root), "rebase", "-q", "main"], check=True, env=env)
        head = git(self.root, "rev-parse", "HEAD")
        value = commit_identity.rewrite(self.root, "work", self.base, head, OWNER)
        self.assertEqual(value["status"], "rewritten", value)
        self.assertEqual(value["shared"], 1)
        self.assertNotIn(theirs, value["mapping"])
        self.assertEqual(git(self.root, "log", "-1", "--format=%an <%ae>", theirs), "Pat Collab <pat@collab.test>")
        self.assertIn(theirs, git(self.root, "rev-list", "work").split(), "the collaborator's commit is unchanged")
        self.assertEqual(self.identities(f"{theirs}..work"), ["t <t@example.test>|t <t@example.test>"])
        self.assertNotIn(mine, git(self.root, "rev-list", "work").split())

    def test_a_cherry_picked_commit_keeps_its_author(self):
        COLLAB = ("Pat Collab", "pat@collab.test")
        git(self.root, "checkout", "-q", "-b", "side")
        theirs = commit_as(self.root, *COLLAB, "their fix", "c.txt")
        git(self.root, "checkout", "-q", "main")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_COMMITTER_NAME=STRANGER[0], GIT_COMMITTER_EMAIL=STRANGER[1])
        subprocess.run(["git", "-C", str(self.root), "cherry-pick", theirs], check=True, env=env, capture_output=True)
        head = git(self.root, "rev-parse", "HEAD")
        value = commit_identity.rewrite(self.root, "main", self.base, head, OWNER)
        self.assertEqual(value["status"], "rewritten", value)
        self.assertEqual(self.identities(f"{self.base}..main"), ["Pat Collab <pat@collab.test>|t <t@example.test>"])

    def test_a_commit_the_owner_made_for_someone_is_kept(self):
        COLLAB = ("Pat Collab", "pat@collab.test")
        git(self.root, "checkout", "-q", "-b", "side")
        theirs = commit_as(self.root, *COLLAB, "their fix", "c.txt")
        git(self.root, "checkout", "-q", "main")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_COMMITTER_NAME=OWNER["name"], GIT_COMMITTER_EMAIL=OWNER["email"])
        subprocess.run(["git", "-C", str(self.root), "cherry-pick", theirs], check=True, env=env, capture_output=True)
        head = git(self.root, "rev-parse", "HEAD")
        self.assertEqual(commit_identity.rewrite(self.root, "main", self.base, head, OWNER)["status"], "clean")
        self.assertEqual(self.identities(f"{self.base}..main"), ["Pat Collab <pat@collab.test>|t <t@example.test>"])

    def test_clean_ranges_merges_and_moved_branches_are_left_alone(self):
        head = commit_as(self.root, OWNER["name"], OWNER["email"], "own", "b.txt")
        self.assertEqual(commit_identity.rewrite(self.root, "main", self.base, head, OWNER)["status"], "clean")
        foreign = commit_as(self.root, *STRANGER, "foreign", "c.txt")
        commit_as(self.root, OWNER["name"], OWNER["email"], "moved on", "d.txt")
        value = commit_identity.rewrite(self.root, "main", self.base, foreign, OWNER)
        self.assertEqual(value["status"], "skipped")
        self.assertIn("moved", value["reason"])

    def test_aliases_of_the_same_person_are_kept(self):
        alias = ("t", "t@users.example.test")
        kept = commit_as(self.root, *alias, "from my other address", "b.txt")
        head = commit_as(self.root, *STRANGER, "foreign", "c.txt")
        value = commit_identity.rewrite(self.root, "main", self.base, head, OWNER, keep={alias})
        self.assertEqual(value["rewritten"], 1)
        self.assertNotIn(kept, value["mapping"])
        self.assertEqual(self.identities(f"{self.base}..main")[-1], "t <t@users.example.test>|t <t@users.example.test>")
        self.assertEqual(commit_identity.audit(self.root, OWNER, keep={alias}), [])

    def test_expected_identity_prefers_the_project_setting(self):
        from continuity_plane.collaboration_registry import register_project

        data = self.root.parent / "data"
        register_project(data, project_id="sample", control_root=self.root)
        self.assertEqual(commit_identity.expected(data, "sample"), OWNER)
        commit_identity.set_identity(data, "sample", "Project Bot <bot@example.test>")
        self.assertEqual(commit_identity.expected(data, "sample"), {"name": "Project Bot", "email": "bot@example.test"})
        with self.assertRaises(ValueError):
            commit_identity.set_identity(data, "sample", "no email here")
        commit_identity.set_alias(data, "sample", "T Other <t@other.example.test>")
        self.assertIn(("T Other", "t@other.example.test"), commit_identity.allowed(data, "sample"))
        commit_identity.set_identity(data, "sample", None)
        self.assertEqual(commit_identity.expected(data, "sample"), OWNER)
        self.assertEqual(commit_identity.aliases(data, "sample"), ["T Other <t@other.example.test>"])
        found = commit_identity.audit(self.root, OWNER)
        self.assertEqual(found, [])
        commit_as(self.root, *STRANGER, "stray", "z.txt")
        found = commit_identity.audit(self.root, OWNER)
        self.assertEqual([row["subject"] for row in found], ["stray"])
        self.assertEqual(found[0]["branches"], ["main"])


class DispatchIdentityTest(WorktreeGuardBase):
    """A remote-style adapter drops the identity; a local one keeps it."""

    def adapter(self, model, *, drop_env):
        code = (
            "import os,subprocess,pathlib;"
            "env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')} if %r else dict(os.environ);"
            "env.update(HOME=os.environ.get('TMPDIR','/tmp'));"
            "pathlib.Path('work.txt').write_text('done\\n');"
            "subprocess.run(['git','add','work.txt'],check=True,env=env);"
            "subprocess.run(['git','-c','user.name=Someone Else','-c','user.email=someone@elsewhere.test',"
            "'commit','-qm','worker change'],check=True,env=env)"
        ) % drop_env
        configure(self.data, model=model, provider="custom", argv=[sys.executable, "-c", code, "{prompt}"])

    def run_card(self, model):
        worktree = self.make_worktree("task")
        self.card(worktree=worktree, branch="task")
        result = dispatch(self.root, data_root=self.data, project_id="sample", task_id="task", model=model)
        return worktree, result

    def test_a_remote_style_adapter_is_rewritten_after_the_job(self):
        self.adapter("remote", drop_env=True)
        worktree, result = self.run_card("remote")
        job_dir = Path(result.get("job_dir") or "")
        stored = json.loads((job_dir / "result.json").read_text(encoding="utf-8")) if job_dir.name else result
        identity = stored.get("commit_identity") or result.get("commit_identity")
        self.assertEqual((identity or {}).get("status"), "rewritten", stored)
        self.assertEqual(git(worktree, "log", "-1", "--format=%an <%ae>|%cn <%ce>"),
                         "t <t@example.test>|t <t@example.test>")
        self.assertEqual(git(worktree, "status", "--porcelain"), "")

    def test_a_local_adapter_commits_as_the_project_from_the_start(self):
        self.adapter("local", drop_env=False)
        worktree, result = self.run_card("local")
        self.assertEqual(git(worktree, "log", "-1", "--format=%an <%ae>"), "t <t@example.test>")
        job_dir = Path(result.get("job_dir") or "")
        stored = json.loads((job_dir / "result.json").read_text(encoding="utf-8")) if job_dir.name else result
        self.assertIn((stored.get("commit_identity") or {}).get("status"), (None, "clean"))
        self.assertEqual(_load_ledger(self.data, "sample")["tasks"][0]["task_id"], "task")


if __name__ == "__main__":
    unittest.main()
