"""Controller amendments for a card, and their delivery to its running worker.

A running worker cannot read stdin, but it calls Continuity MCP tools
while it works. An amendment is stored on the card; the next tool reply for
that card carries the undelivered amendments, so a controller can steer the
worker mid-run without starting a second job.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

MAX_AMENDMENTS = 16
MAX_AMENDMENT_CHARS = 1000
MAX_DELIVERY_ITEMS = 4
MAX_DELIVERY_CHARS = 3000

INSTRUCTION = (
    "The controller changed the requirements for this card; "
    "read and apply these before continuing"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _data(data_root) -> Path:
    from .collaboration_registry import default_data_root

    return Path(data_root or default_data_root())


def _ledger(data_root, project_id) -> dict:
    from .collaboration_registry import _load_ledger

    return _load_ledger(_data(data_root), project_id)


def _details(ledger: dict, task_id: str) -> dict:
    return (ledger.get("task_details") or {}).get(task_id) or {}


def running_job(data_root, project_id, task_id, ledger=None) -> str | None:
    """The job currently bound to the card, or None when no job is running."""
    from .execution_lifecycle import job_id_of

    if ledger is None:
        ledger = _ledger(data_root, project_id)
    binding = (ledger.get("execution_bindings") or {}).get(task_id) or {}
    if binding.get("status") != "running":
        return None
    return job_id_of(binding.get("attempt_id") or "") or None


def _card(ledger: dict, task_id: str) -> dict | None:
    return next(
        (task for task in ledger.get("tasks", []) if task.get("task_id") == task_id),
        None,
    )


def _pending(amendments: list[dict]) -> list[dict]:
    return [item for item in amendments if not item.get("delivered_at")]


def amend(
    data_root=None,
    *,
    project_id,
    task_id,
    text,
    actor=None,
) -> dict:
    """Append a numbered amendment to a card and record a task.amended change."""
    from .collaboration_registry import (
        _atomic_write,
        _ledger_path,
        _locked,
        _now as registry_now,
        _record_change,
    )

    text = text if isinstance(text, str) else ""
    text = text.strip()
    if not text:
        raise ValueError("amendment text is required")
    if len(text) > MAX_AMENDMENT_CHARS:
        raise ValueError(
            f"amendment text exceeds {MAX_AMENDMENT_CHARS} characters; "
            "split it into separate amendments"
        )
    actor = actor or os.environ.get("CONTINUITY_ASSIGNEE") or "operator"
    data = _data(data_root)
    path = _ledger_path(data, project_id)
    with _locked(path):
        ledger = _ledger(data, project_id)
        if _card(ledger, task_id) is None:
            raise ValueError(f"task_id {task_id} does not exist in project {project_id}")
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        amendments = list(details.get("amendments") or [])
        number = max((int(item.get("n") or 0) for item in amendments), default=0) + 1
        record = {
            "n": number,
            "text": text,
            "actor": actor,
            "at": _now(),
            "delivered_to_job": None,
            "delivered_at": None,
        }
        details["amendments"] = (amendments + [record])[-MAX_AMENDMENTS:]
        ledger["updated_at"] = registry_now()
        _atomic_write(path, ledger)
        binding = (ledger.get("execution_bindings") or {}).get(task_id) or {}
        from .execution_lifecycle import job_id_of

        job_id = (
            job_id_of(binding.get("attempt_id") or "")
            if binding.get("status") == "running"
            else None
        )
    _record_change(
        data,
        project_id,
        "task.amended",
        task_id,
        amendment=number,
        actor=actor,
        text=text,
        pending_job=job_id,
    )
    value = {
        "status": "amended",
        "project_id": project_id,
        "task_id": task_id,
        "amendment": record,
        "pending_job": job_id,
    }
    if job_id:
        value["delivery"] = (
            f"pending for running job {job_id}; it arrives with the worker's "
            "next Continuity tool call"
        )
    else:
        value["delivery"] = "no running job; the amendment stays undelivered"
        value["resume_command"] = (
            f"continuity worker resume --project-id {project_id} "
            f"--task-id {task_id} --background"
        )
        value["next"] = [value["resume_command"]]
    return value


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _delivery_items(amendments: list[dict]) -> list[dict]:
    """Undelivered amendments bounded for one tool reply."""
    selected = []
    used = 0
    for item in _pending(amendments)[:MAX_DELIVERY_ITEMS]:
        room = MAX_DELIVERY_CHARS - used
        if room < 40 and selected:
            break
        text = _clip(str(item.get("text") or ""), max(40, room))
        selected.append(
            {
                "n": item.get("n"),
                "text": text,
                "actor": item.get("actor"),
                "at": item.get("at"),
            }
        )
        used += len(text)
    return selected


def deliver(data_root, project_id, task_id, job_id) -> dict:
    """Return and mark the card's undelivered amendments for one running job."""
    from .collaboration_registry import _atomic_write, _ledger_path, _locked

    if not job_id:
        return {}
    data = _data(data_root)
    path = _ledger_path(data, project_id)
    delivered_at = _now()
    with _locked(path):
        ledger = _ledger(data, project_id)
        if _card(ledger, task_id) is None:
            return {}
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        amendments = list(details.get("amendments") or [])
        selected = _delivery_items(amendments)
        if not selected:
            return {}
        chosen = {item["n"] for item in selected}
        for item in amendments:
            if item.get("n") in chosen and not item.get("delivered_at"):
                item["delivered_to_job"] = job_id
                item["delivered_at"] = delivered_at
        details["amendments"] = amendments
        _atomic_write(path, ledger)
    return {
        "amendments": selected,
        "amendment_instruction": INSTRUCTION,
    }


