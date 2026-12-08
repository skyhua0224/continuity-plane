"""Structured project goals and milestone progress.

Goals are project metadata.  The file is deliberately separate from the task
ledger so a goal update cannot rewrite cards, while milestone progress always
comes from the current ledger projection.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _ID_RE,
    _locked,
    _load_ledger,
    _now,
    _record_change,
    default_data_root,
    project_data_dir,
)


SCHEMA_VERSION = "context.project-goals/v1alpha1"
GOAL_STATUSES = {"active", "achieved", "dropped"}
MILESTONE_STATUSES = {"planned", "active", "done", "dropped"}
CARD_COUNTS = {
    "done": {"completed", "merged"},
    "in_progress": {"active", "dispatched", "ready-for-review", "blocked"},
    "queued": {"queued"},
    "closed": {"superseded", "rejected"},
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T.*)?$")


def _path(data_root: Path | str | None, project_id: str) -> Path:
    return project_data_dir(data_root or default_data_root(), project_id) / "goals.json"


def _empty() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "goal": None,
        "milestones": [],
    }


def _text(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise CollaborationRegistryError(f"{field} must be a string")
    if not allow_empty and not value.strip():
        raise CollaborationRegistryError(f"{field} must not be empty")
    if len(value.encode("utf-8")) > 8192:
        raise CollaborationRegistryError(f"{field} is too long")
    if any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise CollaborationRegistryError(f"{field} contains a control character")
    return value


def _criteria(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise CollaborationRegistryError("success_criteria must be a list")
    result = [_text(item, "success_criteria item") for item in value]
    if len(result) != len(set(result)):
        raise CollaborationRegistryError("success_criteria must contain unique values")
    return result


def _target_date(value: Any) -> str | None:
    if value is None:
        return None
    value = _text(value, "target_date")
    if _DATE_RE.fullmatch(value) is None:
        raise CollaborationRegistryError("target_date must be an ISO date or timestamp")
    return value


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CollaborationRegistryError(f"goals document is unreadable: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise CollaborationRegistryError("goals document schema is unsupported")
    if type(value.get("revision")) is not int or value["revision"] < 0:
        raise CollaborationRegistryError("goals revision is invalid")
    if value.get("goal") is not None:
        _validate_goal(value["goal"])
    milestones = value.get("milestones")
    if not isinstance(milestones, list):
        raise CollaborationRegistryError("milestones must be a list")
    for milestone in milestones:
        _validate_milestone(milestone)
    if len({item["milestone_id"] for item in milestones}) != len(milestones):
        raise CollaborationRegistryError("milestone_id must be unique")
    return value


def _validate_goal(goal: Any) -> dict[str, Any]:
    if not isinstance(goal, dict):
        raise CollaborationRegistryError("goal must be an object or null")
    expected = {
        "title",
        "description",
        "success_criteria",
        "status",
        "updated_at",
        "updated_by",
    }
    if set(goal) != expected:
        raise CollaborationRegistryError("goal fields are invalid")
    _text(goal["title"], "goal.title")
    _text(goal["description"], "goal.description", allow_empty=True)
    _criteria(goal["success_criteria"])
    if goal["status"] not in GOAL_STATUSES:
        raise CollaborationRegistryError("goal.status is invalid")
    _text(goal["updated_at"], "goal.updated_at")
    _text(goal["updated_by"], "goal.updated_by")
    return goal


def _validate_milestone(milestone: Any) -> dict[str, Any]:
    if not isinstance(milestone, dict):
        raise CollaborationRegistryError("milestone must be an object")
    expected = {
        "milestone_id",
        "title",
        "description",
        "order",
        "status",
        "target_date",
        "created_at",
        "updated_at",
    }
    if set(milestone) != expected:
        raise CollaborationRegistryError("milestone fields are invalid")
    if _ID_RE.fullmatch(milestone["milestone_id"]) is None:
        raise CollaborationRegistryError("milestone_id is invalid")
    _text(milestone["title"], "milestone.title")
    _text(milestone["description"], "milestone.description", allow_empty=True)
    if type(milestone["order"]) is not int:
        raise CollaborationRegistryError("milestone.order must be an integer")
    if milestone["status"] not in MILESTONE_STATUSES:
        raise CollaborationRegistryError("milestone.status is invalid")
    _target_date(milestone["target_date"])
    _text(milestone["created_at"], "milestone.created_at")
    _text(milestone["updated_at"], "milestone.updated_at")
    return milestone


def _actor(actor: str | None) -> str:
    value = actor or os.environ.get("CONTINUITY_ASSIGNEE") or os.environ.get("CONTINUITY_CONTROLLER")
    if not value or not isinstance(value, str):
        raise CollaborationRegistryError("goal writes require --actor")
    return value


def _authorize(data_root, project_id: str, actor: str | None, controller_token: str | None) -> str:
    value = _actor(actor)
    if value == "owner":
        return value
    from .controller_lease import active_owner, require

    if active_owner(data_root, project_id) != value:
        raise CollaborationRegistryError(
            "goal writes require actor owner or the active controller lease holder",
            failed_gate="authorization",
        )
    try:
        require(data_root, project_id, value, controller_token)
    except (ValueError, OSError) as exc:
        raise CollaborationRegistryError(str(exc), failed_gate="authorization") from exc
    return value


def _revision(doc: dict[str, Any], expected_revision: int | None) -> None:
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision != doc["revision"]
    ):
        raise CollaborationRegistryError(
            f"goals changed since revision {expected_revision}; current revision is {doc['revision']}",
            expected_revision=expected_revision,
            current_revision=doc["revision"],
        )


def show_goals(data_root: Path | str | None, project_id: str) -> dict[str, Any]:
    """Read the complete project goal document."""
    return copy.deepcopy(_load(_path(data_root, project_id)))


def milestone_exists(data_root: Path | str | None, project_id: str, milestone_id: str) -> bool:
    if milestone_id == "none":
        return True
    return any(item["milestone_id"] == milestone_id for item in show_goals(data_root, project_id)["milestones"])


def _write(data_root, project_id, doc, *, event, actor, milestone_id=None) -> dict[str, Any]:
    doc["revision"] += 1
    _atomic_write(_path(data_root, project_id), doc)
    _record_change(
        Path(data_root or default_data_root()),
        project_id,
        event,
        None,
        actor=actor,
        revision=doc["revision"],
        **({"milestone_id": milestone_id} if milestone_id else {}),
    )
    return copy.deepcopy(doc)


def set_goal(
    data_root: Path | str | None,
    project_id: str,
    *,
    title: str,
    description: str = "",
    success_criteria: list[str] | None = None,
    status: str = "active",
    actor: str | None = None,
    expected_revision: int | None = None,
    controller_token: str | None = None,
) -> dict[str, Any]:
    actor = _authorize(data_root, project_id, actor, controller_token)
    _text(title, "goal.title")
    _text(description, "goal.description", allow_empty=True)
    if status not in GOAL_STATUSES:
        raise CollaborationRegistryError("goal.status is invalid")
    criteria = _criteria(success_criteria or [])
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        _revision(doc, expected_revision)
        doc["goal"] = {
            "title": title,
            "description": description,
            "success_criteria": criteria,
            "status": status,
            "updated_at": _now(),
            "updated_by": actor,
        }
        return _write(data_root, project_id, doc, event="goal.updated", actor=actor)


def add_milestone(
    data_root: Path | str | None,
    project_id: str,
    *,
    milestone_id: str,
    title: str,
    description: str = "",
    order: int | None = None,
    status: str = "planned",
    target_date: str | None = None,
    actor: str | None = None,
    expected_revision: int | None = None,
    controller_token: str | None = None,
) -> dict[str, Any]:
    actor = _authorize(data_root, project_id, actor, controller_token)
    if _ID_RE.fullmatch(milestone_id) is None:
        raise CollaborationRegistryError("milestone_id is invalid")
    _text(title, "milestone.title")
    _text(description, "milestone.description", allow_empty=True)
    if status not in MILESTONE_STATUSES:
        raise CollaborationRegistryError("milestone.status is invalid")
    if order is not None and type(order) is not int:
        raise CollaborationRegistryError("milestone.order must be an integer")
    target_date = _target_date(target_date)
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        _revision(doc, expected_revision)
        if any(item["milestone_id"] == milestone_id for item in doc["milestones"]):
            raise CollaborationRegistryError("milestone_id already exists")
        next_order = max((item["order"] for item in doc["milestones"]), default=-1) + 1
        now = _now()
        doc["milestones"].append(
            {
                "milestone_id": milestone_id,
                "title": title,
                "description": description,
                "order": next_order if order is None else order,
                "status": status,
                "target_date": target_date,
                "created_at": now,
                "updated_at": now,
            }
        )
        doc["milestones"].sort(key=lambda item: (item["order"], item["milestone_id"]))
        return _write(
            data_root,
            project_id,
            doc,
            event="milestone.updated",
            actor=actor,
            milestone_id=milestone_id,
        )


def update_milestone(
    data_root: Path | str | None,
    project_id: str,
    *,
    milestone_id: str,
    title: str | None = None,
    description: str | None = None,
    status: str | None = None,
    target_date: str | None = None,
    order: int | None = None,
    actor: str | None = None,
    expected_revision: int | None = None,
    controller_token: str | None = None,
) -> dict[str, Any]:
    actor = _authorize(data_root, project_id, actor, controller_token)
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        _revision(doc, expected_revision)
        milestone = next((item for item in doc["milestones"] if item["milestone_id"] == milestone_id), None)
        if milestone is None:
            raise CollaborationRegistryError("milestone_id does not exist")
        if title is not None:
            milestone["title"] = _text(title, "milestone.title")
        if description is not None:
            milestone["description"] = _text(description, "milestone.description", allow_empty=True)
        if status is not None:
            if status not in MILESTONE_STATUSES:
                raise CollaborationRegistryError("milestone.status is invalid")
            milestone["status"] = status
        if target_date is not None:
            milestone["target_date"] = _target_date(target_date)
        if order is not None:
            if type(order) is not int:
                raise CollaborationRegistryError("milestone.order must be an integer")
            milestone["order"] = order
        milestone["updated_at"] = _now()
        doc["milestones"].sort(key=lambda item: (item["order"], item["milestone_id"]))
        return _write(
            data_root,
            project_id,
            doc,
            event="milestone.updated",
            actor=actor,
            milestone_id=milestone_id,
        )


def _card_rows(ledger: dict[str, Any]) -> list[tuple[str | None, str]]:
    rows = []
    details = ledger.get("task_details") or {}
    for task in ledger.get("tasks", []):
        rows.append((details.get(task.get("task_id"), {}).get("milestone_id"), task.get("status")))
    archived = ledger.get("archived_tasks", {})
    if isinstance(archived, dict):
        archived = list(archived.values())
    if isinstance(archived, list):
        for item in archived:
            if not isinstance(item, dict):
                continue
            detail = item.get("details") if isinstance(item.get("details"), dict) else item
            rows.append((item.get("milestone_id") or detail.get("milestone_id"), item.get("status")))
    return rows


def _counts(rows: list[tuple[str | None, str]]) -> dict[str, int]:
    result = {key: 0 for key in CARD_COUNTS}
    for _milestone_id, status in rows:
        for key, statuses in CARD_COUNTS.items():
            if status in statuses:
                result[key] += 1
                break
    return result


def progress(
    data_root: Path | str | None, project_id: str, *, ledger: dict[str, Any] | None = None
) -> dict[str, Any]:
    doc = show_goals(data_root, project_id)
    rows = _card_rows(
        ledger
        if ledger is not None
        else _load_ledger(Path(data_root or default_data_root()), project_id)
    )
    result = []
    for milestone in doc["milestones"]:
        milestone_rows = [row for row in rows if row[0] == milestone["milestone_id"]]
        counts = _counts(milestone_rows)
        total = counts["done"] + counts["in_progress"] + counts["queued"]
        result.append(
            {
                **copy.deepcopy(milestone),
                "counts": counts,
                "total": total,
                "done_fraction": f"{counts['done']}/{total}",
            }
        )
    unassigned_rows = [row for row in rows if row[0] is None]
    unassigned_counts = _counts(unassigned_rows)
    milestone_counts = {item["milestone_id"]: item["counts"] for item in result}
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": doc["revision"],
        "goal": copy.deepcopy(doc["goal"]),
        "milestones": result,
        "milestone_counts": milestone_counts,
        "unassigned": {"counts": unassigned_counts, "total": sum(unassigned_counts.values())},
        "unassigned_count": sum(unassigned_counts.values()),
    }


def goal_line(
    data_root, project_id: str, *, ledger: dict[str, Any] | None = None
) -> str | None:
    value = progress(data_root, project_id, ledger=ledger)
    goal = value.get("goal")
    if not goal:
        return None
    active = next((item for item in value["milestones"] if item["status"] == "active"), None)
    if active is None:
        return f"Goal: {goal['title']}"
    counts = active["counts"]
    return f"Goal: {goal['title']} · milestone: {active['title']} ({counts['done']}/{active['total']})"


def brief(value: dict[str, Any]) -> str:
    """Render the compact plain-text goal/progress view used by the CLI."""
    lines = []
    goal = value.get("goal")
    if goal:
        lines.append(f"Goal: {goal['title']} [{goal['status']}]")
    else:
        lines.append("Goal: (none)")
    for milestone in value.get("milestones", []):
        counts = milestone.get("counts", {key: 0 for key in CARD_COUNTS})
        total = milestone.get("total", counts["done"] + counts["in_progress"] + counts["queued"])
        done = counts["done"]
        filled = round(20 * done / total) if total else 0
        lines.append(
            f"{milestone['milestone_id']} {milestone['title']} "
            f"[{('#' * filled) + ('.' * (20 - filled))}] {done}/{total} "
            f"done={counts['done']} active={counts['in_progress']} queued={counts['queued']} closed={counts['closed']}"
        )
    unassigned = value.get("unassigned", {}).get("counts", {})
    lines.append(
        "unassigned: "
        + ", ".join(f"{key}={unassigned.get(key, 0)}" for key in CARD_COUNTS)
    )
    return "\n".join(lines)


def import_master(path: Path | str, *, data_root=None, project_id=None, actor=None, apply=False, expected_revision=None, controller_token=None) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    headings = [(len(match.group(1)), match.group(2).strip()) for match in re.finditer(r"^(#{1,6})\s+(.+?)\s*$", text, re.MULTILINE)]
    title = next((heading for level, heading in headings if level == 1), None)
    if not title:
        raise CollaborationRegistryError("MASTER.md must contain a first-level heading")
    markers = ("目标", "goal", "里程碑", "milestone")
    section = next(((index, level) for index, (level, heading) in enumerate(headings) if any(marker in heading.casefold() for marker in markers)), None)
    milestones = []
    if section:
        index, level = section
        for child_level, child_title in headings[index + 1 :]:
            if child_level <= level:
                break
            if child_level == level + 1:
                milestone_id = re.sub(r"[^a-z0-9]+", "-", child_title.casefold()).strip("-") or f"milestone-{len(milestones) + 1}"
                milestones.append({"milestone_id": milestone_id[:128], "title": child_title, "description": "", "order": len(milestones), "status": "planned", "target_date": None})
    preview = {"title": title, "milestones": milestones, "source": str(path), "applied": False}
    if apply:
        if not project_id:
            raise CollaborationRegistryError("--project-id is required with --apply")
        set_goal(data_root, project_id, title=title, actor=actor, expected_revision=expected_revision, controller_token=controller_token)
        current = show_goals(data_root, project_id)
        for milestone in milestones:
            add_milestone(data_root, project_id, actor=actor, expected_revision=current["revision"], **{key: value for key, value in milestone.items() if key not in {"created_at", "updated_at"}})
            current = show_goals(data_root, project_id)
        preview["applied"] = True
        preview["result"] = current
    return preview
