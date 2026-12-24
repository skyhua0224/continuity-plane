"""Durable controller-session wake requests and the relay that delivers them.

A worker that reaches a terminal job state only appends one local
``controller.wake-requested`` event.  It never contacts the controller host,
so provider teardown never waits for another machine.  A separate relay
claims due requests with a persistent cursor, delivers them to the registered
target (``t3 thread send`` or a command reading stdin) and journals
``controller.wake-delivered`` / ``controller.wake-failed`` with backoff.

The relay runs either on the state host or, with ``--remote``, on the
controller host: claim and report then go to the state host over SSH while
the delivery happens locally where the controller session lives.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import math
import os
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .controller_token import add_controller_token
from . import external_wait
from .collaboration_registry import (
    _atomic_write,
    _locked,
    _now,
    _record_change,
    default_data_root,
    iter_changes,
    list_projects,
    project_data_dir,
)
from .execution_lifecycle import LOST_REASONS
from .project_context import _load, _path

WAKE_TARGET_SCHEMA = "context.controller-wake-target/v1alpha1"
WAKE_REQUEST_SCHEMA = "context.controller-wake-request/v1alpha1"
WAKE_DELIVERIES_SCHEMA = "context.controller-wake-deliveries/v1alpha1"
RELAY_STATE_SCHEMA = "context.controller-wake-relay/v1alpha1"
REQUEST_EVENT = "controller.wake-requested"
DELIVERED_EVENT = "controller.wake-delivered"
FAILED_EVENT = "controller.wake-failed"
ACK_EVENT = "controller.wake-acknowledged"
SUPERSEDED_EVENT = "controller.wake-superseded"
HELD_EVENT = "controller.wake-held"
RELEASED_EVENT = "controller.wake-released"
DELIVERY_STATES = ("pending", "sent", "acknowledged", "superseded")
TARGET_TYPES = ("t3-thread", "command")
DEFAULT_CONSUMER = "controller-wake-relay"
DEFAULT_MAX_RETRY_ATTEMPTS = 30
DEFAULT_GROUP_WINDOW_SECONDS = 20.0
# No backoff may keep an idle controller waiting longer than this.
_MAX_RETRY_DELAY_SECONDS = 60.0
# A wake held for the controller thread is looked at again this often.
_HOLD_POLL_SECONDS = 20.0
# How long wakes wait for a running turn to end before they are queued anyway,
# and the longer wait when an earlier send may already sit in that queue, which
# `t3 thread show` does not list until its turn starts.
_BUSY_HOLD_SECONDS = 600.0
_UNSURE_HOLD_SECONDS = 1800.0
# The same when T3 cannot be asked at all: the first resend, then later ones.
_UNREADABLE_HOLD_SECONDS = 60.0
_UNREADABLE_AGAIN_SECONDS = 600.0
# Unread wakes sent this recently follow the target to another thread.
_REDELIVER_SECONDS = 3600.0
_SHOW_MESSAGES = 100
# A wake not among those is looked for once more before it may be sent again.
_WIDE_MESSAGES = 1000
# Reading history takes over 30 s on a slow disk, longer than a send is allowed.
_HISTORY_READ_SECONDS = 45.0
# `t3 thread` first writes itself a session into T3's database. When that fails
# (seen: `database is locked`) nothing was sent, so it is safe to try again.
_T3_SIGN_IN_ERROR = "ServerAuthSessionTokenIssueError"
_T3_SIGN_IN_TRIES = 3
# T3 CLI failures that happen before anything can reach a thread.
_T3_NOT_SENT = (
    _T3_SIGN_IN_ERROR,
    "No running T3 Code server",
    "is archived and cannot receive messages",
    "was not found in project",
)
# How long one claim is exclusive. The relay holding it starts no T3 call that
# could outlast it, so an expired claim means that relay died or lost contact.
_CLAIM_SECONDS = 90.0
# A claim that must look through history first: two reads and a send.
_CHECKED_CLAIM_SECONDS = 150.0
_CLAIM_MARGIN_SECONDS = 5.0
_CLAIM_ROW_BYTES = 128  # what a claim adds to a row in the claim response
_UNREADABLE_POLL_SECONDS = 60.0
_CLOCK_SLACK_SECONDS = 5.0
# `waiting` is left out: T3 also reports it for an idle thread with background tasks.
_BUSY_STATUSES = frozenset({"queued", "preparing", "starting", "running"})
_MAX_TERMINAL_DELIVERIES = 512
_MAX_ERROR_CHARS = 512
_MAX_GROUP_SUMMARY_CHARS = 120
_MAX_REMOTE_ERROR_CHARS = 300
# The claim response travels inside a 128 KiB remote CLI receipt whose JSON
# escaping adds roughly a tenth; 96 KiB of rows keeps it safely below that.
CLAIM_BYTE_BUDGET = 98304
_REMEMBERED_IDS = 2048
_MAX_MESSAGE_BYTES = 8192
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_THREAD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$")
_ROW_FIELDS = (
    "task_id",
    "job_id",
    "attempt_id",
    "assignee",
    "model",
    "status",
    "failure_class",
    "reason",
    "error_excerpt",
    "report_summary",
    "next_tool",
    "next_action",
    "finished_at",
    "headline",
    "usage",
)
_SET_COMMAND = (
    "continuity controller wake-target set --project-id {project} "
    "--type t3-thread --thread THREAD [--t3-executable /abs/path/t3]"
)


# An owner's answer uses the same delivery path but is not the end of a job.
OWNER_ANSWER_STATUS = "owner-answer"
# Sent at once and alone, and never listed as an unread job end.
_NOT_JOB_ENDS = frozenset({"setup-test", "running", OWNER_ANSWER_STATUS})


class WakeRelayError(ValueError):
    """A wake relay operation was refused; the message names the next step."""


class _NotSent(WakeRelayError):
    """The delivery failed before anything could reach the target."""


# ---------------------------------------------------------------------------
# Wake target registry
# ---------------------------------------------------------------------------


def _validate_target(
    target_type: str,
    *,
    thread: str | None = None,
    t3_executable: str | None = None,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    if target_type not in TARGET_TYPES:
        raise ValueError("--type must be t3-thread or command")
    if target_type == "t3-thread":
        if not isinstance(thread, str) or _THREAD_RE.fullmatch(thread) is None:
            raise ValueError(
                "--thread must be the T3 thread ID (letters, digits, _ . : / -; up to 256 characters)"
            )
        if t3_executable is not None and (
            not isinstance(t3_executable, str)
            or not t3_executable.strip()
            or len(t3_executable.encode()) > 1024
        ):
            raise ValueError("--t3-executable must be a short executable name or path")
        return {
            "schema_version": WAKE_TARGET_SCHEMA,
            "type": target_type,
            "thread": thread,
            "t3_executable": t3_executable or "t3",
            "recorded_at": _now(),
            "credentials": "host-native; no credentials are stored here",
        }
    if not isinstance(argv, list) or not argv or len(argv) > 64:
        raise ValueError("--argv-json must be a nonempty JSON string array")
    if any(
        not isinstance(item, str) or not item.strip() or len(item.encode()) > 2048
        for item in argv
    ):
        raise ValueError("--argv-json entries must be nonempty strings within 2048 bytes")
    from .vocabulary_memory import _SECRET_RE

    if any(_SECRET_RE.search(item) for item in argv):
        raise ValueError(
            "--argv-json must not carry credential assignments; the command inherits "
            "host-native authentication from the relay host"
        )
    return {
        "schema_version": WAKE_TARGET_SCHEMA,
        "type": target_type,
        "argv": list(argv),
        "recorded_at": _now(),
        "credentials": "host-native; no credentials are stored here",
    }


def store_target(document, data_root, project_id, target):
    """Update the locked context, preserving the relay cursor."""
    previous = document.get("controller_wake_target")
    document["controller_wake_target"] = target
    if not isinstance(previous, dict) or "controller_wake_since" not in document:
        # Wake for jobs that end from now on; history is not news.
        from .collaboration_registry import latest_change_cursor

        document["controller_wake_since"] = latest_change_cursor(
            Path(data_root or default_data_root()), project_id=project_id
        )
    return previous


def routing_warning(data_root, project_id):
    import shlex

    doc = _load(_path(data_root, project_id))
    lease = doc.get("controller_lease") or {}
    target = doc.get("controller_wake_target") or {}
    thread = os.environ.get(THREAD_ENV) or lease.get("wake_target")
    if target and (not thread or target.get("thread") == thread):
        return None
    args = ["continuity", "controller", "wake-relay", "setup", "--project-id", project_id]
    if thread:
        args.extend(["--thread", thread])
    if lease:
        args.extend(["--owner", lease["owner"]])
    command = shlex.join(args)
    reason = (
        f"wake target {target.get('thread', 'command')} differs from session {thread}"
        if target else "no controller wake target: worker completion will not be pushed to this session"
    )
    return {
        "configured": bool(target),
        "warning": f"{reason}. On this session's host run: {command}",
        "setup_command": command,
        "set_target_command": _SET_COMMAND.format(project=project_id),
    }


def set_target(
    data_root,
    project_id: str,
    *,
    target_type: str,
    thread: str | None = None,
    t3_executable: str | None = None,
    argv: list[str] | None = None,
    owner: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Store the project's wake target under the controller lease, if one is held."""

    from .controller_lease import _require, require, resolve_token

    target = _validate_target(
        target_type, thread=thread, t3_executable=t3_executable, argv=argv
    )
    require(data_root, project_id, owner, token)
    path = _path(data_root, project_id)
    with _locked(path):
        document = _load(path)
        _require(document, owner, resolve_token(data_root, project_id, token))
        previous = store_target(document, data_root, project_id, target)
        _atomic_write(path, document)
    _record_change(
        Path(data_root or default_data_root()),
        project_id,
        "controller.wake-target-set",
        None,
        target_type=target_type,
        **({"thread": thread} if target_type == "t3-thread" else {"argv0": argv[0]}),
        replaced=isinstance(previous, dict),
    )
    result = {"project_id": project_id, "target": target, "replaced": isinstance(previous, dict)}
    hints = [
        "continuity controller wake-relay --project-id "
        + project_id
        + " --once   # deliver what is already pending"
    ]
    if target_type == "t3-thread" and not str(target["t3_executable"]).startswith("/"):
        hints.append(
            "login services get a minimal PATH; for wake-relay service install pass "
            "--t3-executable with the absolute path of t3 (see: which t3)"
        )
    result["next_step"] = hints
    return result


def show_target(data_root, project_id: str) -> dict[str, Any]:
    value = _load(_path(data_root, project_id)).get("controller_wake_target")
    configured = isinstance(value, dict)
    return {
        "project_id": project_id,
        "configured": configured,
        "target": value if configured else None,
        "next_step": "continuity controller wake-relay --project-id "
        + project_id
        if configured
        else _SET_COMMAND.format(project=project_id)
        + "   # or --type command --argv-json '[\"prog\", \"arg\"]' (message on stdin)",
    }


