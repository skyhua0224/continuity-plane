"""Lifecycle operations for local collaboration task cards."""

from __future__ import annotations

import copy
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    CollaborationRegistryError,
    _ID_RE,
    _ASSIGNEE_RE,
    _atomic_write,
    _ledger_path,
    _load_ledger,
    _locked,
    _now,
    _project_dir,
    _record_change,
    _validate_task,
    default_data_root,
)

_CLOSE_STATUS = {
    "stale": "superseded",
    "duplicate": "superseded",
    "obsolete": "superseded",
    "wont-do": "rejected",
}
_ENDED = {"completed", "merged", "superseded", "rejected"}
_ARCHIVE_RE = re.compile(r"^archive/tasks-(\d{4}-\d{2})\.jsonl$")


def _root(data_root: Path | str | None) -> Path:
    return Path(data_root) if data_root is not None else default_data_root()


def _validate_actor(actor: str | None) -> str:
    if not isinstance(actor, str) or _ASSIGNEE_RE.fullmatch(actor) is None:
        raise CollaborationRegistryError("actor must be a valid stable assignee")
    return actor


def _validate_reason(reason: str) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise CollaborationRegistryError("reason must be non-empty")
    if len(reason) > 4096:
        raise CollaborationRegistryError("reason is too long")
    return reason.strip()


def _controller_authorized(root: Path, project_id: str, actor: str, token: str | None) -> bool:
    from .controller_lease import active_owner, require

    if active_owner(root, project_id) != actor:
        return False
    require(root, project_id, actor, token)
    return True


def _authorize_card(
    root: Path,
    project_id: str,
    task: dict[str, Any],
    details: dict[str, Any],
    *,
    actor: str,
    controller_token: str | None,
    controller_only: bool = False,
) -> str:
    actor = _validate_actor(actor)
    if actor == "owner":
        return "owner"
    if _controller_authorized(root, project_id, actor, controller_token):
        return "controller-lease"
    if not controller_only and details.get("created_by") == actor:
        return "recorded-creator"
    if controller_only:
        raise CollaborationRegistryError(
            "archive and bulk task operations require the active controller lease holder or actor owner"
        )
    raise CollaborationRegistryError(
        "task operation requires the active controller lease holder, recorded creator, or actor owner"
    )


