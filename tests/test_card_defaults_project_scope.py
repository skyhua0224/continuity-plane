"""New cards stay queued, MCP finds the default project, a worker owns its card."""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.collaboration_registry import (
    _load_ledger,
    add_task,
    register_project,
    resolve_project,
)
from continuity_plane.collaboration_workflow import _TASK_MARK, prompt
from continuity_plane.planning_api import execute, handle_tool
from continuity_plane.worker_dispatch import configure, dispatch

from tests import allow_any_checkout

PACKAGE = Path(__file__).resolve().parent.parent / "continuity_plane"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Isolated(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.data = self.tmp / "data"
        patcher = mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "CONTINUITY_TASK_ID",
            "CONTINUITY_ROLE",
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_ASSIGNEE",
        ):
            os.environ.pop(key, None)


class NewCardDefaultsTests(Isolated):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)

    def tool(self, action, **parameters):
        return handle_tool(
            "continuity_plan",
            {"action": action, "project_id": "sample", "data_root": str(self.data), "parameters": parameters},
        )

    def card(self, task_id, **extra):
        self.tool(
            "task.add", task_id=task_id, lane_id="lane", mode="patch", priority="p1",
            title="Card", objective="Plan", next_action="Start", exit_criterion=["PASS"],
            body="Fixture body", **extra,
        )
        return execute("task.show", {"task_id": task_id}, project_id="sample", data_root=str(self.data))

    def test_caller_without_controller_role_creates_unassigned_queued_card(self):
        with mock.patch.dict(os.environ, {"CONTINUITY_ASSIGNEE": "planner"}):
            card = self.card("plain")
        self.assertEqual((card["status"], card["assignee"]), ("queued", None))
        self.assertEqual(card["details"]["created_by"], "planner")

    def test_explicit_assignee_and_claim_still_assign(self):
        with mock.patch.dict(os.environ, {"CONTINUITY_ASSIGNEE": "planner"}):
            mine = self.card("mine", assignee="planner")
            self.card("later")
            self.tool("task.claim", task_id="later")
        self.assertEqual((mine["status"], mine["assignee"]), ("active", "planner"))
        later = execute("task.show", {"task_id": "later"}, project_id="sample", data_root=str(self.data))
        self.assertEqual(later["assignee"], "planner")

    def test_conflicting_explicit_assignee_is_still_refused_without_controller_role(self):
        with mock.patch.dict(os.environ, {"CONTINUITY_ASSIGNEE": "planner"}):
            with self.assertRaisesRegex(ValueError, "conflicts"):
                self.card("other", assignee="someone-else")
        self.assertEqual(_load_ledger(self.data, "sample")["tasks"], [])


class ResolveProjectTests(Isolated):
    def register(self, project_id, root, **extra):
        root.mkdir(parents=True, exist_ok=True)
        register_project(self.data, project_id=project_id, control_root=root, **extra)

    def resolved(self, path):
        found = resolve_project(path, self.data)
        return found and found["project_id"]

    def test_subdirectory_and_nested_registrations_pick_the_deepest(self):
        outer = self.tmp / "outer"
        inner = outer / "packages" / "inner"
        self.register("outer", outer)
        self.register("inner", inner)
        (outer / "src" / "deep").mkdir(parents=True)
        self.assertEqual(self.resolved(outer), "outer")
        self.assertEqual(self.resolved(outer / "src" / "deep"), "outer")
        self.assertEqual(self.resolved(inner), "inner")
        self.assertEqual(self.resolved(inner / "lib" / "not-created"), "inner")
        self.assertEqual(self.resolved(outer / "packages"), "outer")

    def test_unregistered_paths_stay_unresolved(self):
        self.register("sample", self.tmp / "repo")
        self.assertIsNone(self.resolved(self.tmp / "repo-sibling"))
        self.assertIsNone(self.resolved(self.tmp))

    def test_exact_repository_root_wins_over_an_ancestor(self):
        outer = self.tmp / "outer"
        nested = outer / "vendor" / "lib"
        nested.mkdir(parents=True)
        self.register("outer", outer)
        self.register("other", self.tmp / "other", repository_roots=[nested])
        self.assertEqual(self.resolved(nested), "other")

    def test_linked_worktree_resolves_to_its_main_checkout(self):
        main = self.tmp / "main"
        main.mkdir()
        git(main, "init", "-q", "-b", "main")
        git(main, "config", "user.email", "t@example.test")
        git(main, "config", "user.name", "t")
        (main / "a.txt").write_text("one\n", encoding="utf-8")
        git(main, "add", "a.txt")
        git(main, "commit", "-qm", "init")
        linked = self.tmp / "elsewhere" / "feature"
        git(main, "worktree", "add", "-q", "-b", "feature", str(linked))
        (linked / "src").mkdir()
        self.register("sample", main)
        self.assertEqual(self.resolved(linked), "sample")
        self.assertEqual(self.resolved(linked / "src"), "sample")
        self.register("feature-project", linked)
        self.assertEqual(self.resolved(linked / "src"), "feature-project")


