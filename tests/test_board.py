"""`continuity board`: the data model and the Textual screens."""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane.board import BoardModel
from continuity_plane.collaboration_registry import (
    _atomic_write,
    _ledger_path,
    _load_ledger,
    add_task,
    register_project,
)

HAS_TEXTUAL = importlib.util.find_spec("textual") is not None


class Fixture:
    def make(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        patcher = mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("CONTINUITY_PROJECT_ID", "CONTINUITY_TASK_ID", "CONTINUITY_ASSIGNEE"):
            os.environ.pop(key, None)
        for project in ("alpha", "beta"):
            (self.tmp / project).mkdir()
            register_project(self.data, project_id=project, control_root=self.tmp / project)
        self.card("alpha", "fix-parser", "Fix the parser", assignee="worker")
        self.card("alpha", "old-idea", "An idea nobody picked up")
        self.card("alpha", "write-docs", "Write the docs")
        self.card("beta", "beta-card", "Beta work")

    def card(self, project, task_id, title, assignee=None):
        add_task(self.data, project_id=project, task_id=task_id, lane_id="lane", mode="patch",
                 priority="p1", title=title, objective=title, next_action="Do it",
                 exit_criteria=["done"], assignee=assignee, body=f"Body of {task_id}", actor="ctl")

    def set_status(self, project, task_id, status):
        ledger = _load_ledger(self.data, project)
        next(t for t in ledger["tasks"] if t["task_id"] == task_id)["status"] = status
        _atomic_write(_ledger_path(self.data, project), ledger)


class BoardModelTest(Fixture, unittest.TestCase):
    def setUp(self):
        self.make()
        self.model = BoardModel(self.data)
        self.model.load("alpha")

    def test_projects_rows_and_filters(self):
        self.assertEqual(self.model.projects(), ["alpha", "beta"])
        self.assertEqual({r["task_id"] for r in self.model.rows("open")}, {"fix-parser", "old-idea", "write-docs"})
        self.assertEqual({r["task_id"] for r in self.model.rows("queued")}, {"old-idea", "write-docs"})
        self.assertEqual([r["task_id"] for r in self.model.rows("all", query="parser")], ["fix-parser"])

    def test_owner_actions_go_through_the_apis(self):
        self.set_status("alpha", "fix-parser", "ready-for-review")
        self.model.refresh()
        self.model.accept("fix-parser")
        self.model.close("old-idea", "stale", "nobody picked it up")
        self.model.refresh()
        statuses = {t["task_id"]: t["status"] for t in self.model.ledger["tasks"]}
        self.assertEqual(statuses["fix-parser"], "completed")
        self.assertEqual(statuses["old-idea"], "superseded")
        self.model.reopen("old-idea", "back on the list")
        self.model.refresh()
        self.assertEqual({t["task_id"]: t["status"] for t in self.model.ledger["tasks"]}["old-idea"], "queued")
        self.assertEqual(self.model.cycle_priority("write-docs"), "p2")

    def test_bulk_preview_writes_nothing_until_applied(self):
        preview = self.model.bulk_close(status="queued", updated_before=None, query=None, assignee=None,
                                        kind="stale", reason="cleanup", apply=False)
        self.assertEqual(preview["count"], 2)
        self.model.refresh()
        self.assertEqual(len(self.model.rows("queued")), 2)
        self.model.bulk_close(status="queued", updated_before=None, query=None, assignee=None,
                              kind="stale", reason="cleanup", apply=True)
        self.model.refresh()
        self.assertEqual(self.model.rows("queued"), [])

    def test_goal_milestones_archive_and_detail(self):
        self.model.set_goal("Ship a stable parser")
        self.model.add_milestone("parser", "Parser")
        self.model.refresh()
        self.model.set_milestone("fix-parser", "parser")
        self.model.refresh()
        self.assertEqual(self.model.goals["goal"]["title"], "Ship a stable parser")
        self.assertEqual(self.model.milestone_progress()[0]["total"], 1)
        detail = self.model.detail("fix-parser")
        self.assertEqual(detail["milestone"], "parser")
        self.assertIn("Body of fix-parser", detail["body"])
        self.model.close("old-idea", "obsolete", "replaced")
        self.model.archive(["old-idea"], apply=True)
        self.model.refresh()
        self.assertEqual(self.model.counts()["archived"], 1)


class BoardCommandTest(unittest.TestCase):
    def test_non_tty_exits_before_starting_tui(self):
        from argparse import Namespace
        from unittest.mock import patch

        from continuity_plane.board import TTY_HINT, command

        with patch("continuity_plane.board.sys.stdin", io.StringIO("")), patch(
            "continuity_plane.board.sys.stdout", io.StringIO()
        ), patch("continuity_plane.board.sys.stderr", io.StringIO()) as stderr, patch(
            "continuity_plane.board.BoardModel", side_effect=AssertionError("TUI must not start")
        ):
            self.assertEqual(command(Namespace(data_root=None, project_id=None)), 2)
        self.assertIn(TTY_HINT, stderr.getvalue())

    def test_tty_path_starts_tui(self):
        from argparse import Namespace
        from unittest.mock import patch

        from continuity_plane.board import command

        with patch("continuity_plane.board.sys.stdin.isatty", return_value=True), patch(
            "continuity_plane.board.sys.stdout.isatty", return_value=True
        ), patch("continuity_plane.board.sys.stderr.isatty", return_value=True), patch("continuity_plane.board_app.BoardApp") as app:
            self.assertEqual(command(Namespace(data_root=None, project_id="alpha")), 0)
        app.return_value.run.assert_called_once_with()

    def _start_board_on_pty(self):
        """Start the board on a fresh PTY and wait until the TUI has drawn."""
        import pty
        import select

        master_fd, slave_fd = pty.openpty()
        root = tempfile.mkdtemp(prefix="board-pty-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, root, True)
        command = (
            "from argparse import Namespace; "
            "from continuity_plane.board import command; "
            f"raise SystemExit(command(Namespace(data_root={root!r}, project_id=None)))"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", command],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave_fd)
        drawn = 0
        deadline = time.monotonic() + 20
        while drawn < 512 and time.monotonic() < deadline and process.poll() is None:
            ready, _, _ = select.select([master_fd], [], [], 0.2)
            if ready:
                try:
                    drawn += len(os.read(master_fd, 65536))
                except OSError:
                    break
        if process.poll() is not None or drawn < 512:
            os.close(master_fd)
            process.kill()
            process.wait()
            self.fail(f"board did not start on the PTY (rc={process.returncode}, bytes={drawn})")
        return process, master_fd

    def _assert_exits_with_error(self, process, seconds=5):
        try:
            return_code = process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            self.fail("board kept running after its terminal went away")
        self.assertEqual(return_code, 1)

    @unittest.skipUnless(HAS_TEXTUAL and os.name == "posix", "requires Textual on POSIX")
    def test_running_board_exits_after_pty_master_closes(self):
        process, master_fd = self._start_board_on_pty()
        os.close(master_fd)
        self._assert_exits_with_error(process)

    @unittest.skipUnless(HAS_TEXTUAL and os.name == "posix", "requires Textual on POSIX")
    def test_running_board_exits_on_sighup(self):
        import signal

        process, master_fd = self._start_board_on_pty()
        self.addCleanup(os.close, master_fd)
        process.send_signal(signal.SIGHUP)
        self._assert_exits_with_error(process)

@unittest.skipUnless(HAS_TEXTUAL, "textual is not installed (pip install 'continuity-plane[tui]')")
class BoardAppTest(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.make()

    def app(self, project="alpha"):
        from continuity_plane.board_app import BoardApp

        return BoardApp(BoardModel(self.data), project_id=project)

    async def test_screens_filters_and_actions(self):
        from textual.widgets import DataTable, Input, ListView, Static

        app = self.app()
        async with app.run_test(size=(160, 48)) as pilot:
            projects = app.query_one("#projects", ListView)
            self.assertEqual(len(projects.children), 2)
            table = app.query_one("#cards", DataTable)
            self.assertEqual(table.row_count, 3)
            self.assertIn("No goal yet", str(app.query_one("#goal", Static).render()))
            await pilot.press("3")
            self.assertEqual(table.row_count, 2)
            await pilot.press("0")
            self.assertEqual(table.row_count, 3)
            # Close the selected card through the form.
            selected = app.selected_id()
            await pilot.press("c")
            await pilot.pause()
            app.screen.query_one("#f-reason", Input).value = "duplicate of another card"
            await pilot.click("#ok")
            await pilot.pause()
            status = {t["task_id"]: t["status"] for t in _load_ledger(self.data, "alpha")["tasks"]}[selected]
            self.assertEqual(status, "superseded")

    async def test_bulk_close_previews_then_applies(self):
        from textual.widgets import Input

        app = self.app()
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.press("B")
            await pilot.pause()
            app.screen.query_one("#f-days", Input).value = ""
            app.screen.query_one("#f-reason", Input).value = "cleanup"
            await pilot.click("#ok")
            await pilot.pause()
            self.assertIn("Close 2 cards", str(app.screen.form_title))
            queued = [t for t in _load_ledger(self.data, "alpha")["tasks"] if t["status"] == "queued"]
            self.assertEqual(len(queued), 2, "nothing changes before the confirmation")
            await pilot.click("#ok")
            await pilot.pause()
            queued = [t for t in _load_ledger(self.data, "alpha")["tasks"] if t["status"] == "queued"]
            self.assertEqual(queued, [])

    async def test_a_large_ledger_starts_quickly(self):
        ledger = _load_ledger(self.data, "alpha")
        template = dict(ledger["tasks"][0])
        for index in range(3000):
            ledger["tasks"].append({**template, "task_id": f"bulk-{index:04}", "title": f"Synthetic card {index}",
                                    "status": "completed" if index % 3 else "queued"})
        _atomic_write(_ledger_path(self.data, "alpha"), ledger)
        from textual.widgets import DataTable

        started = time.monotonic()
        app = self.app()
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            elapsed = time.monotonic() - started
            self.assertGreater(app.query_one("#cards", DataTable).row_count, 900)
            await pilot.press("0")
            self.assertEqual(app.query_one("#cards", DataTable).row_count, 3003)
        print(f"\n3,003-card ledger: board ready in {elapsed:.2f}s")
        self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