def _task_in(ledger: dict[str, Any], task_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    task = next((item for item in ledger.get("tasks", []) if item.get("task_id") == task_id), None)
    if task is None:
        return None
    return task, ledger.setdefault("task_details", {}).setdefault(task_id, {})


def _require_task(ledger: dict[str, Any], task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    found = _task_in(ledger, task_id)
    if found is None:
        raise CollaborationRegistryError("task_id does not exist")
    return found


def close_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    kind: str,
    reason: str,
    actor: str,
    controller_token: str | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Close one card with an audited lifecycle reason."""
    if kind not in _CLOSE_STATUS:
        raise CollaborationRegistryError("kind must be stale, duplicate, wont-do, or obsolete")
    reason = _validate_reason(reason)
    root = _root(data_root)
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task, details = _require_task(ledger, task_id)
        authority = _authorize_card(
            root,
            project_id,
            task,
            details,
            actor=actor,
            controller_token=controller_token,
        )
        binding = ledger.get("execution_bindings", {}).get(task_id, {})
        if binding.get("status") == "running":
            raise CollaborationRegistryError(
                "cannot close a running card; stop the worker first with `continuity worker stop`"
            )
        if task["status"] in _ENDED:
            raise CollaborationRegistryError("only an open task can be closed")
        at = _now()
        record = {
            "kind": kind,
            "reason": reason,
            "by": actor,
            "at": at,
            "previous_status": task["status"],
        }
        if batch_id is not None:
            record["batch_id"] = batch_id
        details["close"] = record
        details["close_history"] = details.get("close_history", []) + [copy.deepcopy(record)]
        task["status"] = _CLOSE_STATUS[kind]
        task["blocked_reason"] = None
        task["updated_at"] = at
        _validate_task(task)
        ledger["updated_at"] = at
        _atomic_write(path, ledger)
        _record_change(
            root,
            project_id,
            "task.closed",
            task_id,
            kind=kind,
            reason=reason,
            status=task["status"],
            previous_status=record["previous_status"],
            actor=actor,
            authority=authority,
            **({"batch_id": batch_id} if batch_id else {}),
        )
    try:
        from .controller_wake import supersede_task_wakes

        supersede_task_wakes(
            root, project_id, task_id, superseded_by=f"task-close:{kind}"
        )
    except (OSError, ValueError):
        pass
    return task


def reopen_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    reason: str,
    actor: str,
    controller_token: str | None = None,
) -> dict[str, Any]:
    """Reopen a superseded or rejected card while retaining its close history."""
    reason = _validate_reason(reason)
    root = _root(data_root)
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task, details = _require_task(ledger, task_id)
        authority = _authorize_card(
            root,
            project_id,
            task,
            details,
            actor=actor,
            controller_token=controller_token,
        )
        if task["status"] not in {"superseded", "rejected"}:
            raise CollaborationRegistryError("only superseded or rejected tasks can be reopened")
        at = _now()
        previous_status = task["status"]
        task["status"] = "queued"
        task["updated_at"] = at
        task["blocked_reason"] = None
        details.pop("verdict_corrections", None)
        details.pop("last_verdict_error", None)
        details.setdefault("reopen_history", []).append(
            {"reason": reason, "by": actor, "at": at, "previous_status": previous_status}
        )
        _validate_task(task)
        ledger["updated_at"] = at
        _atomic_write(path, ledger)
        _record_change(
            root,
            project_id,
            "task.reopened",
            task_id,
            reason=reason,
            status="queued",
            previous_status=previous_status,
            actor=actor,
            authority=authority,
        )
        return task


def _parse_cutoff(value: str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?d", value.strip(), re.I):
        return datetime.now(UTC) - timedelta(days=float(value[:-1]))
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise CollaborationRegistryError("updated_before or ended_before must be Nd or timezone-bearing ISO-8601") from exc
    if parsed.tzinfo is None:
        raise CollaborationRegistryError("date filters require a timezone")
    return parsed


def _archive_file(project_dir: Path, month: str) -> Path:
    return project_dir / "archive" / f"tasks-{month}.jsonl"


def _archive_candidates(
    ledger: dict[str, Any],
    *,
    task_ids: list[str] | None,
    ended_before: str | None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    cutoff = _parse_cutoff(ended_before)
    wanted = set(task_ids or [])
    if len(wanted) != len(task_ids or []):
        raise CollaborationRegistryError("task_ids must be unique")
    if any(_ID_RE.fullmatch(item) is None for item in wanted):
        raise CollaborationRegistryError("task_id is invalid")
    selected = []
    for task in ledger.get("tasks", []):
        if wanted and task["task_id"] not in wanted:
            continue
        if task["status"] not in _ENDED:
            if wanted and task["task_id"] in wanted:
                raise CollaborationRegistryError("only completed, merged, superseded, or rejected tasks can be archived")
            continue
        updated = datetime.fromisoformat(task["updated_at"].replace("Z", "+00:00"))
        if cutoff is not None and updated > cutoff:
            continue
        selected.append((task, ledger.get("task_details", {}).get(task["task_id"], {})))
    missing = wanted - {task["task_id"] for task, _ in selected}
    archived = ledger.get("archived_tasks") or {}
    already = sorted(task_id for task_id in missing if task_id in archived)
    if already and len(already) == len(missing):
        raise CollaborationRegistryError(
            "already archived: "
            + ", ".join(f"{t} ({archived[t].get('archived_at', '?')[:19]})" for t in already)
            + "; read them with task show or task list --archived",
            failed_gate="already_archived",
            archived=already,
        )
    if missing:
        detail = [
            f"{t} (already archived {archived[t].get('archived_at', '?')[:19]})" if t in archived else t
            for t in sorted(missing)
        ]
        raise CollaborationRegistryError(
            "requested task does not exist or does not match ended_before: " + ", ".join(detail)
        )
    return selected


def _archive_record(task: dict[str, Any], details: dict[str, Any], archived_at: str, archived_by: str, batch_id: str) -> dict[str, Any]:
    return {
        "task": copy.deepcopy(task),
        "details": copy.deepcopy(details),
        "archived_at": archived_at,
        "archived_by": archived_by,
        "batch_id": batch_id,
    }


def archive_tasks(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_ids: list[str] | None = None,
    ended_before: str | None = None,
    apply: bool = False,
    actor: str,
    controller_token: str | None = None,
) -> dict[str, Any]:
    """Preview or archive ended cards into a monthly append-only JSONL file."""
    root = _root(data_root)
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        if not task_ids and ended_before is None:
            raise CollaborationRegistryError("archive requires task_ids or ended_before")
        selected = _archive_candidates(ledger, task_ids=task_ids, ended_before=ended_before)
        if not selected:
            return {"apply": apply, "count": 0, "ids": [], "titles": [], "bytes": 0, "written": False}
        for task, details in selected:
            _authorize_card(
                root,
                project_id,
                task,
                details,
                actor=actor,
                controller_token=controller_token,
                controller_only=True,
            )
        archived_at = _now()
        batch_id = uuid.uuid4().hex
        month = archived_at[:7]
        target = _archive_file(_project_dir(root, project_id), month)
        records = [_archive_record(task, details, archived_at, actor, batch_id) for task, details in selected]
        encoded = [json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records]
        preview = {
            "apply": apply,
            "count": len(selected),
            "ids": [task["task_id"] for task, _ in selected],
            "titles": [task["title"] for task, _ in selected],
            "bytes": sum(len(line.encode("utf-8")) for line in encoded),
            "batch_id": batch_id,
            "written": False,
        }
        if not apply:
            return preview
        target.parent.mkdir(parents=True, exist_ok=True)
        with _locked(target):
            with target.open("a", encoding="utf-8") as stream:
                for line in encoded:
                    stream.write(line)
                stream.flush()
                import os

                os.fsync(stream.fileno())
        index = ledger.setdefault("archived_tasks", {})
        relative = str(target.relative_to(_project_dir(root, project_id)))
        for task, task_details in selected:
            index[task["task_id"]] = {
                "status": task["status"],
                "archived_at": archived_at,
                "file": relative,
                "title": task["title"],
                **(
                    {"milestone_id": task_details["milestone_id"]}
                    if task_details.get("milestone_id")
                    else {}
                ),
            }
        ids = {task["task_id"] for task, _ in selected}
        ledger["tasks"] = [task for task in ledger["tasks"] if task["task_id"] not in ids]
        details = ledger.setdefault("task_details", {})
        for task_id in ids:
            details.pop(task_id, None)
            ledger.setdefault("execution_bindings", {}).pop(task_id, None)
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        _record_change(
            root,
            project_id,
            "task.archived",
            None,
            batch_id=batch_id,
            count=len(selected),
            # The archive file holds the full list; keep the event small.
            task_ids=preview["ids"][:50],
            task_ids_truncated=len(selected) > 50,
            actor=actor,
        )
        preview["written"] = True
        return preview


def _read_archive_record(project_dir: Path, entry: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    relative = entry.get("file")
    if not isinstance(relative, str) or _ARCHIVE_RE.fullmatch(relative) is None:
        return None
    path = project_dir / relative
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("task", {}).get("task_id") == task_id:
                    task = dict(record["task"])
                    task["archived"] = True
                    task["details"] = record.get("details", {})
                    task["archived_at"] = record.get("archived_at")
                    task["archived_by"] = record.get("archived_by")
                    task["batch_id"] = record.get("batch_id")
                    return task
    except OSError:
        return None
    return None


def find_task(data_root: Path | str | None, *, project_id: str, task_id: str) -> dict[str, Any] | None:
    """Find a live task or recover an archived task through its compact index."""
    root = _root(data_root)
    ledger = _load_ledger(root, project_id)
    task = next((item for item in ledger.get("tasks", []) if item.get("task_id") == task_id), None)
    if task is not None:
        return task
    entry = ledger.get("archived_tasks", {}).get(task_id)
    if isinstance(entry, dict):
        return _read_archive_record(_project_dir(root, project_id), entry, task_id)
    return None


def list_archived_tasks(data_root: Path | str | None, *, project_id: str, query: str | None = None) -> list[dict[str, Any]]:
    ledger = _load_ledger(_root(data_root), project_id)
    rows = []
    needle = query.casefold() if query else None
    for task_id, entry in ledger.get("archived_tasks", {}).items():
        if needle and needle not in str(entry.get("title", "")).casefold():
            continue
        rows.append({"task_id": task_id, "archived": True, **entry})
    rows.sort(key=lambda row: (row.get("archived_at", ""), row["task_id"]), reverse=True)
    return rows


def _bulk_matches(ledger: dict[str, Any], *, status: str | None, assignee: str | None, lane_id: str | None, updated_before: str | None, query: str | None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    cutoff = _parse_cutoff(updated_before)
    needle = query.casefold() if query else None
    selected = []
    for task in ledger.get("tasks", []):
        details = ledger.get("task_details", {}).get(task["task_id"], {})
        if status and task["status"] != status:
            continue
        if assignee and task.get("assignee") != assignee:
            continue
        if lane_id and task.get("lane_id") != lane_id:
            continue
        updated = datetime.fromisoformat(task["updated_at"].replace("Z", "+00:00"))
        if cutoff is not None and updated > cutoff:
            continue
        if needle and needle not in (task.get("title", "") + "\n" + str(details.get("body", ""))).casefold():
            continue
        selected.append((task, details))
    return selected


def bulk_close(
    data_root: Path | str | None,
    *,
    project_id: str,
    status: str | None = None,
    assignee: str | None = None,
    lane_id: str | None = None,
    updated_before: str | None = None,
    query: str | None = None,
    kind: str,
    reason: str,
    apply: bool = False,
    actor: str,
    controller_token: str | None = None,
) -> dict[str, Any]:
    """Preview or close a filtered set of cards as one audited batch."""
    if status is not None and status not in {"queued", "active", "blocked", "ready-for-review", "dispatched"}:
        raise CollaborationRegistryError("bulk close status must select an open task status")
    reason = _validate_reason(reason)
    if kind not in _CLOSE_STATUS:
        raise CollaborationRegistryError("kind must be stale, duplicate, wont-do, or obsolete")
    root = _root(data_root)
    ledger = _load_ledger(root, project_id)
    selected = _bulk_matches(
        ledger,
        status=status,
        assignee=assignee,
        lane_id=lane_id,
        updated_before=updated_before,
        query=query,
    )
    if not apply:
        _validate_actor(actor)
        if actor != "owner" and not _controller_authorized(root, project_id, actor, controller_token):
            raise CollaborationRegistryError("bulk close requires the active controller lease holder or actor owner")
        return {
            "apply": False,
            "count": len(selected),
            "ids": [task["task_id"] for task, _ in selected],
            "titles": [task["title"] for task, _ in selected],
            "batch_id": uuid.uuid4().hex,
            "written": False,
        }
    batch_id = uuid.uuid4().hex
    closed = []
    for task, _ in selected:
        closed.append(
            close_task(
                root,
                project_id=project_id,
                task_id=task["task_id"],
                kind=kind,
                reason=reason,
                actor=actor,
                controller_token=controller_token,
                batch_id=batch_id,
            )
        )
    _record_change(
        root,
        project_id,
        "task.bulk-closed",
        None,
        batch_id=batch_id,
        count=len(closed),
        task_ids=[task["task_id"] for task in closed],
        actor=actor,
        kind=kind,
    )
    return {
        "apply": True,
        "count": len(closed),
        "ids": [task["task_id"] for task in closed],
        "titles": [task["title"] for task in closed],
        "batch_id": batch_id,
        "written": True,
    }

