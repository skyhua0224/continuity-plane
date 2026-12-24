"""Inbox retention: a per-recipient limit, automatic archiving and the hints around it."""

from contextlib import redirect_stdout
import io
import json
import multiprocessing
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from continuity_plane import collaboration_inbox
from continuity_plane.cli import main
from continuity_plane.collaboration_inbox import (
    acknowledge,
    list_messages,
    send_message,
    unread_summary,
)
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    project_data_dir,
    register_project,
)
from continuity_plane.controller_observation import handoff_view
from continuity_plane.planning_api import execute, render

SENT_AT = "2026-01-01T00:00:00+00:00"


def _concurrent_send(data, barrier, message_id):
    barrier.wait(timeout=30)
    send_message(
        data, project_id="sample", message_id=message_id,
        sender="author", recipient="controller", body="Report",
    )


def _rows(recipient, count, *, acknowledged=(), body="Review"):
    return [
        {
            "message_id": f"{recipient}-{index}",
            "sender": "author",
            "recipient": recipient,
            "body": body,
            "task_id": None,
            "created_at": SENT_AT,
            "acknowledged_at": SENT_AT if index in acknowledged else None,
        }
        for index in range(count)
    ]


class InboxRetentionTests(unittest.TestCase):
    def setUp(self):
        # An agent session's own identity and data root must not scope these reads.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")}
        environment = patch.dict(os.environ, clean, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory(
            prefix="continuity-inbox-retention-1218-", dir="/var/tmp"
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "repository"
        self.root.mkdir()
        self.data = Path(temporary.name) / "data"
        register_project(self.data, project_id="sample", control_root=self.root)
        self.directory = project_data_dir(self.data, "sample")
        self.inbox = self.directory / "inbox.json"

    def seed(self, rows):
        """Write an inbox in the layout earlier releases produced."""
        self.inbox.write_text(
            json.dumps(
                {
                    "schema_version": "context.collaboration-inbox/v1alpha1",
                    "messages": rows,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def stored(self):
        return json.loads(self.inbox.read_text(encoding="utf-8"))["messages"]

    def archived_file(self, message_id):
        path = self.directory / "inbox-archive" / f"{message_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def send(self, recipient, message_id="new", body="Report"):
        return send_message(
            self.data,
            project_id="sample",
            message_id=message_id,
            sender="author",
            recipient=recipient,
            body=body,
        )

    def cli(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(list(argv))
        return code, json.loads(output.getvalue())

    def inbox_cli(self, command, recipient, *argv):
        return self.cli(
            "collaboration", "inbox", command,
            "--data-root", str(self.data), "--project-id", "sample",
            "--recipient", recipient, *argv,
        )  # fmt: skip

    def test_full_project_accepts_another_recipient_when_acknowledged_mail_can_move(self):
        backlog = _rows("old-controller", 1000, acknowledged={0})
        self.seed(backlog)
        self.send("worker")
        stored = self.stored()
        self.assertEqual(stored[:-1], backlog[1:])
        self.assertEqual(stored[-1]["message_id"], "new")
        self.assertEqual(
            len(
                list_messages(
                    self.data, project_id="sample", recipient="old-controller", limit=999
                )
            ),
            999,
        )

    def test_project_full_reports_top_three_unread_recipients_without_writes(self):
        self.seed(
            _rows("largest", 500) + _rows("second", 300)
            + _rows("third", 150) + _rows("fourth", 50)
            + _rows("acked", 60, acknowledged=range(60))
        )
        before = self.inbox.read_bytes()
        with self.assertRaises(CollaborationRegistryError) as refused:
            self.send("worker")
        self.assertEqual(self.inbox.read_bytes(), before)
        self.assertFalse((self.directory / "inbox-archive").exists())
        self.assertEqual(refused.exception.details["top_recipients"], [
            {"recipient": "largest", "unacknowledged": 500},
            {"recipient": "second", "unacknowledged": 300},
            {"recipient": "third", "unacknowledged": 150},
        ])
        for entry in refused.exception.details["top_recipients"]:
            self.assertIn(entry["recipient"], str(refused.exception))
        command = refused.exception.details["command"]
        self.assertIn(command, str(refused.exception))
        self.assertEqual(self.cli(*shlex.split(command)[1:])[0], 0)
        self.send("worker")

    def test_more_than_fifty_acknowledged_rows_are_compacted(self):
        self.seed(_rows("acked", 200, acknowledged=range(200)) + _rows("worker", 930))
        self.send("controller")
        self.assertEqual(len(self.stored()), 1000)
        self.assertEqual(len(list((self.directory / "inbox-archive").glob("*.json"))), 131)

    def test_concurrent_process_sends_compact_without_lost_messages(self):
        self.seed(_rows("worker", 1000, acknowledged={0, 1}))
        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(2)
        processes = [context.Process(
            target=_concurrent_send, args=(self.data, barrier, message_id)
        ) for message_id in ("concurrent-one", "concurrent-two")]
        for process in processes:
            process.start()
        for process in processes:
            process.join(60)
            self.assertEqual(process.exitcode, 0)
        stored = self.stored()
        self.assertEqual(len(stored), 1000)
        self.assertTrue({"concurrent-one", "concurrent-two"}.issubset(
            {row["message_id"] for row in stored}
        ))
        self.assertEqual(self.archived_file("worker-0")["message_id"], "worker-0")
        self.assertEqual(self.archived_file("worker-1")["message_id"], "worker-1")

    def test_a_full_recipient_archives_its_oldest_acknowledged_message(self):
        rows = _rows("controller", 1000, acknowledged={3, 7})
        self.seed(rows)
        self.send("controller")
        ids = [row["message_id"] for row in self.stored()]
        self.assertEqual(len(ids), 1000)
        self.assertNotIn("controller-3", ids)
        self.assertIn("controller-7", ids)
        self.assertIn("new", ids)
        self.assertEqual(self.archived_file("controller-3"), rows[3])

    def test_a_recipient_with_only_unacknowledged_messages_is_refused(self):
        self.seed(_rows("controller", 1000) + _rows("worker", 1, acknowledged={0}))
        before = self.inbox.read_bytes()
        with self.assertRaises(CollaborationRegistryError) as refused:
            self.send("controller")
        message = str(refused.exception)
        self.assertIn("recipient controller", message)
        self.assertIn("1000 unacknowledged", message)
        self.assertEqual(
            refused.exception.details["top_recipients"],
            [{"recipient": "controller", "unacknowledged": 1000}],
        )
        self.assertEqual(self.inbox.read_bytes(), before)
        self.assertFalse((self.directory / "inbox-archive").exists())

        command = refused.exception.details["command"]
        self.assertIn(command, message)
        program, *argv = shlex.split(command)
        self.assertEqual(program, "continuity")
        code, _ = self.cli(*argv)
        self.assertEqual(code, 0)
        self.send("controller")
        self.assertIn("new", [row["message_id"] for row in self.stored()])

    def test_archived_messages_stay_readable(self):
        rows = _rows("controller", 1000, acknowledged={0})
        self.seed(rows)
        self.send("controller")

        code, listed = self.inbox_cli("list", "controller", "--archived")
        self.assertEqual(code, 0)
        self.assertEqual(listed["messages"], [rows[0]])
        retried = send_message(
            self.data,
            project_id="sample",
            message_id="controller-0",
            sender="author",
            recipient="controller",
            body="Review",
        )
        self.assertEqual(retried, rows[0])
        self.assertEqual(
            acknowledge(
                self.data,
                project_id="sample",
                recipient="controller",
                message_id="controller-0",
            ),
            rows[0],
        )
        with self.assertRaisesRegex(CollaborationRegistryError, "not in this"):
            acknowledge(
                self.data,
                project_id="sample",
                recipient="worker",
                message_id="controller-0",
            )

    def test_list_and_status_warn_from_eighty_percent(self):
        self.seed(_rows("controller", 799) + _rows("worker", 100, acknowledged=range(100)))
        _, listed = self.inbox_cli("list", "controller")
        self.assertNotIn("retention_warnings", listed)
        self.assertNotIn(
            "retention_warnings", unread_summary(self.data, project_id="sample")
        )

        self.send("controller")
        _, listed = self.inbox_cli("list", "controller")
        [warning] = listed["retention_warnings"]
        self.assertEqual(warning["recipient"], "controller")
        self.assertEqual(warning["unacknowledged"], 800)
        self.assertEqual(warning["limit"], 1000)
        self.assertIn("inbox ack", warning["command"])
        _, unread = self.inbox_cli("unread", "controller")
        self.assertEqual(unread["retention_warnings"], [warning])
        self.assertEqual(
            handoff_view(self.data, "sample")["observed"]["inbox"]["retention_warnings"][0][
                "recipient"
            ],
            "controller",
        )
        for operation, parameters in (
            ("inbox.list", {"recipient": "controller"}),
            ("handoff.show", {}),
        ):
            value = execute(
                operation, parameters, project_id="sample", data_root=str(self.data)
            )
            brief = render(value, format="brief")
            self.assertIn("800/1000 unacknowledged", json.dumps(brief))

    def test_mcp_inbox_list_warns_from_eighty_percent(self):
        self.seed(_rows("controller", 800))
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "continuity_inbox",
                "arguments": {
                    "root": str(self.root),
                    "action": "list",
                    "recipient": "controller",
                },
            },
        }
        result = subprocess.run(
            [sys.executable, "-m", "continuity_plane.codex_mcp_server"],
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
            env={**os.environ, "CONTINUITY_DATA_ROOT": str(self.data)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        content = json.loads(result.stdout)["result"]["structuredContent"]
        self.assertEqual(content["retention_warnings"][0]["unacknowledged"], 800)

    def test_acknowledged_messages_leave_early_so_older_releases_can_read(self):
        # Releases up to 0.1.0a54 reject an inbox holding more than 1000 messages.
        self.seed(
            _rows("worker", 600, acknowledged=range(600)) + _rows("old-controller", 400)
        )
        self.send("controller")
        ids = [row["message_id"] for row in self.stored()]
        self.assertEqual(len(ids), 1000)
        self.assertNotIn("worker-0", ids)
        self.assertIn("worker-1", ids)
        self.assertEqual(self.archived_file("worker-0")["recipient"], "worker")

    def test_one_send_compacts_to_the_older_reader_limits(self):
        self.seed(
            _rows("worker", 30, acknowledged=range(30))
            + _rows("old-controller", 999)
        )
        self.send("controller")
        self.assertLessEqual(len(self.stored()), 1000)
        self.assertLessEqual(self.inbox.stat().st_size, 4 * 1024 * 1024)

    def test_old_reader_accepts_every_document_written_by_new_sender(self):
        body = "x" * 2048
        self.seed(
            _rows("worker", 900, acknowledged=range(900), body=body)
            + _rows("old-controller", 100, body=body)
        )
        self.send("worker")

        # Simulate the count and byte guards in releases through 0.1.0a54.
        raw = self.inbox.read_bytes()
        self.assertLessEqual(len(raw), 4 * 1024 * 1024)
        document = json.loads(raw)
        self.assertLessEqual(len(document["messages"]), 1000)

    def test_an_inbox_larger_than_four_mib_stays_readable(self):
        body = "x" * 2048
        self.seed(
            _rows("old-controller", 1000, acknowledged=range(1000), body=body)
            + _rows("worker", 900, body=body)
        )
        self.assertGreater(self.inbox.stat().st_size, 4 * 1024 * 1024)
        self.send("controller")
        self.assertEqual(
            len(list_messages(self.data, project_id="sample", recipient="controller")),
            1,
        )

    def test_send_never_writes_an_inbox_it_could_not_read(self):
        self.seed(_rows("controller", 3))
        before = self.inbox.read_bytes()
        with patch.object(collaboration_inbox, "INBOX_SEND_BYTES", len(before) + 10):
            with self.assertRaisesRegex(CollaborationRegistryError, "storage limit"):
                self.send("worker")
        self.assertEqual(self.inbox.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