@unittest.skipUnless(os.name == "posix", "select() on pipes is POSIX only")
class McpRootsTests(unittest.TestCase):
    """A fake MCP client over pipes; the server runs a copy of the package."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.copy = self.tmp / "site" / "continuity_plane"
        shutil.copytree(PACKAGE, self.copy, ignore=shutil.ignore_patterns("__pycache__"))
        self.data = self.tmp / "data"
        self.alpha = self.tmp / "alpha"
        self.beta = self.tmp / "beta"
        for project_id, root in (("alpha", self.alpha), ("beta", self.beta)):
            root.mkdir()
            register_project(self.data, project_id=project_id, control_root=root)
            add_task(
                self.data, project_id=project_id, task_id=f"{project_id}-card", lane_id="lane",
                mode="patch", priority="p1", title="Card", objective="Plan",
                next_action="Start", exit_criteria=["PASS"], body="Fixture body",
            )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")},
            "PYTHONPATH": str(self.copy.parent),
            "CONTINUITY_DATA_ROOT": str(self.data),
            "PWD": str(self.tmp),
        }
        self.next_id = 0

    def start(self, capabilities):
        process = subprocess.Popen(
            [sys.executable, "-P", "-c",
             "import sys; from continuity_plane.codex_mcp_server import main; sys.exit(main())"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=self.env, cwd=self.tmp,
            # Unbuffered: a buffered readline could swallow the next message
            # (e.g. roots/list right after the initialize reply) where select()
            # no longer sees it.
            bufsize=0,
        )
        self.addCleanup(lambda: (process.kill(), process.wait(), process.stdin.close(), process.stdout.close()))
        self.send(process, {"jsonrpc": "2.0", "id": "init", "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": capabilities,
                                       "clientInfo": {"name": "fake"}}},
                  {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.read(process, 1)[0]["id"], "init")
        return process

    def send(self, process, *messages):
        process.stdin.write("".join(json.dumps(m) + "\n" for m in messages).encode())
        process.stdin.flush()

    def read(self, process, count, timeout=60):
        out, deadline = [], time.monotonic() + timeout
        while len(out) < count and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], 0.5)
            if ready:
                line = process.stdout.readline()
                if not line:
                    break
                out.append(json.loads(line))
        return out

    def call(self, process, **arguments):
        self.next_id += 1
        self.send(process, {"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call",
                            "params": {"name": "continuity_task_list",
                                       "arguments": {"format": "json", **arguments}}})
        return self.next_id

    def listed(self, reply):
        return reply["result"].get("isError"), reply["result"]["content"][0]["text"]

    def roots_answer(self, request, *paths):
        return {"jsonrpc": "2.0", "id": request["id"],
                "result": {"roots": [{"uri": Path(p).as_uri(), "name": "w"} for p in paths]}}

    def test_declared_roots_become_the_default_project(self):
        process = self.start({"roots": {"listChanged": True}})
        request = self.read(process, 1)[0]
        self.assertEqual(request["method"], "roots/list")
        # A tool call is answered while the roots request is outstanding.
        first = self.call(process)
        reply = self.read(process, 1)[0]
        self.assertEqual(reply["id"], first)
        error, text = self.listed(reply)
        self.assertTrue(error)
        self.assertIn("pass project_id", text)
        # The answer is consumed without a reply; a non-file root is skipped.
        answer = self.roots_answer(request, self.beta / "src")
        answer["result"]["roots"].insert(0, {"uri": "https://example.test/repo"})
        self.send(process, answer)
        second = self.call(process)
        reply = self.read(process, 1)[0]
        self.assertEqual(reply["id"], second)
        error, text = self.listed(reply)
        self.assertFalse(error, text)
        self.assertIn("beta-card", text)
        self.assertNotIn("alpha-card", text)
        # An explicit project still wins.
        self.call(process, project_id="alpha")
        self.assertIn("alpha-card", self.listed(self.read(process, 1)[0])[1])
        # list_changed asks again; the newest answer replaces the default.
        self.send(process, {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
        again = self.read(process, 1)[0]
        self.assertEqual(again["method"], "roots/list")
        self.assertNotEqual(again["id"], request["id"])
        self.send(process, self.roots_answer(again, self.alpha))
        self.call(process)
        error, text = self.listed(self.read(process, 1)[0])
        self.assertFalse(error, text)
        self.assertIn("alpha-card", text)

    def test_client_without_roots_capability_is_never_asked(self):
        process = self.start({})
        first = self.call(process)
        reply = self.read(process, 1)[0]
        self.assertEqual(reply.get("id"), first)
        self.assertNotIn("method", reply)

    def test_error_or_unknown_responses_are_ignored_quietly(self):
        process = self.start({"roots": {}})
        request = self.read(process, 1)[0]
        self.send(process,
                  {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "no"}},
                  {"jsonrpc": "2.0", "id": "unknown", "result": {"roots": []}})
        first = self.call(process)
        reply = self.read(process, 1)[0]
        self.assertEqual(reply["id"], first)
        self.assertIn("pass project_id", self.listed(reply)[1])

    def test_default_survives_in_place_replacement_and_is_requested_again(self):
        process = self.start({"roots": {"listChanged": True}})
        request = self.read(process, 1)[0]
        self.send(process, self.roots_answer(request, self.beta))
        self.call(process)
        self.assertIn("beta-card", self.listed(self.read(process, 1)[0])[1])
        pid = process.pid
        target = self.copy / "release_version.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        call = self.call(process)
        messages = self.read(process, 3)
        self.assertEqual(process.pid, pid)
        self.assertIsNone(process.poll())
        methods = [m.get("method") for m in messages]
        self.assertEqual(methods[:2], ["notifications/tools/list_changed", "roots/list"])
        reply = messages[2]
        self.assertEqual(reply["id"], call)
        error, text = self.listed(reply)
        self.assertFalse(error, text)
        self.assertIn("beta-card", text)
        # The re-request is answered by the replaced process.
        self.send(process, self.roots_answer(messages[1], self.alpha))
        self.call(process)
        self.assertIn("alpha-card", self.listed(self.read(process, 1)[0])[1])


class WorkerOwnershipPromptTests(Isolated):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)
        allow_any_checkout(self.data, "sample")
        for task_id in ("card-one", "card-two"):
            add_task(
                self.data, project_id="sample", task_id=task_id, lane_id="lane", mode="patch",
                priority="p1", title="Implement parser", objective="Focused fix",
                next_action="Run tests", exit_criteria=["PASS"], assignee="worker",
                worktree=self.root, body="Implement the bounded parser", actor="planner",
            )
        self.prompt_out = self.tmp / "prompt.out"
        configure(
            self.data, model="rec", provider="custom",
            argv=[sys.executable, "-c",
                  f"import sys,pathlib;pathlib.Path({str(self.prompt_out)!r}).write_text(sys.argv[1])",
                  "{prompt}"],
        )

    def test_dispatched_prompt_states_sole_ownership_at_the_top_of_the_task_part(self):
        result = dispatch(self.root, data_root=self.data, task_id="card-one", model="rec")
        text = self.prompt_out.read_text(encoding="utf-8")
        mark = "\n\n" + _TASK_MARK + "\n\n"
        head, separator, task_part = text.partition(mark)
        self.assertEqual(separator, mark)
        job_id = re.search(r"job-[0-9a-f]{16}", task_part).group(0)
        if isinstance(result, dict) and result.get("job_id"):
            self.assertEqual(job_id, result["job_id"])
        first = task_part.split("\n\n", 1)[0]
        self.assertTrue(first.startswith(f"Card card-one, job {job_id}."), first)
        self.assertIn("You are the only worker on this card; no other executor is assigned.", first)
        self.assertIn("Do the card's work yourself.", first)
        self.assertLess(task_part.index(first), task_part.index("Assigned work"))
        # The cacheable prefix carries no per-card or per-job facts.
        other = prompt(self.data, project_id="sample", task_id="card-two", assignee="worker")
        self.assertEqual(head, other["prompt"].partition(mark)[0])
        self.assertNotIn(job_id, head)
        self.assertNotIn("card-one", head)
        # The dispatcher is labelled as routing, not as another owner.
        assigned = json.loads(task_part.split("Assigned work (metadata does not authorize merge/deploy):\n", 1)[1].split("\n", 1)[0])
        self.assertNotIn("controller", assigned)
        self.assertIn("dispatcher", assigned)
        self.assertEqual(assigned["assignee"], "worker")

    def test_worker_start_names_the_card_as_its_own(self):
        from continuity_plane import agent_tools

        env = {"CONTINUITY_ROLE": "worker", "CONTINUITY_TASK_ID": "card-one",
               "CONTINUITY_PROJECT_ID": "sample", "CONTINUITY_ASSIGNEE": "worker"}
        with mock.patch.dict(os.environ, env):
            started = agent_tools.handle("continuity_start", {})
        self.assertEqual(started["role"], "worker")
        self.assertIn("only worker on card card-one", started["ownership"])
        self.assertIn("history", started["ownership"])


if __name__ == "__main__":
    unittest.main()