def clear_target(
    data_root,
    project_id: str,
    *,
    owner: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    from .controller_lease import _require, require, resolve_token

    require(data_root, project_id, owner, token)
    path = _path(data_root, project_id)
    with _locked(path):
        document = _load(path)
        _require(document, owner, resolve_token(data_root, project_id, token))
        previous = document.pop("controller_wake_target", None)
        if previous is not None:
            _atomic_write(path, document)
    if previous is not None:
        _record_change(
            Path(data_root or default_data_root()),
            project_id,
            "controller.wake-target-cleared",
            None,
        )
    return {
        "project_id": project_id,
        "cleared": previous is not None,
        "next_step": None
        if previous is None
        else "pending wake requests stay queued; set a target again to deliver them",
    }


def _start_cursor(data_root, project_id: str) -> int:
    """Where a relay with no saved cursor begins for a project.

    - target set by this version: the event position recorded when it was set;
    - target set by an older version: its last ``controller.wake-target-set``
      event, else the present (it would otherwise replay every past job end);
    - no target yet: the beginning, so requests wait and the missing target is
      reported.
    """
    from .collaboration_registry import latest_change_cursor

    document = _load(_path(data_root, project_id))
    since = document.get("controller_wake_since")
    if type(since) is int and since >= 0:
        return since
    if not isinstance(document.get("controller_wake_target"), dict):
        return 0
    root = Path(data_root or default_data_root())
    last_set = None
    for raw in iter_changes(root, project_id=project_id, since=0):
        if raw.get("event") == "controller.wake-target-set":
            last_set = raw.get("cursor")
    if type(last_set) is int and last_set > 0:
        return last_set
    return latest_change_cursor(root, project_id=project_id)


def _target(data_root, project_id: str) -> dict[str, Any]:
    value = _load(_path(data_root, project_id)).get("controller_wake_target")
    if value is None:
        raise WakeRelayError(
            f"no controller wake target is configured for {project_id}; run: "
            + _SET_COMMAND.format(project=project_id)
        )
    if not isinstance(value, dict) or value.get("schema_version") != WAKE_TARGET_SCHEMA:
        raise WakeRelayError(
            f"the controller wake target for {project_id} is invalid; run "
            + _SET_COMMAND.format(project=project_id)
        )
    return value


# ---------------------------------------------------------------------------
# Terminal hook
# ---------------------------------------------------------------------------


def _summary_first_line(report: Any) -> str | None:
    text = report.get("text") if isinstance(report, dict) else report
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line.encode("utf-8")[:1024].decode("utf-8", "ignore")
    return None


def _next_tool(status: str, outcome: str) -> tuple[str, str]:
    """The read-only controller call that answers this wake."""

    if outcome in {"lost", "running"}:
        return "continuity_worker_jobs", "continuity_worker_jobs(project_id={project!r})"
    return "continuity_worker_report", (
        "continuity_worker_report(project_id={project!r}, task_id={task!r})"
    )


def _bounded_excerpt(value: Any) -> str | None:
    """The provider's own error, one line, bounded like the result field."""
    if not isinstance(value, str) or not value.strip():
        return None
    from .retry_policy import bound_excerpt

    return bound_excerpt(value)


def request_wake(
    data_root,
    project_id: str,
    task_id: str,
    *,
    job_id: str,
    attempt_id: str | None = None,
    assignee: str | None = None,
    status: str,
    reason: str | None = None,
    failure_class: str | None = None,
    error_excerpt: str | None = None,
    model: str | None = None,
    report: Any = None,
    finished_at: str | None = None,
    headline: str | None = None,
    event_suffix: str | None = None,
    usage: str | None = None,
    next_step: tuple[str, str] | None = None,
    commit_warning: str | None = None,
) -> dict[str, Any] | None:
    """Append one idempotent wake request without performing external I/O.

    One wake per job end; `event_suffix` names a further wake for the same job
    while it runs (a long silence or wait), which must not use up the end wake.
    """

    outcome = "lost" if reason in LOST_REASONS else status
    next_tool, next_action = next_step or _next_tool(status, outcome)
    next_action = next_action.format(project=project_id, task=task_id)
    summary = _summary_first_line(report)
    if commit_warning:
        # Part of the summary so that every relay version shows it, and first
        # because both the group line and the message cut the end.
        summary = " | ".join(filter(None, [commit_warning, summary]))
        summary = summary.encode("utf-8")[:1024].decode("utf-8", "ignore")
    event_id = f"controller-wake:{project_id}:{job_id}" + (f":{event_suffix}" if event_suffix else "")
    fields = {
        "schema_version": WAKE_REQUEST_SCHEMA,
        "event_id": event_id,
        "job_id": job_id,
        "attempt_id": attempt_id,
        "assignee": assignee,
        "model": model,
        "status": outcome,
        "failure_class": failure_class,
        "reason": reason,
        "error_excerpt": _bounded_excerpt(error_excerpt),
        "report_summary": summary,
        "next_tool": next_tool,
        "next_action": next_action,
        "finished_at": finished_at or _now(),
        "headline": headline,
        # One bounded line from the job's output (job_trace); absent when unreadable.
        "usage": usage[:240] if isinstance(usage, str) and usage.strip() else None,
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    try:
        recorded = _record_change(
            Path(data_root or default_data_root()),
            project_id,
            REQUEST_EVENT,
            task_id,
            **fields,
        )
    except (OSError, ValueError):
        # The worker must still finish.  The execution outbox can replay this
        # exact event after local registry I/O recovers.
        try:
            from .execution_outbox import enqueue

            enqueue(
                data_root, project_id, REQUEST_EVENT, task_id, **fields
            )
        except (OSError, ValueError):
            pass
        return None
    try:
        _record_wake_pending(
            data_root,
            project_id,
            {
                **fields,
                "project_id": project_id,
                "task_id": task_id,
                "wake_event_id": event_id,
                "cursor": (recorded or {}).get("cursor"),
            },
        )
    except (OSError, ValueError):
        pass
    return recorded


def request_owner_answer_wake(
    data_root,
    project_id: str,
    task_id: str | None,
    *,
    question_id: str,
    text: str,
    question: str,
    status: str,
    finished_at: str,
) -> dict[str, Any] | None:
    """Wake the controller thread with the owner's answer; nothing without a target."""
    try:
        _target(data_root, project_id)
    except (OSError, ValueError):
        return None
    from .vocabulary_memory import _SECRET_RE

    if _SECRET_RE.search(text):
        text = "The answer is not shown here because it looks like a credential."
    if _SECRET_RE.search(question):
        question = "(not shown)"
    # One line each: the relay keeps only the first line of a summary.
    return request_wake(
        data_root,
        project_id,
        task_id,
        job_id=f"question-{question_id}",
        status=OWNER_ANSWER_STATUS,
        reason=status,
        report=" ".join(text.split()),
        headline="Continuity: the owner settled a question; act on it. Question: "
        + " ".join(question.split())[:200],
        finished_at=finished_at,
        next_step=(
            "continuity_owner_questions",
            f"continuity_owner_questions(project_id={{project!r}}, question_id={question_id!r})",
        ),
    )


# ---------------------------------------------------------------------------
# Per-project wake delivery records (pending -> sent -> acknowledged | superseded)
# ---------------------------------------------------------------------------


def _deliveries_path(data_root, project_id: str) -> Path:
    return (
        project_data_dir(Path(data_root or default_data_root()), project_id)
        / "wake-deliveries.json"
    )


def _load_deliveries_unlocked(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": WAKE_DELIVERIES_SCHEMA, "records": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": WAKE_DELIVERIES_SCHEMA, "records": {}}
    if (
        not isinstance(doc, dict)
        or doc.get("schema_version") != WAKE_DELIVERIES_SCHEMA
        or not isinstance(doc.get("records"), dict)
    ):
        return {"schema_version": WAKE_DELIVERIES_SCHEMA, "records": {}}
    return doc


def _bound_deliveries(doc: dict[str, Any]) -> None:
    records: dict[str, Any] = doc["records"]
    terminal = [
        (key, rec.get("updated_at") or "")
        for key, rec in records.items()
        if isinstance(rec, dict) and rec.get("state") in {"acknowledged", "superseded"}
    ]
    if len(terminal) > _MAX_TERMINAL_DELIVERIES:
        terminal.sort(key=lambda item: item[1])
        for key, _ in terminal[: len(terminal) - _MAX_TERMINAL_DELIVERIES]:
            records.pop(key, None)


def _new_delivery_record(
    project_id: str,
    wake_event_id: str,
    row: dict[str, Any],
    *,
    now: str,
) -> dict[str, Any]:
    return {
        "wake_event_id": wake_event_id,
        "project_id": project_id,
        "task_id": row.get("task_id"),
        "job_id": row.get("job_id"),
        "attempt_id": row.get("attempt_id"),
        "assignee": row.get("assignee"),
        "model": row.get("model"),
        "job_status": row.get("status") or row.get("job_status"),
        "failure_class": row.get("failure_class"),
        "reason": row.get("reason"),
        "error_excerpt": row.get("error_excerpt"),
        "report_summary": row.get("report_summary"),
        "next_tool": row.get("next_tool"),
        "next_action": row.get("next_action"),
        "headline": row.get("headline"),
        "usage": row.get("usage"),
        "finished_at": row.get("finished_at"),
        "cursor": row.get("cursor"),
        "state": "pending",
        "created_at": now,
        "updated_at": now,
        "attempts": 0,
        "last_error": None,
        "retry_at": None,
        "exhausted": False,
        "sent_at": None,
        "cohort_id": None,
        "acknowledged_at": None,
        "acknowledged_by": None,
        "superseded_at": None,
        "superseded_by": None,
    }


def _record_wake_pending(
    data_root, project_id: str, row: dict[str, Any]
) -> dict[str, Any]:
    """Ensure a wake event has a persistent delivery record (initially pending)."""
    wake_event_id = row.get("wake_event_id") or row.get("event_id")
    if not isinstance(wake_event_id, str) or not wake_event_id:
        raise ValueError("wake_event_id is required")
    path = _deliveries_path(data_root, project_id)
    now = _now()
    status = row.get("status") or row.get("job_status")
    job_id = row.get("job_id")
    superseded_ids: list[tuple[str, str | None]] = []
    with _locked(path):
        doc = _load_deliveries_unlocked(path)
        records = doc["records"]
        existing = records.get(wake_event_id)
        if isinstance(existing, dict) and existing.get("state") in DELIVERY_STATES:
            if row.get("cursor") is not None and existing.get("cursor") is None:
                existing["cursor"] = row["cursor"]
                _atomic_write(path, doc)
            return dict(existing)
        record = _new_delivery_record(project_id, wake_event_id, row, now=now)
        records[wake_event_id] = record
        # Terminal wake for a job supersedes earlier stall/running wakes for that job.
        if job_id and status not in _NOT_JOB_ENDS:
            for other_id, other in records.items():
                if (
                    other_id != wake_event_id
                    and isinstance(other, dict)
                    and other.get("job_id") == job_id
                    and other.get("job_status") == "running"
                    and other.get("state") in {"pending", "sent"}
                ):
                    other["state"] = "superseded"
                    other["superseded_at"] = now
                    other["superseded_by"] = wake_event_id
                    other["updated_at"] = now
                    superseded_ids.append((other_id, other.get("task_id")))
        _bound_deliveries(doc)
        _atomic_write(path, doc)
    for other_id, other_task in superseded_ids:
        _journal_wake_state(
            data_root, project_id, SUPERSEDED_EVENT, other_task,
            wake_event_id=other_id, superseded_by=wake_event_id,
        )
    return record


def _journal_wake_state(
    data_root,
    project_id: str,
    event: str,
    task_id: str | None,
    *,
    wake_event_id: str,
    **extra: Any,
) -> None:
    suffix = "acknowledged" if event == ACK_EVENT else "superseded"
    try:
        _record_change(
            Path(data_root or default_data_root()),
            project_id,
            event,
            task_id,
            event_id=f"controller-wake-{suffix}:{wake_event_id}",
            wake_event_id=wake_event_id,
            **{k: v for k, v in extra.items() if v is not None},
        )
    except (OSError, ValueError):
        pass


def mark_wake_sent(
    data_root,
    project_id: str,
    wake_event_id: str,
    *,
    row: dict[str, Any] | None = None,
    attempts: int = 1,
    cohort_id: str | None = None,
    thread: str | None = None,
) -> dict[str, Any]:
    """Transition a wake delivery record from pending -> sent (idempotently)."""
    path = _deliveries_path(data_root, project_id)
    now = _now()
    with _locked(path):
        doc = _load_deliveries_unlocked(path)
        records = doc["records"]
        rec = records.get(wake_event_id)
        if not isinstance(rec, dict):
            rec = _new_delivery_record(project_id, wake_event_id, row or {}, now=now)
            records[wake_event_id] = rec
        if rec.get("state") in {"acknowledged", "superseded"}:
            return dict(rec)
        rec["state"] = "sent"
        rec["sent_at"] = rec.get("sent_at") or now
        rec["updated_at"] = now
        rec["attempts"] = max(int(rec.get("attempts") or 0), int(attempts or 1))
        rec["last_error"] = None
        rec["retry_at"] = None
        if cohort_id:
            rec["cohort_id"] = cohort_id
        if thread:
            rec["thread"] = thread
        rec.pop("moved", None)
        _atomic_write(path, doc)
        return dict(rec)


def mark_wake_failed(
    data_root,
    project_id: str,
    wake_event_id: str,
    *,
    row: dict[str, Any] | None = None,
    attempts: int = 1,
    error: str = "",
    retry_at: str | None = None,
    exhausted: bool = False,
) -> dict[str, Any] | None:
    """Update retry metadata on a pending wake delivery record."""
    path = _deliveries_path(data_root, project_id)
    now = _now()
    with _locked(path):
        doc = _load_deliveries_unlocked(path)
        records = doc["records"]
        rec = records.get(wake_event_id)
        if not isinstance(rec, dict):
            if row is None:
                return None
            rec = _new_delivery_record(project_id, wake_event_id, row, now=now)
            records[wake_event_id] = rec
        if rec.get("state") != "pending":
            return dict(rec)
        rec["attempts"] = max(int(rec.get("attempts") or 0), int(attempts or 1))
        rec["last_error"] = error[:_MAX_ERROR_CHARS] if error else None
        rec["retry_at"] = retry_at
        rec["exhausted"] = bool(exhausted)
        rec["updated_at"] = now
        _atomic_write(path, doc)
        return dict(rec)


def _transition_task_wakes(
    data_root,
    project_id: str,
    task_id: str,
    *,
    target_state: str,
    event_name: str,
    match_fn,
    apply_fn,
    extra_fn,
) -> list[dict[str, Any]]:
    path = _deliveries_path(data_root, project_id)
    if not path.exists():
        return []
    now = _now()
    changed: list[dict[str, Any]] = []
    with _locked(path):
        doc = _load_deliveries_unlocked(path)
        for rec in doc["records"].values():
            if not isinstance(rec, dict) or rec.get("task_id") != task_id:
                continue
            if rec.get("state") not in {"pending", "sent"} or rec.get("job_status") in {
                "setup-test",
                OWNER_ANSWER_STATUS,
            }:
                continue
            if not match_fn(rec):
                continue
            rec["state"] = target_state
            rec["updated_at"] = now
            apply_fn(rec, now)
            changed.append(dict(rec))
        if changed:
            _bound_deliveries(doc)
            _atomic_write(path, doc)
    for rec in changed:
        _journal_wake_state(
            data_root,
            project_id,
            event_name,
            task_id,
            wake_event_id=rec["wake_event_id"],
            job_id=rec.get("job_id"),
            **extra_fn(rec),
        )
    return changed


def acknowledge_task_wakes(
    data_root,
    project_id: str,
    task_id: str,
    *,
    job_id: str | None = None,
    include_running: bool = False,
    actor: str | None = None,
) -> list[dict[str, Any]]:
    """Mark pending/sent wake delivery records for `task_id` as acknowledged."""
    who = actor or "controller"

    def match(rec: dict[str, Any]) -> bool:
        # Reading the report of a held end must not cancel its overdue wake; a
        # resumed job or a closed card supersedes it.
        if _is_held(rec):
            return False
        return include_running or rec.get("job_status") != "running" or rec.get("job_id") == job_id

    def apply(rec: dict[str, Any], now: str) -> None:
        rec["acknowledged_at"] = now
        rec["acknowledged_by"] = who

    return _transition_task_wakes(
        data_root,
        project_id,
        task_id,
        target_state="acknowledged",
        event_name=ACK_EVENT,
        match_fn=match,
        apply_fn=apply,
        extra_fn=lambda _rec: {"actor": who},
    )


def supersede_task_wakes(
    data_root,
    project_id: str,
    task_id: str,
    *,
    superseded_by: str | None = None,
    keep_job_id: str | None = None,
) -> list[dict[str, Any]]:
    """Mark pending/sent wake delivery records for `task_id` as superseded."""

    def match(rec: dict[str, Any]) -> bool:
        return keep_job_id is None or rec.get("job_id") != keep_job_id

    def apply(rec: dict[str, Any], now: str) -> None:
        rec["superseded_at"] = now
        rec["superseded_by"] = superseded_by

    return _transition_task_wakes(
        data_root,
        project_id,
        task_id,
        target_state="superseded",
        event_name=SUPERSEDED_EVENT,
        match_fn=match,
        apply_fn=apply,
        extra_fn=lambda _rec: {"superseded_by": superseded_by},
    )


def list_wake_deliveries(
    data_root,
    project_id: str,
    *,
    states: tuple[str, ...] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return wake delivery records for a project, newest first."""
    doc = _load_deliveries_unlocked(_deliveries_path(data_root, project_id))
    rows = [
        dict(rec)
        for rec in doc["records"].values()
        if isinstance(rec, dict) and (states is None or rec.get("state") in states)
    ]
    rows.sort(
        key=lambda rec: (rec.get("finished_at") or rec.get("created_at") or "", rec.get("wake_event_id") or ""),
        reverse=True,
    )
    return rows


def unacknowledged_job_ends(
    data_root, project_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Return undelivered (pending) or unacknowledged (sent) job ends for controller surfaces."""
    rows = []
    records = list_wake_deliveries(data_root, project_id, states={"pending", "sent"})
    # Held ends need no action, so they never push others past the limit.
    records.sort(key=_is_held)
    for rec in records:
        if rec.get("job_status") in _NOT_JOB_ENDS:
            continue
        item = {
            "wake_event_id": rec["wake_event_id"],
            "task_id": rec.get("task_id"),
            "job_id": rec.get("job_id"),
            "status": rec.get("job_status"),
            "delivery_state": rec["state"],
            "finished_at": rec.get("finished_at"),
            "report_summary": rec.get("report_summary"),
            "next_tool": rec.get("next_tool"),
            "next_action": rec.get("next_action"),
        }
        if rec.get("failure_class"):
            item["failure_class"] = rec["failure_class"]
        if rec.get("last_error"):
            item["last_error"] = rec["last_error"]
        if _is_held(rec):
            item["delivery_state"] = "held"
            item["next_tool"] = None
            item["next_action"] = "none: the project queue resumes this card; do not redispatch"
            item["external_wait"] = {
                key: rec["external_wait"].get(key) for key in ("rc_paths", "held_at", "deadline")
            }
        rows.append(item)
        if len(rows) >= limit:
            break
    return rows


# ---------------------------------------------------------------------------
# Ends that only wait for a queued resume (see external_wait)
# ---------------------------------------------------------------------------


def _is_held(rec: dict[str, Any]) -> bool:
    return (rec.get("external_wait") or {}).get("state") == "held"


def _apply_external_wait(
    data_root,
    project_id: str,
    policy: dict | None,
    rec: dict[str, Any] | None,
    row: dict[str, Any],
    *,
    now: float,
) -> tuple[bool, dict[str, Any]]:
    """(held back, row to deliver) for one pending job end.

    A hold counts only once it is on the delivery record; if that write fails
    the wake goes out as usual.
    """
    previous = rec.get("external_wait") if isinstance(rec, dict) else None
    if not isinstance(rec, dict) or (policy is None and previous is None):
        return False, row
    record = external_wait.assess(
        data_root, project_id, policy, rec, previous, now=now
    )
    if record is None:
        return False, row
    if record != previous:
        wake_event_id = rec["wake_event_id"]
        try:
            path = _deliveries_path(data_root, project_id)
            with _locked(path):
                doc = _load_deliveries_unlocked(path)
                stored = doc["records"].get(wake_event_id)
                if not isinstance(stored, dict):
                    return False, row
                if stored.get("state") != "pending":
                    # Superseded or acknowledged since this pass read it.
                    return True, row
                stored["external_wait"] = record
                stored["updated_at"] = _now()
                _atomic_write(path, doc)
            rec["external_wait"] = record
            state = record["state"]
            # The journal keeps the fact after the delivery record is trimmed.
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                HELD_EVENT if state == "held" else RELEASED_EVENT,
                rec.get("task_id"),
                event_id=f"controller-wake-{state}:{wake_event_id}",
                wake_event_id=wake_event_id,
                job_id=rec.get("job_id"),
                rc_paths=record.get("rc_paths"),
                **(
                    {"deadline": record.get("deadline")}
                    if state == "held"
                    else {"reason": record["release_reason"]}
                ),
            )
        except (OSError, ValueError):
            return False, row
    if record["state"] == "held":
        return True, row
    headline = external_wait.HEADLINES.get(record["release_reason"])
    if headline:
        row = {**row, "headline": headline, "reason": record["release_reason"]}
    return False, row


def list_external_waits(data_root, project_id: str) -> list[dict[str, Any]]:
    """Job ends that were held, newest first, with what became of each."""
    rows = []
    for rec in list_wake_deliveries(data_root, project_id):
        hold = rec.get("external_wait")
        if not hold:
            continue
        if rec.get("state") == "superseded":
            outcome = "continued" if str(rec.get("superseded_by", "")).startswith("job:") else "closed"
        else:
            outcome = hold.get("state")
        rows.append(
            {
                "task_id": rec.get("task_id"),
                "job_id": rec.get("job_id"),
                "rc_paths": hold.get("rc_paths"),
                "finished_at": rec.get("finished_at"),
                "held_at": hold.get("held_at"),
                "deadline": hold.get("deadline"),
                "outcome": outcome,
                **{
                    key: value
                    for key, value in (
                        ("release_reason", hold.get("release_reason")),
                        ("superseded_by", rec.get("superseded_by")),
                    )
                    if value
                },
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Relay state (consumer cursors, pending retries, delivered ids)
# ---------------------------------------------------------------------------


def _relay_state_path(data_root, consumer: str) -> Path:
    if not isinstance(consumer, str) or _NAME_RE.fullmatch(consumer) is None:
        raise ValueError(
            "--consumer must be a stable name using letters, digits, dot, underscore or hyphen"
        )
    root = Path(data_root or default_data_root())
    return (
        root
        / "controller-wake-relay"
        / (hashlib.sha256(consumer.encode()).hexdigest() + ".json")
    )


def _empty_state(consumer: str) -> dict[str, Any]:
    return {
        "schema_version": RELAY_STATE_SCHEMA,
        "consumer": consumer,
        "cursors": {},
        "pending": {},
        "delivered": {},
        "exhausted": {},
    }


def _load_relay_state(data_root, consumer: str) -> dict[str, Any]:
    path = _relay_state_path(data_root, consumer)
    with _locked(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty_state(consumer)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"wake relay state {path} is unreadable: {exc}; inspect it, or run "
                "with a new --consumer name to start a fresh cursor"
            ) from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != RELAY_STATE_SCHEMA
        or value.get("consumer") != consumer
        or not isinstance(value.get("cursors"), dict)
        or any(type(cursor) is not int or cursor < 0 for cursor in value["cursors"].values())
        or not all(isinstance(value.get(key), dict) for key in ("pending", "delivered"))
    ):
        raise ValueError(
            f"wake relay state {path} has an unexpected shape; inspect it, or run "
            "with a new --consumer name to start a fresh cursor"
        )
    value.setdefault("exhausted", {})
    return value


def _save_relay_state(data_root, state: dict[str, Any]) -> None:
    path = _relay_state_path(data_root, state["consumer"])
    state["updated_at"] = _now()
    with _locked(path):
        _atomic_write(path, state)


def _one_writer(function):
    """Run one read-modify-write of a consumer's state at a time, across processes."""

    @functools.wraps(function)
    def locked(data_root, *, consumer: str, **kwargs):
        path = _relay_state_path(data_root, consumer)
        with _locked(path.with_name(path.name + ".claim")):
            return function(data_root, consumer=consumer, **kwargs)

    return locked


def _claim_live(row: dict[str, Any], now: float) -> bool:
    """A relay holds this wake. A clock set back voids the claim, never extends it."""
    held = row.get("claim")
    if not isinstance(held, dict):
        return False
    return (
        float(held.get("started_at") or 0) - _CLOCK_SLACK_SECONDS
        <= now
        < float(held.get("expires_at") or 0)
    )


def _bound(state: dict[str, Any]) -> None:
    for key in ("delivered", "exhausted"):
        if len(state[key]) > _REMEMBERED_IDS:
            state[key] = dict(list(state[key].items())[-_REMEMBERED_IDS:])


def _parse_time(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _delivery_id(wake_event_id: str) -> str:
    return f"controller-wake-delivered:{wake_event_id}"


def _delivery_exists(data_root, project_id: str, wake_event_id: str) -> bool:
    from .collaboration_registry import _changes_path
    from .journal_index import find_event

    return (
        find_event(
            _changes_path(Path(data_root or default_data_root()), project_id),
            _delivery_id(wake_event_id),
        )
        is not None
    )


def _wake_row(project_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    job_id = raw.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("controller.wake-requested has no job_id")
    return {
        "project_id": project_id,
        "wake_event_id": raw.get("event_id") or f"controller-wake:{project_id}:{job_id}",
        **{key: raw.get(key) for key in _ROW_FIELDS},
    }


def _retry_seconds(attempt: int, base: float, maximum: float) -> float:
    # The exponent is bounded: retries have no end, and a huge power overflows.
    return min(maximum, _MAX_RETRY_DELAY_SECONDS, base * (2 ** min(30, max(0, attempt - 1))))


def _validate_relay_options(
    *,
    max_events: int,
    retry_delay_seconds: float,
    max_retry_delay_seconds: float,
    delivery_timeout_seconds: float | None = None,
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    group_window_seconds: float = DEFAULT_GROUP_WINDOW_SECONDS,
) -> None:
    if type(max_events) is not int or not 1 <= max_events <= 500:
        raise ValueError("--max-events must be an integer between 1 and 500")
    if (
        any(
            not math.isfinite(value) or value < 0
            for value in (retry_delay_seconds, max_retry_delay_seconds)
        )
        or max_retry_delay_seconds < retry_delay_seconds
    ):
        raise ValueError(
            "retry delays must be finite and non-negative, and --max-retry-delay-seconds "
            "must not be below --retry-delay-seconds"
        )
    if delivery_timeout_seconds is not None and (
        not math.isfinite(delivery_timeout_seconds) or delivery_timeout_seconds <= 0
    ):
        raise ValueError("--delivery-timeout-seconds must be finite and positive")
    if type(max_retry_attempts) is not int or max_retry_attempts < 0:
        raise ValueError(
            "--max-retry-attempts must be an integer of 0 or more; 0 retries without a limit"
        )
    if not math.isfinite(group_window_seconds) or group_window_seconds < 0:
        raise ValueError("--group-window-seconds must be finite and non-negative")


def _reserve(
    state: dict[str, Any],
    row: dict[str, Any],
    *,
    now: float,
    retry_delay_seconds: float,
    max_retry_delay_seconds: float,
    owner: str,
) -> dict[str, Any]:
    """Claim a request for one relay, with its next retry already scheduled.

    A relay that dies between claim and report leaves a claim that expires; the
    attempt it counted makes the next relay ask T3 before it sends.
    """

    attempt = int(row.get("attempt") or 0) + 1
    retry_at = now + _retry_seconds(attempt, retry_delay_seconds, max_retry_delay_seconds)
    held = {"owner": owner, "started_at": now, "expires_at": now + _CLAIM_SECONDS}
    row = {**row, "attempt": attempt, "claim": held}
    state["pending"][row["wake_event_id"]] = {**row, "retry_at": retry_at}
    return row


def _deliveries_map(data_root, project_id: str) -> dict[str, dict[str, Any]]:
    doc = _load_deliveries_unlocked(_deliveries_path(data_root, project_id))
    return doc["records"]


def _row_from_record(project_id: str, wake_event_id: str, rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "wake_event_id": wake_event_id,
        "attempt": int(rec.get("attempts") or 0),
        **{key: rec.get("job_status" if key == "status" else key) for key in _ROW_FIELDS},
    }


def _requeue_moved(data_root, project_id: str, state: dict[str, Any], *, now: float) -> None:
    """The target moved to another thread: recent unread wakes go there too.

    A message queued in the old thread may never run. Only recent sends are
    taken back, so a takeover does not replay the whole unread history.
    """

    try:
        target = _target(data_root, project_id)
    except (OSError, ValueError):
        return
    thread = target.get("thread")
    if target.get("type") != "t3-thread" or not thread:
        return

    def moved(rec: Any) -> bool:
        return (
            isinstance(rec, dict)
            and rec.get("state") == "sent"
            and rec.get("thread") not in (None, thread)
            and rec.get("job_status") not in {"setup-test", "running"}
            and now - (_parse_time(rec.get("sent_at")) or 0.0) <= _REDELIVER_SECONDS
        )

    path = _deliveries_path(data_root, project_id)
    if not any(moved(rec) for rec in _load_deliveries_unlocked(path)["records"].values()):
        return
    with _locked(path):
        doc = _load_deliveries_unlocked(path)
        for wake_event_id, rec in doc["records"].items():
            if not moved(rec):
                continue
            rec.update(state="pending", moved=True, sent_at=None, updated_at=_now())
            state["delivered"].pop(wake_event_id, None)
            state["pending"][wake_event_id] = {
                **_row_from_record(project_id, wake_event_id, rec),
                "attempt": 0,
                "retry_at": 0,
                "moved": True,
            }
        _atomic_write(path, doc)


def _has_live_workers(data_root, project_id: str) -> bool:
    try:
        from .worker_dispatch import waiting_for_workers

        return waiting_for_workers(data_root, project_id) > 0
    except (OSError, ValueError):
        return False


@_one_writer
def claim(
    data_root,
    *,
    project_ids: list[str],
    consumer: str,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    max_output_bytes: int = CLAIM_BYTE_BUDGET,
    group_window_seconds: float = DEFAULT_GROUP_WINDOW_SECONDS,
    coalesce: bool = False,
) -> dict[str, Any]:
    """Reserve due wake requests for one relay pass.

    Advances the per-project cursor and moves each reserved request into
    ``pending``.  Pending retries come first; new events follow.  The response
    is bounded in bytes so it fits one remote CLI receipt.
    """

    if not project_ids:
        raise ValueError("relay needs at least one project")
    _validate_relay_options(
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        group_window_seconds=group_window_seconds,
    )
    state = _load_relay_state(data_root, consumer)
    now = time.time()
    owner = uuid.uuid4().hex
    rows: list[dict[str, Any]] = []
    size = 512
    summary = {"scanned": 0, "deferred": 0, "skipped": 0}
    for project_id in project_ids:
        _requeue_moved(data_root, project_id, state, now=now)
    deliveries_by_project = {
        pid: _deliveries_map(data_root, pid) for pid in project_ids
    }
    wait_policies = {
        pid: external_wait.load_policy(data_root, pid) for pid in project_ids
    }
    held: set[str] = set()

    def remember_delivered(wake_event_id: str) -> None:
        state["pending"].pop(wake_event_id, None)
        state["delivered"][wake_event_id] = _now()

    def delivery_state_of(project_id: str, wake_event_id: str) -> str | None:
        rec = deliveries_by_project.get(project_id, {}).get(wake_event_id)
        return rec.get("state") if isinstance(rec, dict) else None

    def try_reserve(row: dict[str, Any]) -> bool:
        nonlocal size
        if row.get("held_since"):
            row = {**row, "held_seconds": round(max(0.0, now - float(row["held_since"])), 1)}
        encoded = len(json.dumps(row, ensure_ascii=False).encode()) + 1 + _CLAIM_ROW_BYTES
        if size + encoded > max_output_bytes:
            return False
        size += encoded
        rows.append(
            _reserve(
                state,
                row,
                now=now,
                retry_delay_seconds=retry_delay_seconds,
                max_retry_delay_seconds=max_retry_delay_seconds,
                owner=owner,
            )
        )
        return True

    # A wall clock set back must not park a wake in the future.
    for pending in state["pending"].values():
        if float(pending.get("retry_at", 0)) - now > _MAX_RETRY_DELAY_SECONDS:
            pending["retry_at"] = now
        if float(pending.get("held_since") or 0) > now:
            pending["held_since"] = now
    # T3 refused or could not be reached: new wakes wait for the next try and go
    # with it, so a long outage costs one T3 call per retry, not one per wake.
    closed_until: dict[str, float] = {}
    for pending in state["pending"].values():
        if pending.get("blocked"):
            pid = str(pending.get("project_id"))
            closed_until[pid] = max(closed_until.get(pid, 0.0), float(pending.get("retry_at", 0)))
    closed = {pid for pid, until in closed_until.items() if until > now}

    def waits_for_t3(project_id: str, status: Any) -> bool:
        return project_id in closed and status != OWNER_ANSWER_STATUS

    # Owner answers are reserved before anything that could hold up the queue.
    for project_id in project_ids:
        if project_id not in state["cursors"]:
            # A new relay or a newly targeted project starts where the target was
            # set (or at the present), instead of replaying every past job end.
            state["cursors"][project_id] = _start_cursor(data_root, project_id)
        deliveries = deliveries_by_project[project_id]
        for raw in iter_changes(
            data_root, project_id=project_id, since=int(state["cursors"][project_id])
        ):
            if raw.get("event") != REQUEST_EVENT or raw.get("status") != OWNER_ANSWER_STATUS:
                continue
            try:
                row = _wake_row(project_id, raw)
            except ValueError:
                continue
            wake_event_id = row["wake_event_id"]
            if wake_event_id in state["pending"] or wake_event_id in state["delivered"]:
                continue
            if wake_event_id not in deliveries:
                try:
                    deliveries[wake_event_id] = _record_wake_pending(
                        data_root, project_id, {**row, "cursor": raw["cursor"]}
                    )
                except (OSError, ValueError):
                    pass
            if delivery_state_of(project_id, wake_event_id) in {
                "superseded",
                "sent",
                "acknowledged",
            } or _delivery_exists(data_root, project_id, wake_event_id):
                continue
            if len(rows) >= max_events or not try_reserve(row):
                break

    for wake_event_id, pending in sorted(
        state["pending"].items(),
        key=lambda item: item[1].get("status") != OWNER_ANSWER_STATUS,
    ):
        pid = pending.get("project_id")
        if pid not in project_ids:
            continue
        rec_state = delivery_state_of(pid, wake_event_id)
        if rec_state == "superseded":
            state["pending"].pop(wake_event_id, None)
            continue
        # A wake that follows a moved target was already journaled as delivered.
        if rec_state in {"sent", "acknowledged"} or (
            not pending.get("moved") and _delivery_exists(data_root, pid, wake_event_id)
        ):
            remember_delivered(wake_event_id)
            continue
        if wake_event_id in {row["wake_event_id"] for row in rows}:
            continue
        if (
            _claim_live(pending, now)
            or float(pending.get("retry_at", 0)) > now
            or waits_for_t3(pid, pending.get("status"))
        ):
            summary["deferred"] += 1
            continue
        if len(rows) >= max_events or not try_reserve(pending):
            break

    for project_id in project_ids:
        if len(rows) >= max_events:
            break
        cursor = int(state["cursors"][project_id])
        deliveries = deliveries_by_project.get(project_id, {})
        for raw in iter_changes(data_root, project_id=project_id, since=cursor):
            if raw.get("event") != REQUEST_EVENT:
                state["cursors"][project_id] = raw["cursor"]
                summary["scanned"] += 1
                continue
            if len(rows) >= max_events:
                break
            try:
                row = _wake_row(project_id, raw)
            except ValueError:
                state["cursors"][project_id] = raw["cursor"]
                summary["skipped"] += 1
                continue
            wake_event_id = row["wake_event_id"]
            if wake_event_id not in deliveries:
                try:
                    deliveries[wake_event_id] = _record_wake_pending(
                        data_root, project_id, {**row, "cursor": raw["cursor"]}
                    )
                except (OSError, ValueError):
                    pass
            rec_state = delivery_state_of(project_id, wake_event_id)
            if wake_event_id in state["pending"] or wake_event_id in state["delivered"]:
                state["cursors"][project_id] = raw["cursor"]
                continue
            if rec_state == "superseded":
                state["cursors"][project_id] = raw["cursor"]
                continue
            if rec_state in {"sent", "acknowledged"} or _delivery_exists(
                data_root, project_id, wake_event_id
            ):
                state["cursors"][project_id] = raw["cursor"]
                state["delivered"][wake_event_id] = _now()
                continue
            if waits_for_t3(project_id, row.get("status")):
                summary["deferred"] += 1
                break
            hold, row = _apply_external_wait(
                data_root,
                project_id,
                wait_policies[project_id],
                deliveries.get(wake_event_id),
                row,
                now=now,
            )
            if hold:
                held.add(wake_event_id)
                state["cursors"][project_id] = raw["cursor"]
                continue
            if (
                coalesce
                and group_window_seconds > 0
                and row.get("status") not in _NOT_JOB_ENDS
            ):
                finished_ts = _parse_time(row.get("finished_at")) or _parse_time(
                    raw.get("observed_at")
                )
                if (
                    finished_ts is not None
                    and 0 <= (now - finished_ts) < group_window_seconds
                    and _has_live_workers(data_root, project_id)
                ):
                    summary["deferred"] += 1
                    break
            # Reserve before advancing so an over-budget row is read again
            # by the next claim instead of being skipped forever.
            if not try_reserve(row):
                break
            state["cursors"][project_id] = raw["cursor"]
            summary["scanned"] += 1

    # Also retry any persisted pending delivery records after the project's start
    # cursor that are not yet tracked in this consumer's state.
    for project_id in project_ids:
        if len(rows) >= max_events:
            break
        start_floor = _start_cursor(data_root, project_id)
        project_cursor = int(state["cursors"].get(project_id, 0))
        for wake_event_id, rec in deliveries_by_project.get(project_id, {}).items():
            if len(rows) >= max_events:
                break
            if not isinstance(rec, dict) or rec.get("state") != "pending":
                continue
            # Requests an older relay gave up on stay given up.
            if wake_event_id in state["exhausted"]:
                continue
            if wake_event_id in held:
                continue
            if wake_event_id in state["pending"] or wake_event_id in state["delivered"]:
                continue
            if waits_for_t3(project_id, rec.get("job_status")):
                continue
            rec_cursor = rec.get("cursor")
            if type(rec_cursor) is int and (
                rec_cursor <= start_floor or rec_cursor > project_cursor
            ):
                continue
            if (
                coalesce
                and group_window_seconds > 0
                and rec.get("job_status") not in _NOT_JOB_ENDS
            ):
                finished_ts = _parse_time(rec.get("finished_at"))
                if (
                    finished_ts is not None
                    and 0 <= (now - finished_ts) < group_window_seconds
                    and _has_live_workers(data_root, project_id)
                ):
                    continue
            if not rec.get("moved") and _delivery_exists(data_root, project_id, wake_event_id):
                state["delivered"][wake_event_id] = _now()
                continue
            row = _row_from_record(project_id, wake_event_id, rec)
            if rec.get("moved"):
                row["moved"] = True
            hold, row = _apply_external_wait(
                data_root, project_id, wait_policies[project_id], rec, row, now=now
            )
            if hold:
                held.add(wake_event_id)
                continue
            if not try_reserve(row):
                break

    # Wakes held for this thread go out with whatever ordinary wake is due now,
    # as one notice. Turned-away ones are all due when the wait for T3 ends.
    claimed = {row["wake_event_id"] for row in rows}
    due_projects = {
        row["project_id"] for row in rows if row.get("status") != OWNER_ANSWER_STATUS
    }
    for wake_event_id, pending in list(state["pending"].items()):
        if len(rows) >= max_events:
            break
        if (
            pending.get("held_since")
            and pending.get("project_id") in due_projects
            and wake_event_id not in claimed
            and not _claim_live(pending, now)
            and try_reserve(pending)
        ):
            summary["deferred"] = max(0, summary["deferred"] - 1)

    # One pass shares its shortest claim, so all of them get the longer one.
    if any(_unsure(row) or row.get("moved") for row in rows):
        for row in rows:
            row["claim"]["expires_at"] = now + _CHECKED_CLAIM_SECONDS

    _bound(state)
    _save_relay_state(data_root, state)
    capture = {}
    for project_id in project_ids:
        if not (project_data_dir(data_root, project_id) / "memory-settings.json").is_file():
            continue
        from . import project_memory_capture

        try:
            plan = project_memory_capture.request(data_root, project_id)
            if plan:
                capture[project_id] = plan
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            summary["capture_error"] = True
    targets: dict[str, Any] = {}
    for project_id in sorted({row["project_id"] for row in rows}):
        try:
            targets[project_id] = _target(data_root, project_id)
        except WakeRelayError as exc:
            targets[project_id] = {"type": "invalid", "error": str(exc)}
    return {
        "consumer": consumer,
        "projects": project_ids,
        **summary,
        **({"waiting_external": len(held)} if held else {}),
        "rows": rows,
        "targets": targets,
        **({"capture": capture} if capture else {}),
        # Tells a relay on another host that report() accepts outcome=deferred.
        "holds": True,
        "pending": len(state["pending"]),
        "cursors": {project: int(state["cursors"].get(project, 0)) for project in project_ids},
    }


def _record_delivery(
    data_root,
    project_id: str,
    pending: dict[str, Any],
    *,
    delivery_seconds: float | None,
    cohort_id: str | None = None,
    grouped_count: int | None = None,
    thread: str | None = None,
) -> None:
    wake_event_id = pending["wake_event_id"]
    finished_at = _parse_time(pending.get("finished_at"))
    now = time.time()
    attempts = int(pending.get("attempt") or 1)
    fields = {
        "event_id": _delivery_id(wake_event_id),
        "wake_event_id": wake_event_id,
        "job_id": pending.get("job_id"),
        "attempt_id": pending.get("attempt_id"),
        "delivered_at": _now(),
        "attempts": attempts,
        "latency_seconds": (
            round(max(0.0, now - finished_at), 3) if finished_at is not None else None
        ),
        "delivery_seconds": delivery_seconds,
        "cohort_id": cohort_id,
        "grouped_count": grouped_count if (grouped_count or 0) > 1 else None,
    }
    _record_change(
        Path(data_root or default_data_root()),
        project_id,
        DELIVERED_EVENT,
        pending.get("task_id"),
        **{key: value for key, value in fields.items() if value is not None},
    )
    try:
        mark_wake_sent(
            data_root,
            project_id,
            wake_event_id,
            row=pending,
            attempts=attempts,
            cohort_id=cohort_id,
            thread=thread,
        )
    except (OSError, ValueError):
        pass


def _record_failure(
    data_root,
    project_id: str,
    pending: dict[str, Any],
    *,
    error: str,
    exhausted: bool,
) -> None:
    attempt = int(pending.get("attempt") or 1)
    retry_time = datetime.fromtimestamp(float(pending["retry_at"]), UTC).isoformat()
    _record_change(
        Path(data_root or default_data_root()),
        project_id,
        FAILED_EVENT,
        pending.get("task_id"),
        event_id=f"controller-wake-failed:{pending['wake_event_id']}:{attempt}",
        wake_event_id=pending["wake_event_id"],
        job_id=pending.get("job_id"),
        attempt_id=pending.get("attempt_id"),
        retry_count=attempt,
        retry_at=retry_time,
        exhausted=exhausted,
        error=error[:512],
    )
    try:
        mark_wake_failed(
            data_root,
            project_id,
            pending["wake_event_id"],
            row=pending,
            attempts=attempt,
            error=error,
            retry_at=retry_time,
            exhausted=exhausted,
        )
    except (OSError, ValueError):
        pass


@_one_writer
def report(
    data_root,
    *,
    project_ids: list[str],
    consumer: str,
    results: list[dict[str, Any]],
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
) -> dict[str, Any]:
    """Apply delivery results to the claimed requests and journal them.

    Results from a relay that lost its claim are stale and are ignored, except
    that `delivered` is a fact about the thread and is always recorded.
    """

    if not isinstance(results, list) or len(results) > 500:
        raise ValueError("results must be a list of at most 500 delivery results")
    _validate_relay_options(
        max_events=1,
        retry_delay_seconds=0,
        max_retry_delay_seconds=0,
        max_retry_attempts=max_retry_attempts,
    )
    state = _load_relay_state(data_root, consumer)
    outcome: dict[str, Any] = {
        "applied": 0,
        "stale": 0,
        "record_errors": [],
        "delivered": [],
        "failed": [],
        "held": [],
    }
    for result in results:
        if isinstance(result, dict) and result.get("project_id") in project_ids and "capture" in result:
            from .project_memory_capture import accept

            if not accept(data_root, result["project_id"], result["capture"]):
                outcome["record_errors"].append("stale owner message receipt")
            continue
        wake_event_id = result.get("wake_event_id") if isinstance(result, dict) else None
        pending = (
            state["pending"].get(wake_event_id) if isinstance(wake_event_id, str) else None
        )
        if (
            pending is None
            or pending.get("project_id") not in project_ids
            or type(result.get("attempt")) is not int
        ):
            outcome["stale"] += 1
            continue
        attempt = int(pending.get("attempt") or 0)
        # A relay from before claims names none; its attempt number still counts.
        mine = result["attempt"] == attempt and result.get("claim") in (
            None,
            (pending.get("claim") or {}).get("owner"),
        )
        late = (
            result.get("outcome") == "delivered"
            and result["attempt"] <= attempt
            and not pending.get("moved")
        )
        if not (mine or late):
            outcome["stale"] += 1
            continue
        project_id = pending["project_id"]
        if result.get("outcome") == "delivered":
            try:
                _record_delivery(
                    data_root,
                    project_id,
                    pending,
                    delivery_seconds=result.get("delivery_seconds"),
                    cohort_id=result.get("cohort_id"),
                    grouped_count=result.get("grouped_count"),
                    thread=result.get("thread"),
                )
            except (OSError, ValueError) as exc:
                outcome["record_errors"].append(f"{wake_event_id}: {str(exc)[:200]}")
            state["pending"].pop(wake_event_id, None)
            state["exhausted"].pop(wake_event_id, None)
            state["delivered"][wake_event_id] = _now()
            # T3 takes messages again: nothing else has to wait for it.
            for other in state["pending"].values():
                if other.get("project_id") == project_id:
                    other.pop("blocked", None)
            delivered_item = {
                "wake_event_id": wake_event_id,
                "job_id": pending.get("job_id"),
                "task_id": pending.get("task_id"),
                "project_id": project_id,
                "attempts": int(pending.get("attempt") or 1),
            }
            if result.get("cohort_id"):
                delivered_item["cohort_id"] = result["cohort_id"]
            if result.get("grouped_count") and int(result["grouped_count"]) > 1:
                delivered_item["grouped_count"] = int(result["grouped_count"])
            outcome["delivered"].append(delivered_item)
        elif result.get("outcome") == "deferred":
            # Nothing was sent: the claim does not count as an attempt.
            pending["attempt"] = max(0, int(pending.get("attempt") or 1) - 1)
            wait = result.get("wait")
            if type(wait) not in (int, float) or not 0 <= wait <= _MAX_RETRY_DELAY_SECONDS:
                wait = _HOLD_POLL_SECONDS
            pending["retry_at"] = time.time() + wait
            pending.setdefault("held_since", time.time())
            pending.pop("claim", None)
            pending.pop("blocked", None)
            outcome["held"].append(wake_event_id)
        elif result.get("outcome") == "failed":
            attempt = int(pending.get("attempt") or 1)
            exhausted = bool(max_retry_attempts) and attempt >= max_retry_attempts
            error = str(result.get("error") or "wake delivery failed")[:512]
            pending.pop("held_since", None)
            pending.pop("claim", None)
            pending["blocked"] = bool(result.get("blocked"))
            if result.get("not_sent"):
                pending["unsent"] = int(pending.get("unsent") or 0) + 1
            # The last journaled failure is the one that reaches the limit; the
            # request itself stays pending, so a wake is never dropped.
            if not max_retry_attempts or attempt <= max_retry_attempts:
                try:
                    _record_failure(
                        data_root, project_id, pending, error=error, exhausted=exhausted
                    )
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    outcome["record_errors"].append(f"{wake_event_id}: {str(exc)[:200]}")
            if exhausted:
                state["exhausted"][wake_event_id] = _now()
            outcome["failed"].append(
                {
                    "wake_event_id": wake_event_id,
                    "job_id": pending.get("job_id"),
                    "task_id": pending.get("task_id"),
                    "project_id": project_id,
                    "retry_count": attempt,
                    "retry_at": datetime.fromtimestamp(float(pending["retry_at"]), UTC).isoformat(),
                    "exhausted": exhausted,
                    "error": error,
                }
            )
        else:
            raise ValueError("each result needs outcome=delivered, deferred or failed")
        outcome["applied"] += 1
    _bound(state)
    _save_relay_state(data_root, state)
    outcome["pending"] = len(state["pending"])
    return outcome


# ---------------------------------------------------------------------------
# Delivery: the one external effect, always local to the relay process
# ---------------------------------------------------------------------------


def _message(project_id: str, row: dict[str, Any]) -> str:
    lines = [
        row.get("headline")
        or "Continuity: a worker job ended; read its result, do not redispatch blindly.",
        f"project_id={project_id}",
    ]
    for key in _ROW_FIELDS:
        if key == "finished_at":
            continue
        value = row.get(key)
        if value not in (None, ""):
            lines.append(f"{key}={value}")
    if row.get("finished_at"):
        lines.append(f"finished_at={row['finished_at']}")
    # The id is how a later pass finds this message again, so it is never cut off.
    tail = f"\nwake_event_id={row.get('wake_event_id', '')}"
    room = max(0, _MAX_MESSAGE_BYTES - len(tail.encode("utf-8")))
    return "\n".join(lines).encode("utf-8")[:room].decode("utf-8", "ignore") + tail


def _group_job_line(row: dict[str, Any]) -> str:
    parts = [
        f"- task_id={row.get('task_id') or ''}",
        f"job_id={row.get('job_id') or ''}",
        f"status={row.get('status') or ''}",
    ]
    # An owner's answer or a warning about a live job says it in these two lines.
    whole = row.get("status") in _NOT_JOB_ENDS
    if whole and row.get("headline"):
        parts.append(" ".join(str(row["headline"]).split()))
    for key in ("model", "failure_class", "reason", "next_tool", "next_action"):
        value = row.get(key)
        if value not in (None, ""):
            parts.append(f"{key}={str(value).replace(chr(10), ' ')}")
    if row.get("report_summary") not in (None, ""):
        summary = str(row["report_summary"]).replace("\n", " ")
        if not whole:
            summary = summary[:_MAX_GROUP_SUMMARY_CHARS]
        parts.append(f"report_summary={summary}")
    if row.get("finished_at"):
        parts.append(f"finished_at={row['finished_at']}")
    parts.append(f"wake_event_id={row.get('wake_event_id', '')}")
    return " ".join(parts)


def _group_text(project_id: str, rows: list[dict[str, Any]]) -> str:
    if len(rows) == 1:
        return _message(project_id, rows[0])
    if any(row.get("status") in _NOT_JOB_ENDS for row in rows):
        head = (
            f"Continuity: {len(rows)} events in {project_id}, owner answers first; "
            "act on each, do not redispatch blindly."
        )
    else:
        head = f"Continuity: {len(rows)} worker jobs ended in {project_id}; read each report, do not redispatch blindly."
    return "\n".join([head, f"project_id={project_id}", *[_group_job_line(row) for row in rows]])


def _group_message(project_id: str, rows: list[dict[str, Any]]) -> str:
    return _group_text(project_id, rows).encode("utf-8")[:_MAX_MESSAGE_BYTES].decode("utf-8", "ignore")


def _group_rows(
    rows: list[dict[str, Any]], *, group_window_seconds: float, one_notice: bool = False
) -> list[list[dict[str, Any]]]:
    """Split rows into notices; `one_notice` merges all a thread is about to get."""
    if not rows:
        return []
    if group_window_seconds <= 0:
        return [[row] for row in rows]
    rank = {"running": 0}
    groups: list[list[dict[str, Any]]] = []
    by_project: dict[str, list[tuple[int, float | None, int, dict[str, Any]]]] = {}
    for index, row in enumerate(rows):
        status = row.get("status")
        if status in ("setup-test", OWNER_ANSWER_STATUS) or (
            not one_notice and status in _NOT_JOB_ENDS
        ):
            groups.append([row])
            continue
        pid = str(row.get("project_id") or "")
        by_project.setdefault(pid, []).append(
            (rank.get(status, 1), _parse_time(row.get("finished_at")), index, row)
        )
    for pid, entries in by_project.items():
        entries.sort(key=lambda item: (item[0], item[1] if item[1] is not None else 0.0, item[2]))
        current: list[dict[str, Any]] = []
        anchor: float | None = None
        for _, ts, _, row in entries:
            if not current:
                current = [row]
                anchor = ts
                continue
            within_window = (
                one_notice
                or anchor is None
                or ts is None
                or abs(ts - anchor) <= group_window_seconds
            )
            # Measured before any cut, so no line is dropped from a notice.
            fits = len(_group_text(pid, current + [row]).encode("utf-8")) <= _MAX_MESSAGE_BYTES
            if within_window and fits:
                current.append(row)
            else:
                groups.append(current)
                current = [row]
                anchor = ts
        if current:
            groups.append(current)
    return groups


# What this relay host agrees to execute. The target is read from the state
# host, which may be another machine, so the executable and any command target
# are decided here, on the host that runs them: a changed target on the state
# host cannot make this host run a different program.
_THREAD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_HOST_POLICY: dict[str, Any] = {"t3_executable": "t3", "allow_command_targets": False}


def set_host_policy(*, t3_executable: str | None = None, allow_command_targets: bool = False) -> None:
    """Set what this relay process may execute; defaults are `t3` from PATH and no commands."""

    _HOST_POLICY["t3_executable"] = t3_executable or "t3"
    _HOST_POLICY["allow_command_targets"] = bool(allow_command_targets)


def _run_target(
    argv: list[str],
    *,
    timeout_seconds: float,
    tries: int = _T3_SIGN_IN_TRIES,
    deadline: float | None = None,
    **options,
) -> subprocess.CompletedProcess:
    """Run a target command, repeating only a T3 call that never reached the thread.

    ``deadline`` is the end of the relay's claim: no call starts or runs past it.
    """
    for attempt in range(1, tries + 1):
        limit = timeout_seconds
        if deadline is not None:
            left = deadline - time.monotonic()
            if left < min(_CLAIM_MARGIN_SECONDS, timeout_seconds):
                raise _NotSent("the claim on this wake is about to expire; it is tried again")
            limit = min(limit, left)
        completed = subprocess.run(
            argv, text=True, capture_output=True, timeout=limit, check=False, **options
        )
        if (
            not completed.returncode
            or attempt == tries
            or _T3_SIGN_IN_ERROR not in (completed.stderr or "")
        ):
            break
        time.sleep(1.0)
    return completed


def _failure_text(completed: subprocess.CompletedProcess) -> str:
    detail = (completed.stderr or completed.stdout or "").strip().splitlines()
    # A printed error object ends in a bare brace; its first line names it
    # and its innermost cause says why.
    causes = [line for line in detail if "[cause]:" in line]
    lines = dict.fromkeys(line.strip()[:240] for line in (detail[:1] + (causes or detail)[-1:]))
    return f": {' … '.join(lines)}" if detail else ""


def _thread_view(
    thread: str, *, timeout_seconds: float, messages: int, **limits
) -> dict[str, Any] | None:
    """Ask T3 what the thread is doing and was sent; None when it cannot say.

    ``{"blocked": why}`` means a send would certainly fail too.
    """
    argv = [_HOST_POLICY["t3_executable"], "thread", "show", thread, "--json", "--messages", str(messages)]
    if messages:
        timeout_seconds = max(timeout_seconds, _HISTORY_READ_SECONDS)
    try:
        completed = _run_target(
            argv, timeout_seconds=timeout_seconds, stdin=subprocess.DEVNULL, **limits
        )
        if completed.returncode:
            if any(marker in (completed.stderr or "") for marker in _T3_NOT_SENT):
                return {"blocked": "T3 cannot take this wake now" + _failure_text(completed)}
            return None
        value = json.loads(completed.stdout)
        info = value["thread"]
        if info.get("archived"):
            return {
                "blocked": f"controller thread {thread} is archived and cannot receive "
                "messages; run continuity controller wake-target set with the new thread"
            }
        return {
            "busy": info["status"] in _BUSY_STATUSES,
            "asking": bool(info.get("pendingQuestionRequestIds")),
            # As many as asked for: older ones may exist.
            "full": len(value["messages"]) >= messages,
            "received": "\n".join(
                str(item.get("text") or "")
                for item in value["messages"]
                if item.get("role") != "assistant"
            ),
        }
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
        _NotSent,
    ):
        return None


def _possible_sends(row: dict[str, Any]) -> int:
    """This attempt plus the earlier ones that may have reached T3."""
    return int(row.get("attempt") or 1) - int(row.get("unsent") or 0)


def _unsure(row: dict[str, Any]) -> bool:
    """An earlier attempt exists and nothing says whether T3 got it."""
    return _possible_sends(row) > 1


def _urgent(row: dict[str, Any]) -> bool:
    """An owner answer that cannot be in the thread already."""
    return (
        row.get("status") == OWNER_ANSWER_STATUS
        and not _unsure(row)
        and not row.get("moved")
    )


def _tries(rows: list[dict[str, Any]]) -> int:
    """A wake T3 already turned away gets one call per retry, not three."""
    return 1 if any(row.get("unsent") for row in rows) else _T3_SIGN_IN_TRIES


def _found(row: dict[str, Any], view: dict[str, Any]) -> bool:
    wanted = "wake_event_id=" + re.escape(str(row.get("wake_event_id"))) + r"(?![A-Za-z0-9_.:+-])"
    return re.search(wanted, view["received"]) is not None


def _verdict(row: dict[str, Any], view: dict[str, Any] | None) -> str:
    """`present` (T3 already has it), `hold` or `send` for one wake to a thread."""
    held = float(row.get("held_seconds") or 0)
    checking = _unsure(row) or bool(row.get("moved"))
    if view is not None and checking and _found(row, view):
        return "present"
    # "partial": the look further back failed, so not found is not absent.
    if view is None or (checking and view.get("partial")):
        if not checking:
            return "send"
        limit = (
            _UNREADABLE_HOLD_SECONDS
            if _possible_sends(row) <= 2
            else _UNREADABLE_AGAIN_SECONDS
        )
        return "hold" if held < limit else "send"
    # The owner is waiting: an answer not sent before goes now, busy or not.
    if _urgent(row):
        return "send"
    # A send to a thread with an open question answers that question.
    if view["asking"] and row.get("status") != OWNER_ANSWER_STATUS:
        return "hold"
    if view["busy"]:
        return "hold" if held < (_UNSURE_HOLD_SECONDS if _unsure(row) else _BUSY_HOLD_SECONDS) else "send"
    return "send"


def _triage(
    rows: list[dict[str, Any]],
    thread: str,
    *,
    timeout_seconds: float,
    can_hold: bool,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Split a thread's due wakes into already there, held and to send now.

    The fourth value is what T3 said: None when it was not asked or could not
    say, and ``{"blocked": why}`` when nothing should be sent at all.
    """
    checked = [row for row in rows if row.get("status") != "setup-test"]
    unsure = any(_unsure(row) or row.get("moved") for row in checked)
    if not checked or not (can_hold or unsure):
        return [], [], rows, None
    view = _thread_view(
        thread,
        timeout_seconds=timeout_seconds,
        messages=_SHOW_MESSAGES if unsure else 0,
        tries=_tries(checked),
        deadline=deadline,
    )
    if view and "blocked" in view:
        return [], [], [], view
    if view and view["full"] and any(
        (_unsure(row) or row.get("moved")) and not _found(row, view) for row in checked
    ):
        wide = _thread_view(
            thread,
            timeout_seconds=timeout_seconds,
            messages=_WIDE_MESSAGES,
            tries=_tries(checked),
            deadline=deadline,
        )
        view = wide if wide and "received" in wide else {**view, "partial": True}
    present: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    send: list[dict[str, Any]] = []
    for row in rows:
        verdict = "send" if row.get("status") == "setup-test" else _verdict(row, view)
        if verdict == "present":
            present.append(row)
        elif verdict == "hold" and can_hold:
            held.append(row)
        else:
            send.append(row)

    def fresh(row: dict[str, Any]) -> bool:
        return not (_unsure(row) or row.get("moved"))

    # A new wake is going out anyway: the other new ones go in the same turn.
    if not (view and view["asking"]) and any(
        row.get("status") not in ("setup-test", OWNER_ANSWER_STATUS) and fresh(row)
        for row in send
    ):
        send += [row for row in held if fresh(row)]
        held = [row for row in held if not fresh(row)]
    return present, held, send, view


def _deliver(
    row: dict[str, Any],
    target: dict[str, Any] | None,
    *,
    timeout_seconds: float,
    message: str | None = None,
    tries: int = _T3_SIGN_IN_TRIES,
    deadline: float | None = None,
) -> None:
    project_id = row.get("project_id", "")
    if target is None or target.get("type") == "invalid":
        raise _NotSent(
            (target or {}).get("error")
            or f"no controller wake target is configured for {project_id}; run: "
            + _SET_COMMAND.format(project=project_id)
        )
    if target["type"] == "t3-thread":
        thread = target.get("thread")
        if not isinstance(thread, str) or not _THREAD_RE.fullmatch(thread):
            raise _NotSent(
                "controller wake target thread is not a plain T3 thread ID; run "
                + _SET_COMMAND.format(project=project_id)
            )
        argv = [_HOST_POLICY["t3_executable"], "thread", "send", thread, "-"]
    elif target["type"] == "command":
        if not _HOST_POLICY["allow_command_targets"]:
            raise _NotSent(
                "this relay does not run command wake targets; restart it with "
                "--allow-command-targets on the host that should run them, or use "
                "--type t3-thread"
            )
        argv = target.get("argv")
        if not isinstance(argv, list) or not argv:
            raise _NotSent(
                "controller command wake target has no executable argv; run "
                "wake-target set again with --argv-json"
            )
    else:
        raise _NotSent(
            f"controller wake target type {target.get('type')!r} is unsupported; "
            "run wake-target set again with --type t3-thread or command"
        )
    try:
        completed = _run_target(
            argv,
            timeout_seconds=timeout_seconds,
            tries=tries,
            deadline=deadline,
            input=message if message is not None else _message(project_id, row),
        )
    except FileNotFoundError:
        raise _NotSent(
            f"wake target executable {argv[0]!r} was not found on this host; for a "
            "login service pass --t3-executable with the absolute path (see: which t3)"
        ) from None
    except _NotSent:
        raise
    except subprocess.TimeoutExpired:
        raise WakeRelayError(
            f"wake target did not exit within {timeout_seconds:g} s; inspect the "
            "target session or raise --delivery-timeout-seconds"
        ) from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise _NotSent(
            f"wake delivery could not start ({type(exc).__name__}); check the target "
            "argv and the relay host"
        ) from None
    if completed.returncode:
        suffix = _failure_text(completed)
        failure = (
            _NotSent
            if any(marker in (completed.stderr or "") for marker in _T3_NOT_SENT)
            else WakeRelayError
        )
        raise failure(
            f"wake target exited with code {completed.returncode}{suffix}; confirm "
            "the session/thread is reachable from the relay host"
        )


def _result(row: dict[str, Any], outcome: str) -> dict[str, Any]:
    owner = (row.get("claim") or {}).get("owner")
    return {
        "wake_event_id": row["wake_event_id"],
        "attempt": int(row.get("attempt") or 1),
        "outcome": outcome,
        **({"claim": owner} if owner else {}),
    }


def _attempt_group(
    rows: list[dict[str, Any]],
    target: dict[str, Any] | None,
    *,
    timeout_seconds: float,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Deliver one or more grouped requests in a single notice and report each."""
    project_id = rows[0].get("project_id", "")
    started = time.monotonic()
    try:
        _deliver(
            rows[0],
            target,
            timeout_seconds=timeout_seconds,
            message=_group_message(project_id, rows),
            tries=_tries(rows),
            deadline=deadline,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        error = str(exc)[:_MAX_ERROR_CHARS]
        unsent = {"not_sent": True} if isinstance(exc, _NotSent) else {}
        return [{**unsent, **_result(row, "failed"), "error": error} for row in rows]
    elapsed = round(time.monotonic() - started, 3)
    cohort_id = (
        f"cohort:{project_id}:{rows[0]['wake_event_id']}"
        if len(rows) > 1
        else None
    )
    return [
        {
            **_result(row, "delivered"),
            "delivery_seconds": elapsed,
            **({"cohort_id": cohort_id, "grouped_count": len(rows)} if cohort_id else {}),
        }
        for row in rows
    ]


def _attempt(
    row: dict[str, Any],
    target: dict[str, Any] | None,
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Deliver one claimed request and shape the result for report()."""
    return _attempt_group([row], target, timeout_seconds=timeout_seconds)[0]


# ---------------------------------------------------------------------------
# Relay passes
# ---------------------------------------------------------------------------


def _claim_deadline(rows: list[dict[str, Any]], started: float) -> float | None:
    """When this relay's claim ends on its own monotonic clock, counted from
    before it asked, so a slower or faster state-host clock does not matter."""
    lengths = [
        float(held["expires_at"]) - float(held["started_at"])
        for held in (row.get("claim") for row in rows)
        if isinstance(held, dict)
    ]
    if not lengths:
        return None
    return started + min(lengths) - min(_CLAIM_MARGIN_SECONDS, min(lengths) / 10)


def _delivery_batches(
    rows: list[dict[str, Any]],
    targets: dict[str, Any],
    *,
    timeout_seconds: float,
    group_window_seconds: float,
    can_hold: bool,
    started: float | None = None,
):
    """Yield the results to report: owner answers, found or held wakes, notices."""
    deadline = _claim_deadline(rows, time.monotonic() if started is None else started)

    def thread_of(target: dict[str, Any] | None) -> str | None:
        if target and target.get("type") == "t3-thread":
            candidate = target.get("thread")
            if isinstance(candidate, str) and _THREAD_RE.fullmatch(candidate):
                return candidate
        return None

    def sent(group: list[dict[str, Any]], target: dict[str, Any] | None) -> list[dict[str, Any]]:
        thread = thread_of(target)
        results = _attempt_group(
            group, target, timeout_seconds=timeout_seconds, deadline=deadline
        )
        for item in results:
            if thread and item["outcome"] == "delivered":
                item["thread"] = thread
            elif thread and item.get("not_sent"):
                # T3 or the thread is unavailable, whatever the message says.
                item["blocked"] = True
        return results

    # Owner answers first, each alone, without looking at the thread.
    for row in rows:
        if _urgent(row):
            yield sent([row], targets.get(row.get("project_id")))
    by_project: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        if not _urgent(row):
            by_project.setdefault(row.get("project_id"), []).append(row)
    for project_id, batch in by_project.items():
        target = targets.get(project_id)
        thread = thread_of(target)
        if thread:
            present, held, batch, view = _triage(
                batch,
                thread,
                timeout_seconds=timeout_seconds,
                can_hold=can_hold,
                deadline=deadline,
            )
            if view and "blocked" in view:
                yield [
                    {
                        **_result(row, "failed"),
                        "error": view["blocked"][:_MAX_ERROR_CHARS],
                        "not_sent": True,
                        "blocked": True,
                    }
                    for row in by_project[project_id]
                ]
                continue
            settled = [{**_result(row, "delivered"), "thread": thread} for row in present]
            # An unreadable thread is asked less often than a busy one.
            readable = view and not view.get("partial")
            wait = {} if readable else {"wait": _UNREADABLE_POLL_SECONDS}
            settled += [{**_result(row, "deferred"), **wait} for row in held]
            if settled:
                yield settled
        for group in _group_rows(
            batch, group_window_seconds=group_window_seconds, one_notice=thread is not None
        ):
            yield sent(group, target)


def selected_projects(data_root, project_id: str | None, all_projects: bool) -> list[str]:
    if all_projects:
        if project_id:
            raise ValueError("choose --project-id or --all-projects, not both")
        projects = sorted(item["project_id"] for item in list_projects(data_root))
        if not projects:
            raise ValueError(
                "no collaboration projects are registered; run continuity init or "
                "pass --project-id"
            )
        return projects
    if not project_id:
        raise ValueError("--project-id is required unless --all-projects is used")
    if project_id not in {item["project_id"] for item in list_projects(data_root)}:
        raise ValueError(
            f"project {project_id} is not registered; run continuity init --control-root DIR "
            "or pass the registered --project-id"
        )
    return [project_id]


def relay_once(
    data_root,
    *,
    project_ids: list[str],
    consumer: str,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    delivery_timeout_seconds: float = 30.0,
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    group_window_seconds: float = DEFAULT_GROUP_WINDOW_SECONDS,
    coalesce: bool = False,
) -> dict[str, Any]:
    """One local pass: claim, deliver from this host, report."""

    _validate_relay_options(
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        delivery_timeout_seconds=delivery_timeout_seconds,
        max_retry_attempts=max_retry_attempts,
        group_window_seconds=group_window_seconds,
    )
    started = time.monotonic()
    reserved = claim(
        data_root,
        project_ids=project_ids,
        consumer=consumer,
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        group_window_seconds=group_window_seconds,
        coalesce=coalesce,
    )
    results: list[dict[str, Any]] = []
    for batch in _delivery_batches(
        reserved["rows"],
        reserved["targets"],
        timeout_seconds=delivery_timeout_seconds,
        group_window_seconds=group_window_seconds,
        can_hold=True,
        started=started,
    ):
        results.extend(batch)
    applied = report(
        data_root,
        project_ids=project_ids,
        consumer=consumer,
        results=results,
        max_retry_attempts=max_retry_attempts,
    )
    for project, plan in reserved.pop("capture", {}).items():
        from .project_memory_capture import accept, collect

        try:
            if not accept(data_root, project, collect(plan)):
                applied["record_errors"].append("stale owner message receipt")
        except (OSError, ValueError):
            applied["record_errors"].append("owner message write failed; will retry")
    return {
        **reserved,
        "rows": len(reserved["rows"]),
        "targets": sorted(reserved["targets"]),
        **applied,
    }


def _forward(
    argv: list[str],
    *,
    host: str,
    root: str,
    endpoint: str,
    timeout: float,
    controller_token=None,
):
    from .remote_cli import forward

    return forward(
        argv, host=host, root=root, endpoint=endpoint, timeout=timeout, controller_token=controller_token
    )


THREAD_ENV = "T3CODE_THREAD_ID"


def setup(
    data_root,
    *,
    project_id: str,
    thread: str | None = None,
    t3_executable: str | None = None,
    remote: dict[str, Any] | None = None,
    owner: str | None = None,
    token: str | None = None,
    service: bool = True,
    test: bool = True,
    forwarder=None,
    runner=subprocess.run,
) -> dict[str, Any]:
    """Wire this controller session to worker-end wake-ups in one step.

    Run it on the host of the controller session: the thread comes from
    --thread or the session's own T3CODE_THREAD_ID, the T3 CLI from
    --t3-executable or PATH. It registers the target (on the state host with
    --remote), installs the relay service with that absolute T3 path, and
    delivers one test message through the same path a worker end uses.
    """

    import shutil

    steps: dict[str, Any] = {}
    thread = thread or os.environ.get(THREAD_ENV)
    if not thread:
        raise WakeRelayError(
            f"no T3 thread: run this inside the controller's T3 session (it sets {THREAD_ENV}) "
            "or pass --thread THREAD_ID (t3 thread list shows the IDs)"
        )
    if not _THREAD_RE.fullmatch(thread):
        raise WakeRelayError(f"{thread!r} is not a plain T3 thread ID")
    executable = t3_executable or shutil.which("t3")
    if not executable:
        raise WakeRelayError("t3 is not on PATH; pass --t3-executable with the absolute path")
    executable = str(Path(executable).resolve())
    shown = runner(
        [executable, "thread", "show", thread, "--json"],
        capture_output=True, text=True, timeout=30, check=False,
        stdin=subprocess.DEVNULL,  # never wait on the caller's terminal or pipe
    )
    if shown.returncode != 0:
        detail = (shown.stderr or shown.stdout or "").strip().splitlines()
        raise WakeRelayError(
            f"T3 does not know thread {thread}"
            + (f": {detail[-1][:300]}" if detail else "")
            + "; check the ID with t3 thread list"
        )
    steps["thread"] = {"thread": thread, "t3_executable": executable, "verified": True}

    if remote:
        argv = [
            "controller", "wake-target", "set", "--project-id", project_id,
            "--type", "t3-thread", "--thread", thread,
        ]
        if remote.get("data_root"):
            argv += ["--data-root", remote["data_root"]]
        if owner:
            argv += ["--owner", owner]
        steps["target"] = _remote_json(
            forwarder or _forward,
            argv,
            step="target registration",
            controller_token=token,
            host=remote["host"],
            root=remote["root"],
            endpoint=remote.get("endpoint") or "continuity-remote-cli",
            timeout=float(remote.get("timeout") or 30.0),
        )
    else:
        steps["target"] = set_target(
            data_root, project_id, target_type="t3-thread", thread=thread,
            owner=owner, token=token,
        )

    if service:
        from . import controller_wake_service

        steps["service"] = controller_wake_service.install(
            data_root,
            project_id=project_id,
            all_projects=False,
            remote=remote,
            t3_executable=executable,
            start=True,
        )
    else:
        steps["service"] = {"status": "skipped"}

    if test and service:
        # Through the same path a worker end takes: a wake request on the state
        # host that the installed relay must deliver. A direct send would pass
        # even when the running service relays another project.
        argv = ["controller", "wake-relay", "test", "--project-id", project_id,
                "--wait-seconds", str(int(SETUP_TEST_WAIT_SECONDS))]
        if remote:
            if remote.get("data_root"):
                argv += ["--data-root", remote["data_root"]]
            steps["test"] = _remote_json(
                forwarder or _forward,
                argv,
                step="test",
                host=remote["host"],
                root=remote["root"],
                endpoint=remote.get("endpoint") or "continuity-remote-cli",
                timeout=float(remote.get("timeout") or 30.0) + SETUP_TEST_WAIT_SECONDS,
            )
        else:
            steps["test"] = test_relay(data_root, project_id, wait_seconds=SETUP_TEST_WAIT_SECONDS)
    elif test:
        set_host_policy(t3_executable=executable)
        row = {
            "project_id": project_id,
            "task_id": "wake-relay-setup",
            "job_id": "setup-test",
            "status": "setup-test",
            "headline": SETUP_HEADLINE,
            "wake_event_id": "setup-test",
        }
        _deliver(row, {"type": "t3-thread", "thread": thread}, timeout_seconds=30.0)
        steps["test"] = {"status": "delivered", "path": "direct (no service installed)", "thread": thread}
    else:
        steps["test"] = {"status": "skipped"}
    ready = steps["test"].get("status") in {"delivered", "skipped"}
    result = {"status": "ready" if ready else "attention", "project_id": project_id, **steps}
    if not ready:
        name = controller_wake_service.service_name(project_id) if service else None
        result["next_step"] = (
            "the relay did not deliver the test within "
            f"{int(SETUP_TEST_WAIT_SECONDS)} s; read its log: "
            + (f"journalctl --user -u {name} -n 50" if name else "the foreground relay output")
        )
    return result


SETUP_HEADLINE = (
    "Continuity: the wake relay is connected; worker job ends of this project will "
    "arrive in this thread. No action is needed."
)
SETUP_TEST_WAIT_SECONDS = 45.0


def test_relay(data_root, project_id: str, *, wait_seconds: float = SETUP_TEST_WAIT_SECONDS) -> dict[str, Any]:
    """Record a test wake request on this (state) host and wait for its delivery."""
    import time as _time

    job_id = "relay-test-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    request_wake(
        data_root, project_id, "wake-relay-setup", job_id=job_id, status="setup-test",
        headline=SETUP_HEADLINE,
    )
    wake_event_id = f"controller-wake:{project_id}:{job_id}"
    deadline = _time.monotonic() + max(0.0, wait_seconds)
    while True:
        if _delivery_exists(data_root, project_id, wake_event_id):
            return {"status": "delivered", "path": "relay service", "wake_event_id": wake_event_id}
        if _time.monotonic() >= deadline:
            return {"status": "not-delivered", "wake_event_id": wake_event_id,
                    "waited_seconds": wait_seconds}
        _time.sleep(1.0)


def _remote_json(
    forwarder,
    argv: list[str],
    *,
    step: str,
    host: str,
    root: str,
    endpoint: str,
    timeout: float,
    controller_token=None,
) -> dict[str, Any]:
    credentials = {"controller_token": controller_token} if controller_token else {}
    response = forwarder(argv, host=host, root=root, endpoint=endpoint, timeout=timeout, **credentials)
    if response.get("return_code"):
        detail = str(response.get("stderr") or "").strip().splitlines()
        raise WakeRelayError(
            f"remote wake {step} failed on {host}"
            + (f": {detail[-1][:400]}" if detail else "")
            + "; check the SSH alias, that --remote-root is the registered project root "
            "on the state host and that continuity-remote-cli is installed there"
        )
    try:
        value = json.loads(response["stdout"])
    except (ValueError, TypeError, KeyError):
        raise WakeRelayError(
            f"remote wake {step} on {host} returned invalid JSON; the state host may "
            "run an older Continuity without controller wake-relay"
        ) from None
    if not isinstance(value, dict):
        raise WakeRelayError(f"remote wake {step} on {host} returned an unexpected receipt")
    return value


def relay_pass_remote(
    *,
    host: str,
    root: str,
    project_id: str,
    consumer: str = DEFAULT_CONSUMER,
    endpoint: str = "continuity-remote-cli",
    timeout: float = 30.0,
    remote_data_root: str | None = None,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    delivery_timeout_seconds: float = 30.0,
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    group_window_seconds: float = DEFAULT_GROUP_WINDOW_SECONDS,
    forwarder=None,
) -> dict[str, Any]:
    """One pass from the controller host: claim over SSH, deliver here, report.

    The state host owns the cursor and retry state; this host only performs
    the delivery, so the controller session stays reachable.
    """

    forwarder = forwarder or _forward
    _validate_relay_options(
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        delivery_timeout_seconds=delivery_timeout_seconds,
        max_retry_attempts=max_retry_attempts,
        group_window_seconds=group_window_seconds,
    )
    common = [
        "controller",
        "wake-relay",
        "--project-id",
        project_id,
        "--consumer",
        consumer,
        "--max-retry-attempts",
        str(max_retry_attempts),
    ]
    if remote_data_root:
        common += ["--data-root", remote_data_root]
    started = time.monotonic()
    reserved = _remote_json(
        forwarder,
        [
            *common,
            "--claim",
            "--max-events",
            str(max_events),
            "--retry-delay-seconds",
            str(retry_delay_seconds),
            "--max-retry-delay-seconds",
            str(max_retry_delay_seconds),
            "--max-output-bytes",
            "131072",
        ],
        step="claim",
        host=host,
        root=root,
        endpoint=endpoint,
        timeout=timeout,
    )
    rows = reserved.get("rows")
    if not isinstance(rows, list):
        raise WakeRelayError(f"remote wake claim on {host} returned no rows list")
    targets = reserved.get("targets") if isinstance(reserved.get("targets"), dict) else {}
    outcome: dict[str, Any] = {
        "applied": 0,
        "stale": 0,
        "record_errors": [],
        "delivered": [],
        "failed": [],
        "held": [],
    }
    valid_rows: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("wake_event_id"), str):
            outcome["record_errors"].append("remote claim carried a malformed row")
            continue
        valid_rows.append(row)
    for group_results in _delivery_batches(
        valid_rows,
        targets,
        timeout_seconds=delivery_timeout_seconds,
        group_window_seconds=group_window_seconds,
        # An older state host would refuse a deferred result.
        can_hold=reserved.get("holds") is True,
        started=started,
    ):
        try:
            applied = _remote_json(
                forwarder,
                [
                    *common,
                    "--report",
                    "--results-json",
                    json.dumps(group_results, ensure_ascii=False),
                ],
                step="report",
                host=host,
                root=root,
                endpoint=endpoint,
                timeout=timeout,
            )
        except (OSError, ValueError) as exc:
            # The request stays claimed on the state host and is retried after
            # its backoff; the local log keeps the reason.
            for item in group_results:
                outcome["record_errors"].append(f"{item['wake_event_id']}: {str(exc)[:_MAX_REMOTE_ERROR_CHARS]}")
            continue
        for key in ("applied", "stale"):
            outcome[key] += int(applied.get(key) or 0)
        for key in ("delivered", "failed", "held"):
            outcome[key] += applied.get(key) or []
        outcome["record_errors"] += applied.get("record_errors") or []
        outcome["pending"] = applied.get("pending")
    plan = reserved.get("capture", {}).get(project_id)
    if plan:
        from .project_memory_capture import collect

        try:
            payload = [{"project_id": project_id, "capture": collect(plan)}]
            receipt = _remote_json(
                forwarder, [*common, "--report", "--results-json", json.dumps(payload, ensure_ascii=False)],
                step="capture", host=host, root=root, endpoint=endpoint, timeout=timeout,
            )
            outcome["record_errors"] += receipt.get("record_errors") or []
        except (OSError, ValueError):
            outcome["record_errors"].append("owner message report failed; will retry")
    return {
        "consumer": consumer,
        "projects": [project_id],
        "remote": host,
        "scanned": int(reserved.get("scanned") or 0),
        "deferred": int(reserved.get("deferred") or 0),
        "skipped": int(reserved.get("skipped") or 0),
        **({"waiting_external": int(reserved["waiting_external"])} if reserved.get("waiting_external") else {}),
        "rows": len(rows),
        **outcome,
    }


def relay(
    data_root,
    *,
    project_id: str | None,
    all_projects: bool,
    consumer: str,
    once: bool = False,
    poll_seconds: float = 1.0,
    log=None,
    remote: dict[str, Any] | None = None,
    **kwargs,
) -> dict[str, Any]:
    """Poll passes until stopped; a failing pass is logged and retried.

    One process delivers for a project at a time. Another one stands by without
    claiming and takes over when the holder exits or dies.
    """

    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("--poll-seconds must be finite and positive")
    set_host_policy(
        t3_executable=kwargs.pop("t3_executable", None),
        allow_command_targets=kwargs.pop("allow_command_targets", False),
    )
    if remote:
        if not project_id or all_projects:
            raise ValueError(
                "--remote needs exactly one --project-id; the --remote-root maps to "
                "one registered project on the state host"
            )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", remote["host"]):
            raise ValueError("--remote must be an SSH alias (letters, digits, _ . @ -)")
        if not str(remote.get("root") or "").startswith("/"):
            raise ValueError("--remote-root must be the registered absolute project root")
        timeout = 30.0 if remote.get("timeout") is None else float(remote["timeout"])
        if not 0 < timeout <= 86400:
            raise ValueError("--remote-timeout must be 0–86400 seconds")

        def run_pass() -> dict[str, Any]:
            if not owns(project_id):
                return _standby(consumer, [project_id])
            return relay_pass_remote(
                host=remote["host"],
                root=remote["root"],
                project_id=project_id,
                consumer=consumer,
                endpoint=remote.get("endpoint") or "continuity-remote-cli",
                timeout=timeout,
                remote_data_root=remote.get("data_root"),
                **kwargs,
            )

    else:
        def run_pass() -> dict[str, Any]:
            # Resolve --all-projects per pass so a project registered after the
            # relay started is picked up without a restart.
            selected = selected_projects(data_root, project_id, all_projects)
            projects = [item for item in selected if owns(item)]
            if not projects:
                return _standby(consumer, selected)
            pass_kwargs = dict(kwargs)
            if not once:
                pass_kwargs.setdefault("coalesce", True)
            return relay_once(
                data_root, project_ids=projects, consumer=consumer, **pass_kwargs
            )

    from . import controller_wake_service

    owned: set[str] = set()
    with contextlib.ExitStack() as locks:

        def owns(item: str) -> bool:
            if item not in owned:
                try:
                    # Per user, not per --data-root: relays that send to one
                    # thread must meet here however they were started.
                    locks.enter_context(
                        controller_wake_service.single_instance(
                            default_data_root() / "controller-wake-targets", item
                        )
                    )
                except WakeRelayError:
                    return False
                owned.add(item)
            return True

        while True:
            try:
                result = run_pass()
            except (OSError, ValueError) as exc:
                if once:
                    raise
                result = {
                    "consumer": consumer,
                    "error": str(exc)[:512],
                    "next_step": "the relay keeps polling; fix the named cause on the state host or target",
                }
            if log:
                log(json.dumps(result, ensure_ascii=False, sort_keys=True))
            if once:
                return result
            time.sleep(poll_seconds)


def _standby(consumer: str, projects: list[str]) -> dict[str, Any]:
    return {
        "consumer": consumer,
        "projects": projects,
        "standby": True,
        "reason": "another relay process on this host delivers for this project",
        "delivered": [],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _remote_options(leaf) -> None:
    leaf.add_argument(
        "--remote",
        dest="relay_remote",
        metavar="HOST",
        help="SSH alias of the state host; claim/report run there, delivery runs here",
    )
    leaf.add_argument(
        "--remote-root",
        dest="relay_remote_root",
        metavar="/abs/root",
        help="registered absolute project root on the state host (required with --remote)",
    )
    leaf.add_argument(
        "--remote-data-root",
        dest="relay_remote_data_root",
        metavar="DIR",
        help="data root on the state host when it differs from that host's default",
    )
    leaf.add_argument(
        "--remote-endpoint",
        dest="relay_remote_endpoint",
        metavar="ENDPOINT",
        default="continuity-remote-cli",
        help="remote CLI endpoint name on the state host (default: continuity-remote-cli)",
    )
    leaf.add_argument(
        "--remote-timeout",
        dest="relay_remote_timeout",
        metavar="SECONDS",
        type=float,
        default=30.0,
        help="SSH call timeout per claim/report (default: 30)",
    )


def _relay_options(leaf, *, service: bool) -> None:
    leaf.add_argument(
        "--consumer",
        metavar="NAME",
        default=DEFAULT_CONSUMER,
        help="stable cursor name; one relay per data root (default: controller-wake-relay)",
    )
    leaf.add_argument(
        "--max-events",
        metavar="N",
        type=int,
        default=100,
        help="wake requests claimed per pass, 1–500 (default: 100)",
    )
    leaf.add_argument(
        "--retry-delay-seconds",
        metavar="SECONDS",
        type=float,
        default=1.0,
        help="first retry delay of a failed delivery (default: 1)",
    )
    leaf.add_argument(
        "--max-retry-delay-seconds",
        metavar="SECONDS",
        type=float,
        default=_MAX_RETRY_DELAY_SECONDS,
        help="exponential backoff cap (default and highest effective value: 60)",
    )
    leaf.add_argument(
        "--max-retry-attempts",
        metavar="N",
        type=int,
        default=DEFAULT_MAX_RETRY_ATTEMPTS,
        help=f"journal wake-failed up to attempt N and mark the wake exhausted; it is still retried (default: {DEFAULT_MAX_RETRY_ATTEMPTS}; 0 = journal all)",
    )
    leaf.add_argument(
        "--delivery-timeout-seconds",
        metavar="SECONDS",
        type=float,
        default=30.0,
        help="kill the target command after this long (default: 30)",
    )
    leaf.add_argument(
        "--group-window-seconds",
        metavar="SECONDS",
        type=float,
        default=DEFAULT_GROUP_WINDOW_SECONDS,
        help=f"command targets: group job ends finishing within this window (default: {int(DEFAULT_GROUP_WINDOW_SECONDS)}); a T3 thread gets all waiting wakes in one notice; 0 disables grouping",
    )
    leaf.add_argument(
        "--t3-executable",
        metavar="PATH",
        help="T3 CLI this relay runs for t3-thread targets (default: t3 on PATH; "
        "a login service may need the absolute path)",
    )
    leaf.add_argument(
        "--allow-command-targets",
        action="store_true",
        help="also run command-type wake targets on this host (off by default: the "
        "target comes from the state host)",
    )
    if not service:
        leaf.add_argument(
            "--poll-seconds",
            metavar="SECONDS",
            type=float,
            default=1.0,
            help="sleep between passes without --once (default: 1)",
        )


def register_cli(leaves) -> None:
    wake_target = leaves.add_parser(
        "wake-target",
        help="register where worker-end wake messages go: a T3 thread or a command",
        description=(
            "Store the project's controller wake target (no credentials). Worker "
            "completion appends controller.wake-requested; `wake-relay` delivers it. "
            "With an active controller lease only the lease holder may change it."
        ),
    )
    wake_target_actions = wake_target.add_subparsers(
        dest="wake_target_action", required=True
    )
    for action, purpose in (
        ("set", "store or replace the target"),
        ("show", "print the target and the next command"),
        ("clear", "remove the target; pending wakes stay queued"),
    ):
        leaf = wake_target_actions.add_parser(action, help=purpose, description=purpose)
        leaf.set_defaults(
            handler=command,
            controller_action="wake-target",
            format="json",
            max_output_bytes=8192,
        )
        leaf.add_argument("--project-id", metavar="ID", required=True)
        leaf.add_argument("--data-root", metavar="DIR")
        leaf.add_argument("--format", choices=("brief", "json"), default="json")
        leaf.add_argument("--max-output-bytes", type=int, default=8192)
        if action in {"set", "clear"}:
            leaf.add_argument(
                "--owner",
                metavar="NAME",
                help="controller lease owner; defaults to CONTINUITY_CONTROLLER",
            )
            add_controller_token(leaf, "--token")
        if action == "set":
            leaf.add_argument(
                "--type",
                dest="target_type",
                choices=TARGET_TYPES,
                required=True,
                help=(
                    "t3-thread runs `t3 thread send THREAD -`; command runs argv with "
                    "the message on stdin"
                ),
            )
            leaf.add_argument("--thread", metavar="ID", help="T3 thread ID for --type t3-thread")
            leaf.add_argument(
                "--t3-executable",
                metavar="PATH",
                help="t3 binary (default: t3 on PATH); use an absolute path for login services",
            )
            leaf.add_argument(
                "--argv-json",
                metavar="JSON",
                help="JSON string array for --type command, e.g. '[\"send-mail\", \"-\"]'",
            )

    wake_relay = leaves.add_parser(
        "wake-relay",
        help="deliver controller.wake-requested events to the wake target with backoff",
        description=(
            "Claim pending worker-end wake requests with a persistent cursor, "
            "deliver each to the project's wake target and journal "
            "controller.wake-delivered / controller.wake-failed. Runs on the state "
            "host, or on the controller host with --remote so reads/writes go to "
            "the state host over SSH while delivery happens here."
        ),
    )
    wake_relay.set_defaults(
        handler=command,
        controller_action="wake-relay",
        wake_relay_action="run",
        format="json",
        max_output_bytes=8192,
    )
    wake_relay.add_argument("--project-id", metavar="ID", help="one registered project")
    wake_relay.add_argument(
        "--all-projects", action="store_true", help="relay every registered project"
    )
    wake_relay.add_argument(
        "--data-root", metavar="DIR", help="local data root for the lock and log"
    )
    wake_relay.add_argument("--once", action="store_true", help="one pass, then exit")
    wake_relay.add_argument(
        "--log-file", metavar="PATH", help="append each pass as one JSON line"
    )
    wake_relay.add_argument("--format", choices=("brief", "json"), default="json")
    wake_relay.add_argument("--max-output-bytes", type=int, default=8192)
    _relay_options(wake_relay, service=False)
    _remote_options(wake_relay)
    # Protocol flags used by --remote over SSH; not part of the public surface.
    wake_relay.add_argument("--claim", action="store_true", help=argparse.SUPPRESS)
    wake_relay.add_argument("--report", action="store_true", help=argparse.SUPPRESS)
    wake_relay.add_argument("--results-json", help=argparse.SUPPRESS)

    relay_actions = wake_relay.add_subparsers(
        dest="wake_relay_action", metavar="{setup,service,test}"
    )
    test_leaf = relay_actions.add_parser(
        "test",
        help="record a test wake request and wait until the relay delivers it",
    )
    test_leaf.set_defaults(handler=command, controller_action="wake-relay", wake_relay_action="test")
    test_leaf.add_argument("--project-id", metavar="ID", required=True)
    test_leaf.add_argument("--data-root", metavar="DIR")
    test_leaf.add_argument("--root", default=".")
    test_leaf.add_argument("--wait-seconds", type=float, default=45.0)
    test_leaf.add_argument("--format", choices=("brief", "json"), default="json")
    test_leaf.add_argument("--max-output-bytes", type=int, default=8192)
    setup_leaf = relay_actions.add_parser(
        "setup",
        help="connect this controller session in one step: target, relay service and a test message",
        description=(
            "Run on the host of the controller session. Registers this T3 thread "
            "(--thread or T3CODE_THREAD_ID) as the wake target, on the state host with "
            "--remote; installs the relay as a login service with the absolute t3 path; "
            "then delivers one test message to the thread."
        ),
    )
    setup_leaf.set_defaults(handler=command, controller_action="wake-relay", wake_relay_action="setup")
    setup_leaf.add_argument("--project-id", metavar="ID", required=True)
    setup_leaf.add_argument("--data-root", metavar="DIR")
    setup_leaf.add_argument("--thread", metavar="ID", help="T3 thread ID (default: T3CODE_THREAD_ID)")
    setup_leaf.add_argument("--t3-executable", metavar="PATH", help="T3 CLI (default: t3 on PATH, resolved to an absolute path)")
    setup_leaf.add_argument("--owner", metavar="NAME", help="controller lease owner on the state host")
    add_controller_token(setup_leaf, "--token")
    setup_leaf.add_argument("--no-service", action="store_true", help="register and test only; run the relay yourself")
    setup_leaf.add_argument("--no-test", action="store_true", help="do not send the test message")
    setup_leaf.add_argument("--format", choices=("brief", "json"), default="json")
    setup_leaf.add_argument("--max-output-bytes", type=int, default=8192)
    _remote_options(setup_leaf)

    service = relay_actions.add_parser(
        "service",
        help="install the relay as a login service (systemd user / launchd / Windows Run)",
    )
    service_commands = service.add_subparsers(dest="service_command", required=True)
    for action, purpose in (
        ("install", "write the login unit and start it"),
        ("uninstall", "remove the login unit"),
        ("status", "show installation, process and queue state"),
    ):
        leaf = service_commands.add_parser(action, help=purpose, description=purpose)
        leaf.set_defaults(
            handler=command,
            controller_action="wake-relay",
            wake_relay_action="service",
            service_command=action,
            format="json",
            max_output_bytes=8192,
            poll_seconds=1.0,
            once=False,
            log_file=None,
        )
        leaf.add_argument("--data-root", metavar="DIR")
        leaf.add_argument("--project-id", metavar="ID", help="one registered project")
        leaf.add_argument("--all-projects", action="store_true")
        _relay_options(leaf, service=True)
        _remote_options(leaf)
        leaf.add_argument("--format", choices=("brief", "json"), default="json")
        leaf.add_argument("--max-output-bytes", type=int, default=8192)
        if action == "install":
            leaf.add_argument(
                "--no-start", action="store_true", help="write the unit without starting it"
            )


def _service_remote(args) -> dict[str, Any] | None:
    if not args.relay_remote:
        return None
    return {
        "host": args.relay_remote,
        "root": args.relay_remote_root,
        "data_root": args.relay_remote_data_root,
        "endpoint": args.relay_remote_endpoint,
        "timeout": args.relay_remote_timeout,
    }


def command(args) -> int:
    from .planning_api import render

    if args.controller_action == "wake-target":
        if args.wake_target_action == "set":
            try:
                argv = json.loads(args.argv_json) if args.argv_json else None
            except ValueError:
                raise ValueError(
                    "--argv-json must be a JSON string array, e.g. '[\"prog\", \"arg\"]'"
                ) from None
            value = set_target(
                args.data_root,
                args.project_id,
                target_type=args.target_type,
                thread=args.thread,
                t3_executable=args.t3_executable,
                argv=argv,
                owner=args.owner,
                token=args.token,
            )
        elif args.wake_target_action == "show":
            value = show_target(args.data_root, args.project_id)
        else:
            value = clear_target(
                args.data_root,
                args.project_id,
                owner=args.owner,
                token=args.token,
            )
    elif args.controller_action == "wake-relay":
        from . import controller_wake_service

        if args.wake_relay_action == "test":
            value = test_relay(args.data_root, args.project_id, wait_seconds=args.wait_seconds)
        elif args.wake_relay_action == "setup":
            remote = _service_remote(args)
            if remote and not remote.get("root"):
                raise ValueError("--remote needs --remote-root, the project root registered on the state host")
            value = setup(
                args.data_root,
                project_id=args.project_id,
                thread=args.thread,
                t3_executable=args.t3_executable,
                remote=remote,
                owner=args.owner,
                token=args.token,
                service=not args.no_service,
                test=not args.no_test,
            )
        elif args.wake_relay_action == "service":
            if args.service_command == "install":
                value = controller_wake_service.install(
                    args.data_root,
                    project_id=args.project_id,
                    all_projects=args.all_projects,
                    consumer=args.consumer,
                    poll_seconds=args.poll_seconds,
                    max_events=args.max_events,
                    retry_delay_seconds=args.retry_delay_seconds,
                    max_retry_delay_seconds=args.max_retry_delay_seconds,
                    max_retry_attempts=args.max_retry_attempts,
                    delivery_timeout_seconds=args.delivery_timeout_seconds,
                    group_window_seconds=args.group_window_seconds,
                    remote=_service_remote(args),
                    t3_executable=args.t3_executable,
                    allow_command_targets=args.allow_command_targets,
                    start=not args.no_start,
                )
            elif args.service_command == "uninstall":
                value = controller_wake_service.uninstall(
                    None if args.all_projects else args.project_id
                )
            else:
                value = controller_wake_service.status(
                    args.data_root, consumer=args.consumer,
                    project_id=None if args.all_projects else args.project_id,
                )
        elif args.claim or args.report:
            # State-host side of --remote: one bounded claim or one report.
            if args.claim and args.report:
                raise ValueError("choose --claim or --report, not both")
            if args.once or args.relay_remote:
                raise ValueError("--claim/--report are single protocol calls; drop --once/--remote")
            projects = selected_projects(args.data_root, args.project_id, args.all_projects)
            # Short protocol calls from relays on other hosts share one consumer
            # state file: wait for the lock briefly instead of failing.
            with controller_wake_service.single_instance(args.data_root, wait_seconds=15.0):
                if args.claim:
                    value = claim(
                        args.data_root,
                        project_ids=projects,
                        consumer=args.consumer,
                        max_events=args.max_events,
                        retry_delay_seconds=args.retry_delay_seconds,
                        max_retry_delay_seconds=args.max_retry_delay_seconds,
                    )
                else:
                    try:
                        results = json.loads(args.results_json or "")
                    except ValueError:
                        raise ValueError("--results-json must be a JSON array of results") from None
                    value = report(
                        args.data_root,
                        project_ids=projects,
                        consumer=args.consumer,
                        results=results,
                        max_retry_attempts=args.max_retry_attempts,
                    )
        else:
            log = (
                controller_wake_service.LogFile(Path(args.log_file))
                if args.log_file
                else None
            )
            scope = None if args.all_projects else args.project_id
            with controller_wake_service.single_instance(args.data_root, scope):
                value = relay(
                    args.data_root,
                    project_id=args.project_id,
                    all_projects=args.all_projects,
                    consumer=args.consumer,
                    once=args.once,
                    poll_seconds=args.poll_seconds,
                    max_events=args.max_events,
                    retry_delay_seconds=args.retry_delay_seconds,
                    max_retry_delay_seconds=args.max_retry_delay_seconds,
                    max_retry_attempts=args.max_retry_attempts,
                    delivery_timeout_seconds=args.delivery_timeout_seconds,
                    group_window_seconds=args.group_window_seconds,
                    remote=_service_remote(args),
                    t3_executable=args.t3_executable,
                    allow_command_targets=args.allow_command_targets,
                    log=log,
                )
    else:
        raise ValueError("unsupported controller wake action")
    print(render(value, format=args.format, max_output_bytes=args.max_output_bytes))
    return 0


__all__ = [
    "DEFAULT_GROUP_WINDOW_SECONDS",
    "DELIVERY_STATES",
    "WakeRelayError",
    "acknowledge_task_wakes",
    "claim",
    "clear_target",
    "list_external_waits",
    "list_wake_deliveries",
    "mark_wake_failed",
    "mark_wake_sent",
    "relay",
    "relay_once",
    "relay_pass_remote",
    "report",
    "request_wake",
    "selected_projects",
    "set_target",
    "show_target",
    "supersede_task_wakes",
    "unacknowledged_job_ends",
]
