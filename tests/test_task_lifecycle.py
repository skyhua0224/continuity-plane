from __future__ import annotations

import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _empty_ledger,
    _ledger_path,
    _load_ledger,
    _locked,
    _now,
    add_task,
    dependencies_ready,
    list_tasks,
)
from continuity_plane.task_lifecycle import (
    archive_tasks,
    bulk_close,
    close_task,
    find_task,
    reopen_task,
)


def _add(root: Path, task_id: str, *, actor: str = "creator") -> None:
    add_task(
        root,
        project_id="demo",
        task_id=task_id,
        lane_id="main",
        mode="cleanup",
        priority="p1",
        title=f"Title {task_id}",
        objective="Objective",
        next_action="Next",
        exit_criteria=["Done"],
        body=f"Body {task_id}",
        actor=actor,
    )


class TaskLifecycleTests(unittest.TestCase):
    def test_close_kinds_running_refusal_and_reopen(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for task_id in ("stale", "duplicate", "obsolete", "wont-do"):
                _add(root, task_id)
            for task_id, kind in (
                ("stale", "stale"),
                ("duplicate", "duplicate"),
                ("obsolete", "obsolete"),
                ("wont-do", "wont-do"),
            ):
                task = close_task(
                    root,
                    project_id="demo",
                    task_id=task_id,
                    kind=kind,
                    reason="test",
                    actor="creator",
                )
                self.assertEqual(task["status"], "rejected" if kind == "wont-do" else "superseded")
            reopened = reopen_task(
                root,
                project_id="demo",
                task_id="stale",
                reason="test reopen",
                actor="creator",
            )
            self.assertEqual(reopened["status"], "queued")
            self.assertEqual(len(_load_ledger(root, "demo")["task_details"]["stale"]["close_history"]), 1)
            with _locked(_ledger_path(root, "demo")):
                ledger = _load_ledger(root, "demo")
                ledger.setdefault("execution_bindings", {})["duplicate"] = {"status": "running"}
                _atomic_write(_ledger_path(root, "demo"), ledger)
            with self.assertRaisesRegex(CollaborationRegistryError, "worker stop"):
                close_task(
                    root,
                    project_id="demo",
                    task_id="duplicate",
                    kind="stale",
                    reason="running",
                    actor="creator",
                )

    def test_archive_preview_apply_show_and_dependency(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            _add(root, "dependency")
            _add(root, "consumer")
            with _locked(_ledger_path(root, "demo")):
                ledger = _load_ledger(root, "demo")
                ledger["tasks"][0]["status"] = "completed"
                ledger["tasks"][0]["dependencies"] = []
                ledger["tasks"][0]["updated_at"] = _now()
                ledger["tasks"][1]["dependencies"] = ["dependency"]
                _atomic_write(_ledger_path(root, "demo"), ledger)
            preview = archive_tasks(
                root, project_id="demo", task_ids=["dependency"], actor="owner"
            )
            self.assertFalse(preview["written"])
            self.assertTrue(_ledger_path(root, "demo").exists())
            applied = archive_tasks(
                root, project_id="demo", task_ids=["dependency"], actor="owner", apply=True
            )
            self.assertTrue(applied["written"])
            archived = find_task(root, project_id="demo", task_id="dependency")
            self.assertTrue(archived["archived"])
            self.assertTrue(dependencies_ready(list_tasks(root, project_id="demo")[0], _load_ledger(root, "demo")))
            archive_file = root / "projects" / "demo" / _load_ledger(root, "demo")["archived_tasks"]["dependency"]["file"]
            self.assertEqual(len(archive_file.read_text(encoding="utf-8").splitlines()), 1)

    def test_bulk_preview_apply_and_authorization(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            _add(root, "one")
            _add(root, "two")
            with self.assertRaisesRegex(CollaborationRegistryError, "requires"):
                close_task(root, project_id="demo", task_id="one", kind="stale", reason="x", actor="worker")
            preview = bulk_close(
                root,
                project_id="demo",
                status="queued",
                kind="obsolete",
                reason="bulk",
                actor="owner",
            )
            self.assertFalse(preview["written"])
            applied = bulk_close(
                root,
                project_id="demo",
                status="queued",
                kind="obsolete",
                reason="bulk",
                actor="owner",
                apply=True,
            )
            self.assertEqual(applied["count"], 2)
            self.assertTrue(applied["batch_id"])
            ledger = _load_ledger(root, "demo")
            for task_id in ("one", "two"):
                self.assertEqual(ledger["task_details"][task_id]["close"]["batch_id"], applied["batch_id"])

    def test_two_thousand_card_archive_is_bounded(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "projects" / "demo"
            project.mkdir(parents=True)
            now = (datetime.now(UTC) - timedelta(days=2)).isoformat()
            ledger = _empty_ledger()
            ledger["task_details"] = {}
            for index in range(2000):
                task_id = f"card-{index}"
                ledger["tasks"].append(
                    {
                        "schema_version": "context.task-card/v1alpha1",
                        "task_id": task_id,
                        "lane_id": "main",
                        "mode": "cleanup",
                        "priority": "p1",
                        "status": "superseded",
                        "title": task_id,
                        "objective": "objective",
                        "next_action": "next",
                        "assignee": None,
                        "worktree": None,
                        "report_policy": "silent_until_stage_complete",
                        "allowed_files": [],
                        "preauthorized_effects": [],
                        "queued_effects": [],
                        "dependencies": [],
                        "exit_criteria": ["done"],
                        "blocked_reason": None,
                        "result": None,
                        "branch": None,
                        "commit": None,
                        "verification": None,
                        "landed_commit": None,
                        "released_in": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                ledger["task_details"][task_id] = {"body": "body"}
            _atomic_write(_ledger_path(root, "demo"), ledger)
            started = time.perf_counter()
            result = archive_tasks(root, project_id="demo", ended_before="1d", actor="owner", apply=True)
            elapsed = time.perf_counter() - started
            self.assertEqual(result["count"], 2000)
            self.assertLess(elapsed, 5.0)
            print(f"2,000-card archive: {elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
