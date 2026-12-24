"""Data and actions behind ``continuity board``; no terminal UI code here.

The board reads one project's ledger once per refresh and acts through the same
functions as the CLI (update_task, task_lifecycle, goals), as the human owner.
The Textual screens live in ``board_app`` so this module imports without the
optional ``tui`` extra.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    _load_ledger,
    default_data_root,
    list_projects,
    update_task,
)

ACTOR = "owner"
OPEN_STATUSES = frozenset({"queued", "active", "dispatched", "blocked", "ready-for-review"})
FILTERS = {
    "open": OPEN_STATUSES,
    "review": frozenset({"ready-for-review"}),
    "queued": frozenset({"queued"}),
    "blocked": frozenset({"blocked"}),
    "all": None,
}
PRIORITIES = ("p0", "p1", "p2", "p3")
CLOSE_KINDS = ("stale", "duplicate", "wont-do", "obsolete")
INSTALL_HINT = (
    "continuity board needs the optional terminal UI: "
    "pipx inject continuity-plane textual  (or pip install 'continuity-plane[tui]')"
)
TTY_HINT = (
    "continuity board requires stdin, stdout and stderr to be terminals; use "
    "continuity web, continuity status, or continuity owner panel for non-interactive access"
)


class BoardModel:
    """One project at a time: cards, goal and milestones, and the owner's actions."""

    def __init__(self, data_root: Path | str | None = None) -> None:
        self.data_root = Path(data_root) if data_root else default_data_root()
        self.project_id: str | None = None
        self.ledger: dict[str, Any] = {"tasks": [], "task_details": {}}
        self.goals: dict[str, Any] = {"goal": None, "milestones": []}

    # ------------------------------------------------------------- reading

    def projects(self) -> list[str]:
        return sorted(p["project_id"] for p in list_projects(self.data_root))

    def load(self, project_id: str) -> None:
        from . import goals

        self.project_id = project_id
        self.ledger = _load_ledger(self.data_root, project_id)
        self.goals = goals.show_goals(self.data_root, project_id)

    def refresh(self) -> None:
        if self.project_id:
            self.load(self.project_id)

    def _details(self, task_id: str) -> dict[str, Any]:
        return (self.ledger.get("task_details") or {}).get(task_id) or {}

    def counts(self) -> dict[str, int]:
        result = {name: 0 for name in FILTERS}
        for task in self.ledger.get("tasks", []):
            result["all"] += 1
            for name, statuses in FILTERS.items():
                if statuses is not None and task["status"] in statuses:
                    result[name] += 1
        result["archived"] = len(self.ledger.get("archived_tasks") or {})
        return result

    def milestone_progress(self) -> list[dict[str, Any]]:
        from .goals import _card_rows, _counts

        rows = _card_rows(self.ledger)
        result = []
        for milestone in self.goals.get("milestones") or []:
            counts = _counts([r for r in rows if r[0] == milestone["milestone_id"]])
            total = counts["done"] + counts["in_progress"] + counts["queued"]
            result.append({**milestone, "counts": counts, "total": total})
        return result

    def rows(self, status_filter: str = "open", query: str = "", milestone: str | None = None) -> list[dict[str, Any]]:
        statuses = FILTERS[status_filter]
        needle = query.casefold().strip()
        out = []
        for task in self.ledger.get("tasks", []):
            if statuses is not None and task["status"] not in statuses:
                continue
            details = self._details(task["task_id"])
            if milestone and details.get("milestone_id") != milestone:
                continue
            if needle and needle not in (task["task_id"] + " " + task.get("title", "")).casefold():
                continue
            verdict_val = None
            verdict_obj = details.get("verdict")
            if isinstance(verdict_obj, dict) and verdict_obj.get("verdict"):
                verdict_val = verdict_obj.get("verdict")
            elif details.get("reviews"):
                latest = details["reviews"][-1]
                if isinstance(latest, dict):
                    verdict_val = latest.get("verdict")
            out.append(
                {
                    "task_id": task["task_id"],
                    "title": task.get("title", ""),
                    "status": task["status"],
                    "assignee": task.get("assignee") or "",
                    "priority": task.get("priority", ""),
                    "updated": (task.get("updated_at") or "")[:16].replace("T", " "),
                    "milestone": details.get("milestone_id") or "",
                    "writing_warnings": len(details.get("writing_warnings") or []),
                    "verdict": verdict_val or "",
                }
            )
        out.sort(key=lambda r: r["updated"], reverse=True)
        return out

    def detail(self, task_id: str) -> dict[str, Any]:
        from .review_binding import review_state
        from .verification_gate import completion_gaps, stamp

        task = next((t for t in self.ledger.get("tasks", []) if t["task_id"] == task_id), None)
        if task is None:
            return {}
        details = self._details(task_id)
        body = (details.get("body") or "").splitlines()
        report = (details.get("report") or {}).get("text") or ""
        try:
            review = review_state(self.data_root, self.project_id, task, details)
        except Exception:  # a review lookup must never break the board
            review = None
        return {
            "task": task,
            "milestone": details.get("milestone_id"),
            "body": "\n".join(body[:30]),
            "report_headings": [line for line in report.splitlines() if line.startswith("#")][:12],
            "stamp": stamp(task, details)["summary"],
            "gaps": completion_gaps(task, details),
            "review": review,
            "check_changes": (details.get("check_changes") or [{}])[-1].get("files") or [],
            "writing_warnings": list(details.get("writing_warnings") or []),
            "close": details.get("close"),
        }

    # ------------------------------------------------------------- actions

    def accept(self, task_id: str) -> dict[str, Any]:
        return update_task(
            self.data_root, project_id=self.project_id, task_id=task_id,
            status="completed", result="Accepted by the owner from the board", actor=ACTOR,
        )

    def cycle_priority(self, task_id: str) -> str:
        task = next(t for t in self.ledger["tasks"] if t["task_id"] == task_id)
        current = task.get("priority", "p1")
        new = PRIORITIES[(PRIORITIES.index(current) + 1) % len(PRIORITIES)] if current in PRIORITIES else "p1"
        update_task(self.data_root, project_id=self.project_id, task_id=task_id, priority=new, actor=ACTOR)
        return new

    def set_milestone(self, task_id: str, milestone_id: str | None) -> None:
        update_task(
            self.data_root, project_id=self.project_id, task_id=task_id,
            milestone_id=milestone_id or "none", actor=ACTOR,
        )

    def close(self, task_id: str, kind: str, reason: str) -> dict[str, Any]:
        from .task_lifecycle import close_task

        return close_task(self.data_root, project_id=self.project_id, task_id=task_id,
                          kind=kind, reason=reason, actor=ACTOR)

    def reopen(self, task_id: str, reason: str) -> dict[str, Any]:
        from .task_lifecycle import reopen_task

        return reopen_task(self.data_root, project_id=self.project_id, task_id=task_id,
                           reason=reason, actor=ACTOR)

    def archive(self, task_ids: list[str] | None = None, ended_before: str | None = None, apply: bool = False) -> dict[str, Any]:
        from .task_lifecycle import archive_tasks

        return archive_tasks(self.data_root, project_id=self.project_id, task_ids=task_ids,
                             ended_before=ended_before, apply=apply, actor=ACTOR)

    def bulk_close(self, *, status: str | None, updated_before: str | None, query: str | None,
                   assignee: str | None, kind: str, reason: str, apply: bool) -> dict[str, Any]:
        from .task_lifecycle import bulk_close

        return bulk_close(self.data_root, project_id=self.project_id, status=status or None,
                          assignee=assignee or None, lane_id=None, updated_before=updated_before or None,
                          query=query or None, kind=kind, reason=reason, apply=apply, actor=ACTOR)

    def set_goal(self, title: str) -> None:
        from .goals import set_goal

        set_goal(self.data_root, self.project_id, title=title, actor=ACTOR)

    def add_milestone(self, milestone_id: str, title: str) -> None:
        from .goals import add_milestone

        add_milestone(self.data_root, self.project_id, milestone_id=milestone_id, title=title, actor=ACTOR)


def command(args) -> int:
    # Textual reads stdin and draws on stderr; stdout must stay visible too.
    if not all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        print(TTY_HINT, file=sys.stderr)
        return 2
    try:
        import textual  # noqa: F401
    except ImportError:
        print(INSTALL_HINT, file=sys.stderr)
        return 2
    from .board_app import BoardApp

    app = BoardApp(BoardModel(args.data_root), project_id=args.project_id)
    try:
        app.run()
    except (EOFError, BrokenPipeError):
        return 1
    if getattr(app, "terminal_lost", False) is True:
        # The terminal is gone; flushing it at interpreter exit would fail with status 120.
        devnull = os.open(os.devnull, os.O_WRONLY)
        for fd in (1, 2):
            os.dup2(devnull, fd)
        os.close(devnull)
    code = app.return_code
    return code if isinstance(code, int) else 0
