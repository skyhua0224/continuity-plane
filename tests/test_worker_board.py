"""The shared worker board: batch posts reach other jobs once, and only them."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import agent_tools, worker_board
from continuity_plane.collaboration_registry import (
    _load_ledger,
    add_task,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.execution_lifecycle import bind_execution

JOB_A = "job-00000000000000a1"
JOB_B = "job-00000000000000b2"
JOB_C = "job-00000000000000c3"
JOB_D = "job-00000000000000d4"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class BoardBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.root = self.base / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.root, "add", "a.txt")
        git(self.root, "commit", "-qm", "init")
        register_project(self.data, project_id="sample", control_root=self.root)
        patcher = mock.patch.dict(
            os.environ,
            {"CONTINUITY_DATA_ROOT": str(self.data), "TMPDIR": str(self.base)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_TASK_ID",
            "CONTINUITY_ASSIGNEE",
            "CONTINUITY_ROLE",
            "CONTINUITY_JOB_ID",
            "CONTINUITY_CONTROLLER",
        ):
            os.environ.pop(key, None)

    def card(self, task_id, assignee="worker", batch=None, milestone=None, worktree=None):
        add_task(
            self.data,
            project_id="sample",
            task_id=task_id,
            lane_id="main",
            mode="patch",
            priority="p1",
            title=task_id,
            objective="Focused fix",
            next_action="Start",
            exit_criteria=["Tests pass"],
            assignee=assignee,
            body="Implement the parser",
            milestone_id=milestone,
            worktree=worktree,
        )
        if batch:
            update_task(
                self.data,
                project_id="sample",
                task_id=task_id,
                batch=batch,
                actor="controller",
            )

    def running(self, task_id, job_id, assignee="worker"):
        bind_execution(
            self.data,
            project_id="sample",
            task_id=task_id,
            assignee=assignee,
            attempt_id=job_id,
        )

    def worker_env(self, task_id, job_id, assignee="worker"):
        return mock.patch.dict(
            os.environ,
            {
                "CONTINUITY_PROJECT_ID": "sample",
                "CONTINUITY_TASK_ID": task_id,
                "CONTINUITY_JOB_ID": job_id,
                "CONTINUITY_ASSIGNEE": assignee,
                "CONTINUITY_ROLE": "worker",
                "CONTINUITY_DATA_ROOT": str(self.data),
            },
        )

    def tool_reply(self, task_id, job_id, assignee="worker"):
        with self.worker_env(task_id, job_id, assignee):
            reply = agent_tools.result(
                "continuity_progress",
                {"note": "working on the card", "format": "json"},
            )
        return json.loads(reply["content"][0]["text"])

    def stored(self):
        import json as _json

        path = worker_board.board_path(self.data, "sample")
        return _json.loads(path.read_text(encoding="utf-8"))


class BatchDeliveryTests(BoardBase):
    def test_a_batch_post_reaches_the_other_job_once_and_not_its_own(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        self.card("docs", assignee="worker-b", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        self.running("docs", JOB_B, "worker-b")

        with self.worker_env("parser", JOB_A, "worker-a"):
            posted = worker_board.post(
                self.data,
                project_id="sample",
                text="parse() now takes an options object; update your callers",
            )
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(posted["post"]["batch"], "batch-one")
        self.assertEqual(posted["post"]["author"]["task_id"], "parser")

        own = self.tool_reply("parser", JOB_A, "worker-a")
        self.assertNotIn("board_posts", own)

        first = self.tool_reply("docs", JOB_B, "worker-b")
        self.assertEqual(len(first["board_posts"]), 1)
        self.assertIn("options object", first["board_posts"][0]["text"])
        self.assertIn("shared board", first["board_instruction"])

        second = self.tool_reply("docs", JOB_B, "worker-b")
        self.assertNotIn("board_posts", second)

        events = list_changes(self.data, project_id="sample")["changes"]
        self.assertTrue(
            any(event["event"] == "board.post" for event in events), events
        )
        self.assertEqual(self.stored()["delivery"][JOB_B]["cursor"], 1)

    def test_an_addressed_post_reaches_only_that_card_or_assignee(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        self.card("schema", assignee="worker-b", batch="batch-two")
        self.card("cli", assignee="worker-c", batch="batch-two")
        self.running("parser", JOB_A, "worker-a")
        self.running("schema", JOB_B, "worker-b")
        self.running("cli", JOB_C, "worker-c")

        worker_board.post(
            self.data,
            project_id="sample",
            text="the shared schema field is now required",
            task_id="parser",
            actor="worker-a",
            to=["schema"],
        )
        schema = self.tool_reply("schema", JOB_B, "worker-b")
        self.assertEqual(len(schema["board_posts"]), 1)
        cli = self.tool_reply("cli", JOB_C, "worker-c")
        self.assertNotIn("board_posts", cli)

        worker_board.post(
            self.data,
            project_id="sample",
            text="please review the new flag name",
            task_id="parser",
            actor="worker-a",
            to=["worker-c"],
        )
        cli = self.tool_reply("cli", JOB_C, "worker-c")
        self.assertEqual(len(cli["board_posts"]), 1)
        schema = self.tool_reply("schema", JOB_B, "worker-b")
        self.assertNotIn("board_posts", schema)

    def test_posts_without_a_batch_or_recipient_are_readable_but_not_pushed(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        worker_board.post(
            self.data,
            project_id="sample",
            text="a note for whoever reads the board",
            actor="owner",
        )
        reply = self.tool_reply("parser", JOB_A, "worker-a")
        self.assertNotIn("board_posts", reply)
        read = worker_board.read(self.data, project_id="sample")
        self.assertEqual([item["seq"] for item in read["posts"]], [1])


class BoardBoundsTests(BoardBase):
    def test_a_post_over_two_kilobytes_is_refused(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        with self.assertRaises(ValueError) as raised:
            worker_board.post(
                self.data,
                project_id="sample",
                text="x" * (worker_board.MAX_POST_BYTES + 1),
                task_id="parser",
            )
        self.assertIn(str(worker_board.MAX_POST_BYTES), str(raised.exception))
        worker_board.post(
            self.data,
            project_id="sample",
            text="x" * worker_board.MAX_POST_BYTES,
            task_id="parser",
        )

    def test_retention_keeps_the_newest_posts(self):
        for number in range(worker_board.MAX_POSTS + 5):
            worker_board.post(
                self.data,
                project_id="sample",
                text=f"finding {number}",
                actor="controller",
                batch="batch-one",
            )
        document = self.stored()
        self.assertEqual(len(document["posts"]), worker_board.MAX_POSTS)
        self.assertEqual(document["seq"], worker_board.MAX_POSTS + 5)
        self.assertEqual(
            document["posts"][-1]["text"], f"finding {worker_board.MAX_POSTS + 4}"
        )

    def test_one_reply_carries_a_bounded_number_of_posts(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        self.card("docs", assignee="worker-b", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        self.running("docs", JOB_B, "worker-b")
        for number in range(worker_board.MAX_DELIVERY_ITEMS + 2):
            worker_board.post(
                self.data,
                project_id="sample",
                text=f"finding {number} " + "y" * 700,
                actor="worker-a",
                task_id="parser",
            )
        first = self.tool_reply("docs", JOB_B, "worker-b")
        self.assertLessEqual(len(first["board_posts"]), worker_board.MAX_DELIVERY_ITEMS)
        size = sum(len(item["text"].encode()) for item in first["board_posts"])
        self.assertLessEqual(size, worker_board.MAX_DELIVERY_CHARS)
        seen = [item["seq"] for item in first["board_posts"]]
        while True:
            more = self.tool_reply("docs", JOB_B, "worker-b")
            if "board_posts" not in more:
                break
            seen.extend(item["seq"] for item in more["board_posts"])
        self.assertEqual(seen, list(range(1, worker_board.MAX_DELIVERY_ITEMS + 3)))


class PlanningAndControllerTests(BoardBase):
    def test_continuity_plan_posts_and_reads(self):
        from continuity_plane.planning_api import handle_tool

        self.card("parser", assignee="worker-a", batch="batch-one")
        posted = handle_tool(
            "continuity_plan",
            {
                "action": "board.post",
                "parameters": {
                    "text": "schema field renamed",
                    "task_id": "parser",
                },
                "project_id": "sample",
                "format": "json",
            },
        )
        payload = json.loads(posted["content"][0]["text"])
        self.assertEqual(payload["status"], "posted")
        self.assertEqual(payload["post"]["batch"], "batch-one")

        read = handle_tool(
            "continuity_plan",
            {
                "action": "board.read",
                "parameters": {"batch": "batch-one"},
                "project_id": "sample",
                "format": "brief",
            },
        )
        brief = read["content"][0]["text"]
        self.assertIn("schema field renamed", brief)
        self.assertIn("next_cursor=1", brief)

    def test_controller_posts_and_sees_unread_batches(self):
        from continuity_plane.controller_session import start

        self.card("parser", assignee="worker-a", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        worker_board.post(
            self.data,
            project_id="sample",
            text="blocked on the schema review",
            actor="controller",
            batch="batch-one",
        )
        packet = start(self.root, self.data, "sample", "controller", budget=16384)
        self.assertEqual(packet["board"][0]["batch"], "batch-one")
        self.assertEqual(packet["board"][0]["unread"], 1)

        read = worker_board.read(self.data, project_id="sample", since=0, ack=True)
        self.assertEqual(read["next_cursor"], 1)
        packet = start(self.root, self.data, "sample", "controller", budget=16384)
        self.assertNotIn("board", packet)

    def test_worker_report_lists_sent_and_received_posts(self):
        self.card("parser", assignee="worker-a", batch="batch-one")
        self.card("docs", assignee="worker-b", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        self.running("docs", JOB_B, "worker-b")
        worker_board.post(
            self.data,
            project_id="sample",
            text="interfaces changed: parse(options)",
            task_id="parser",
            actor="worker-a",
        )
        self.tool_reply("docs", JOB_B, "worker-b")
        sent = worker_board.report_lines(self.data, "sample", "parser")
        self.assertIn("board job=" + JOB_A, sent)
        self.assertIn("board-sent #1", sent)
        received = worker_board.report_lines(self.data, "sample", "docs")
        self.assertIn("board-received #1 worker-a [parser]", received)
        worker_board.post(
            self.data,
            project_id="sample",
            text="this one is for another batch",
            actor="worker-a",
            to=["schema"],
            batch="batch-two",
        )
        self.assertNotIn(
            "another batch", worker_board.report_lines(self.data, "sample", "docs")
        )

    def test_worker_report_keeps_the_posts_after_the_job_ends(self):
        from continuity_plane.collaboration_registry import project_data_dir
        from continuity_plane.execution_lifecycle import finish_execution

        self.card("parser", assignee="worker-a", batch="batch-one")
        self.running("parser", JOB_A, "worker-a")
        worker_board.post(
            self.data,
            project_id="sample",
            text="interfaces changed: parse(options)",
            task_id="parser",
            actor="worker-a",
        )
        finish_execution(
            self.data,
            project_id="sample",
            task_id="parser",
            assignee="worker-a",
            attempt_id=JOB_A,
            status="completed",
            return_code=0,
        )
        index = project_data_dir(self.data, "sample") / "worker-jobs.json"
        index.write_text(json.dumps({"parser": {"job_id": JOB_A}}), encoding="utf-8")
        lines = worker_board.report_lines(self.data, "sample", "parser")
        self.assertIn("board job=" + JOB_A, lines)
        self.assertIn("board-sent #1", lines)


class PromptAndDispatchTests(BoardBase):
    def test_the_prompt_names_the_board_only_for_batched_cards(self):
        from continuity_plane.collaboration_workflow import prompt

        self.card("parser", assignee="worker-a", batch="batch-one")
        self.card("plain", assignee="worker-a")
        batched = prompt(self.data, project_id="sample", task_id="parser")
        self.assertIn("Shared board batch batch-one", batched["prompt"])
        self.assertIn("interfaces changed", batched["prompt"])
        plain = prompt(self.data, project_id="sample", task_id="plain")
        self.assertNotIn("Shared board", plain["prompt"])

    def test_a_milestone_is_the_default_batch(self):
        from continuity_plane.goals import add_milestone, set_goal

        set_goal(self.data, "sample", title="Ship the parser", actor="owner")
        add_milestone(
            self.data,
            "sample",
            milestone_id="phase-one",
            title="Phase one",
            actor="owner",
        )
        self.card("parser", assignee="worker-a", milestone="phase-one")
        details = _load_ledger(self.data, "sample")["task_details"]["parser"]
        self.assertEqual(worker_board.card_batch(details), "phase-one")
        worker_board.post(
            self.data,
            project_id="sample",
            text="milestone-wide finding",
            task_id="parser",
            actor="worker-a",
        )
        self.assertEqual(self.stored()["posts"][0]["batch"], "phase-one")

    def test_dispatch_records_an_explicit_batch_label(self):
        import sys

        from continuity_plane.worker_dispatch import configure, dispatch

        worktree = self.base / "repo.wt/parser"
        git(self.root, "worktree", "add", "-q", "-b", "parser", str(worktree))
        self.card("parser", assignee="worker-a", worktree=worktree)
        prompt_file = self.base / "last-prompt.txt"
        code = (
            "import json,sys;"
            f"open({str(prompt_file)!r},'w',encoding='utf-8').write(sys.argv[1]);"
            "print(json.dumps({'type':'thread.started','thread_id':'board-thread'}));"
            "print('done')"
        )
        configure(
            self.data,
            model="recorder",
            provider="custom",
            argv=[sys.executable, "-c", code, "{prompt}"],
            resume_argv=[sys.executable, "-c", code, "{prompt}", "{thread_id}"],
        )

        preview = dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="parser",
            model="recorder",
            batch="goal-x",
            dry_run=True,
        )
        self.assertEqual(preview["batch"], "goal-x")
        details = _load_ledger(self.data, "sample")["task_details"]["parser"]
        self.assertIsNone(details.get("batch"))

        started = dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="parser",
            model="recorder",
            batch="goal-x",
        )
        self.assertEqual(started["status"], "completed", started)
        details = _load_ledger(self.data, "sample")["task_details"]["parser"]
        self.assertEqual(details["batch"], "goal-x")
        self.assertIn("Shared board batch goal-x", prompt_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