def deliver_from_environment(value, project_id=None):
    """Attach unread board posts and undelivered amendments to a tool reply."""
    from .collaboration_registry import load_task_record

    task_id = os.environ.get("CONTINUITY_TASK_ID")
    env_project = os.environ.get("CONTINUITY_PROJECT_ID")
    if not task_id or not env_project:
        return value
    if project_id is not None and project_id != env_project:
        return value
    try:
        record = load_task_record(
            _data(None), project_id=env_project, task_id=task_id
        )
        if record is None:
            return value
        ledger = {
            "tasks": [record["task"]],
            "task_details": {task_id: record["details"]},
            "execution_bindings": {task_id: record["execution_binding"]},
        }
        job_id = running_job(None, env_project, task_id, ledger=ledger)
        env_job = os.environ.get("CONTINUITY_JOB_ID")
        if not job_id or (env_job and env_job != job_id):
            return value
        delivered = (
            deliver(None, env_project, task_id, job_id)
            if _pending(record["details"].get("amendments") or [])
            else {}
        )
    except (OSError, ValueError):
        return value
    from .worker_board import deliver as deliver_board

    try:
        posts = deliver_board(
            None,
            project_id=env_project,
            task_id=task_id,
            job_id=job_id,
            ledger=ledger,
        )
    except (OSError, ValueError):
        posts = {}
    if not delivered and not posts:
        return value
    base = value if isinstance(value, dict) else {"result": value}
    return {**base, **delivered, **posts}


def reply_text(value: dict) -> str:
    """The visible amendment and board blocks prepended to a brief reply."""
    blocks = []
    amendments = value.get("amendments")
    if isinstance(amendments, list) and amendments:
        lines = [str(value.get("amendment_instruction") or INSTRUCTION)]
        for item in amendments:
            lines.append(
                f"#{item.get('n')} {item.get('at') or ''} {item.get('actor') or ''}: "
                f"{item.get('text') or ''}"
            )
        blocks.append("\n".join(lines))
    posts = value.get("board_posts")
    if isinstance(posts, list) and posts:
        from .worker_board import INSTRUCTION as BOARD_INSTRUCTION

        lines = [str(value.get("board_instruction") or BOARD_INSTRUCTION)]
        for item in posts:
            author = item.get("author") or {}
            lines.append(
                f"#{item.get('seq')} {item.get('at') or ''} "
                f"{author.get('assignee') or '?'}"
                f"[{author.get('task_id') or 'controller'}]: {item.get('text') or ''}"
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n\n" if blocks else ""


def continuation_block(data_root, project_id, task_id) -> str:
    """Undelivered amendments for a resumed attempt's continuation text."""
    ledger = _ledger(data_root, project_id)
    pending = _pending(_details(ledger, task_id).get("amendments") or [])
    selected = _delivery_items(pending)
    if not selected:
        return ""
    lines = [INSTRUCTION + ":"]
    for item in selected:
        lines.append(f"#{item.get('n')} {item.get('text')}")
    remainder = len(pending) - len(selected)
    if remainder > 0:
        lines.append(f"({remainder} more amendments remain; read them with task show)")
    return "\n".join(lines)


def report_lines(data_root, project_id, task_id) -> str:
    """`worker report` lines listing amendments and their delivery state."""
    amendments = _details(_ledger(data_root, project_id), task_id).get("amendments") or []
    if not amendments:
        return ""
    pending = len(_pending(amendments))
    lines = [f"amendments={len(amendments)} pending={pending}"]
    for item in amendments[-8:]:
        if item.get("delivered_at"):
            state = (
                f"delivered_to_job={item.get('delivered_to_job')} "
                f"delivered_at={item.get('delivered_at')}"
            )
        else:
            state = "pending"
        text = _clip(str(item.get("text") or "").replace("\n", " "), 240)
        lines.append(
            f"amendment #{item.get('n')} at {item.get('at')} by {item.get('actor')} "
            f"{state}: {text}"
        )
    return "".join(line + "\n" for line in lines)

