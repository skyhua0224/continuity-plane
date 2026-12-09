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
import hashlib
import json
import math
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    _atomic_write,
    _locked,
    _now,
    _record_change,
    default_data_root,
    iter_changes,
    list_projects,
)
from .execution_lifecycle import LOST_REASONS
from .project_context import _load, _path

WAKE_TARGET_SCHEMA = "context.controller-wake-target/v1alpha1"
WAKE_REQUEST_SCHEMA = "context.controller-wake-request/v1alpha1"
RELAY_STATE_SCHEMA = "context.controller-wake-relay/v1alpha1"
REQUEST_EVENT = "controller.wake-requested"
DELIVERED_EVENT = "controller.wake-delivered"
FAILED_EVENT = "controller.wake-failed"
TARGET_TYPES = ("t3-thread", "command")
DEFAULT_CONSUMER = "controller-wake-relay"
DEFAULT_MAX_RETRY_ATTEMPTS = 30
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


class WakeRelayError(ValueError):
    """A wake relay operation was refused; the message names the next step."""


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
        previous = document.get("controller_wake_target")
        document["controller_wake_target"] = target
        if not isinstance(previous, dict) or "controller_wake_since" not in document:
            # Wake for jobs that end from now on; history is not news.
            from .collaboration_registry import latest_change_cursor

            document["controller_wake_since"] = latest_change_cursor(
                Path(data_root or default_data_root()), project_id=project_id
            )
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
) -> dict[str, Any] | None:
    """Append one idempotent wake request without performing external I/O.

    One wake per job end; `event_suffix` names a further wake for the same job
    while it runs (a long silence or wait), which must not use up the end wake.
    """

    outcome = "lost" if reason in LOST_REASONS else status
    next_tool, next_action = _next_tool(status, outcome)
    next_action = next_action.format(project=project_id, task=task_id)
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
        "report_summary": _summary_first_line(report),
        "next_tool": next_tool,
        "next_action": next_action,
        "finished_at": finished_at or _now(),
        "headline": headline,
        # One bounded line from the job's output (job_trace); absent when unreadable.
        "usage": usage[:240] if isinstance(usage, str) and usage.strip() else None,
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    try:
        return _record_change(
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
    return min(maximum, base * (2 ** max(0, attempt - 1)))


def _validate_relay_options(
    *,
    max_events: int,
    retry_delay_seconds: float,
    max_retry_delay_seconds: float,
    delivery_timeout_seconds: float | None = None,
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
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


def _reserve(
    state: dict[str, Any],
    row: dict[str, Any],
    *,
    now: float,
    retry_delay_seconds: float,
    max_retry_delay_seconds: float,
) -> dict[str, Any]:
    """Mark a request in flight with its next retry already scheduled.

    A relay that dies between claim and report therefore retries after the
    backoff instead of stalling forever.
    """

    attempt = int(row.get("attempt") or 0) + 1
    retry_at = now + _retry_seconds(attempt, retry_delay_seconds, max_retry_delay_seconds)
    state["pending"][row["wake_event_id"]] = {**row, "attempt": attempt, "retry_at": retry_at}
    return {**row, "attempt": attempt}


def claim(
    data_root,
    *,
    project_ids: list[str],
    consumer: str,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    max_output_bytes: int = CLAIM_BYTE_BUDGET,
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
    )
    state = _load_relay_state(data_root, consumer)
    now = time.time()
    rows: list[dict[str, Any]] = []
    size = 512
    summary = {"scanned": 0, "deferred": 0, "skipped": 0}

    def remember_delivered(wake_event_id: str) -> None:
        state["pending"].pop(wake_event_id, None)
        state["delivered"][wake_event_id] = _now()

    def try_reserve(row: dict[str, Any]) -> bool:
        nonlocal size
        encoded = len(json.dumps(row, ensure_ascii=False).encode()) + 1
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
            )
        )
        return True

    for wake_event_id, pending in list(state["pending"].items()):
        if pending.get("project_id") not in project_ids:
            continue
        if _delivery_exists(data_root, pending["project_id"], wake_event_id):
            remember_delivered(wake_event_id)
            continue
        if float(pending.get("retry_at", 0)) > now:
            summary["deferred"] += 1
            continue
        if len(rows) >= max_events or not try_reserve(pending):
            break

    for project_id in project_ids:
        if len(rows) >= max_events:
            break
        if project_id not in state["cursors"]:
            # A new relay or a newly targeted project starts where the target was
            # set (or at the present), instead of replaying every past job end.
            state["cursors"][project_id] = _start_cursor(data_root, project_id)
        cursor = int(state["cursors"][project_id])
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
            if wake_event_id in state["pending"] or wake_event_id in state["delivered"]:
                state["cursors"][project_id] = raw["cursor"]
                continue
            if _delivery_exists(data_root, project_id, wake_event_id):
                state["cursors"][project_id] = raw["cursor"]
                state["delivered"][wake_event_id] = _now()
                continue
            # Reserve before advancing so an over-budget row is read again
            # by the next claim instead of being skipped forever.
            if not try_reserve(row):
                break
            state["cursors"][project_id] = raw["cursor"]
            summary["scanned"] += 1

    _bound(state)
    _save_relay_state(data_root, state)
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
        "rows": rows,
        "targets": targets,
        "pending": len(state["pending"]),
        "cursors": {project: int(state["cursors"].get(project, 0)) for project in project_ids},
    }


def _record_delivery(
    data_root,
    project_id: str,
    pending: dict[str, Any],
    *,
    delivery_seconds: float | None,
) -> None:
    wake_event_id = pending["wake_event_id"]
    finished_at = _parse_time(pending.get("finished_at"))
    now = time.time()
    fields = {
        "event_id": _delivery_id(wake_event_id),
        "wake_event_id": wake_event_id,
        "job_id": pending.get("job_id"),
        "attempt_id": pending.get("attempt_id"),
        "delivered_at": _now(),
        "attempts": int(pending.get("attempt") or 1),
        "latency_seconds": (
            round(max(0.0, now - finished_at), 3) if finished_at is not None else None
        ),
        "delivery_seconds": delivery_seconds,
    }
    _record_change(
        Path(data_root or default_data_root()),
        project_id,
        DELIVERED_EVENT,
        pending.get("task_id"),
        **{key: value for key, value in fields.items() if value is not None},
    )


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
        retry_at=None if exhausted else retry_time,
        exhausted=exhausted,
        error=error[:512],
    )


def report(
    data_root,
    *,
    project_ids: list[str],
    consumer: str,
    results: list[dict[str, Any]],
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
) -> dict[str, Any]:
    """Apply delivery results to the claimed requests and journal them.

    Results whose request is no longer pending with the same attempt number
    are stale (a relay that already lost the claim) and are ignored.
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
    }
    for result in results:
        wake_event_id = result.get("wake_event_id") if isinstance(result, dict) else None
        pending = (
            state["pending"].get(wake_event_id) if isinstance(wake_event_id, str) else None
        )
        if (
            pending is None
            or pending.get("project_id") not in project_ids
            or type(result.get("attempt")) is not int
            or int(pending.get("attempt") or 0) != result["attempt"]
        ):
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
                )
            except (OSError, ValueError) as exc:
                outcome["record_errors"].append(f"{wake_event_id}: {str(exc)[:200]}")
            state["pending"].pop(wake_event_id, None)
            state["delivered"][wake_event_id] = _now()
            outcome["delivered"].append(
                {
                    "wake_event_id": wake_event_id,
                    "job_id": pending.get("job_id"),
                    "task_id": pending.get("task_id"),
                    "project_id": project_id,
                    "attempts": int(pending.get("attempt") or 1),
                }
            )
        elif result.get("outcome") == "failed":
            attempt = int(pending.get("attempt") or 1)
            exhausted = bool(max_retry_attempts) and attempt >= max_retry_attempts
            error = str(result.get("error") or "wake delivery failed")[:512]
            try:
                _record_failure(
                    data_root, project_id, pending, error=error, exhausted=exhausted
                )
            except (OSError, ValueError, KeyError, TypeError) as exc:
                outcome["record_errors"].append(f"{wake_event_id}: {str(exc)[:200]}")
            if exhausted:
                state["pending"].pop(wake_event_id, None)
                state["exhausted"][wake_event_id] = _now()
            outcome["failed"].append(
                {
                    "wake_event_id": wake_event_id,
                    "job_id": pending.get("job_id"),
                    "task_id": pending.get("task_id"),
                    "project_id": project_id,
                    "retry_count": attempt,
                    "retry_at": None
                    if exhausted
                    else datetime.fromtimestamp(float(pending["retry_at"]), UTC).isoformat(),
                    "exhausted": exhausted,
                    "error": error,
                }
            )
        else:
            raise ValueError("each result needs outcome=delivered or outcome=failed")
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
    lines.append(f"wake_event_id={row.get('wake_event_id', '')}")
    text = "\n".join(lines)
    return text.encode("utf-8")[:_MAX_MESSAGE_BYTES].decode("utf-8", "ignore")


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


def _deliver(
    row: dict[str, Any],
    target: dict[str, Any] | None,
    *,
    timeout_seconds: float,
) -> None:
    project_id = row.get("project_id", "")
    if target is None or target.get("type") == "invalid":
        raise WakeRelayError(
            (target or {}).get("error")
            or f"no controller wake target is configured for {project_id}; run: "
            + _SET_COMMAND.format(project=project_id)
        )
    if target["type"] == "t3-thread":
        thread = target.get("thread")
        if not isinstance(thread, str) or not _THREAD_RE.fullmatch(thread):
            raise WakeRelayError(
                "controller wake target thread is not a plain T3 thread ID; run "
                + _SET_COMMAND.format(project=project_id)
            )
        argv = [_HOST_POLICY["t3_executable"], "thread", "send", thread, "-"]
    elif target["type"] == "command":
        if not _HOST_POLICY["allow_command_targets"]:
            raise WakeRelayError(
                "this relay does not run command wake targets; restart it with "
                "--allow-command-targets on the host that should run them, or use "
                "--type t3-thread"
            )
        argv = target.get("argv")
        if not isinstance(argv, list) or not argv:
            raise WakeRelayError(
                "controller command wake target has no executable argv; run "
                "wake-target set again with --argv-json"
            )
    else:
        raise WakeRelayError(
            f"controller wake target type {target.get('type')!r} is unsupported; "
            "run wake-target set again with --type t3-thread or command"
        )
    try:
        completed = subprocess.run(
            argv,
            input=_message(project_id, row),
            text=True,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        raise WakeRelayError(
            f"wake target executable {argv[0]!r} was not found on this host; for a "
            "login service pass --t3-executable with the absolute path (see: which t3)"
        ) from None
    except subprocess.TimeoutExpired:
        raise WakeRelayError(
            f"wake target did not exit within {timeout_seconds:g} s; inspect the "
            "target session or raise --delivery-timeout-seconds"
        ) from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise WakeRelayError(
            f"wake delivery could not start ({type(exc).__name__}); check the target "
            "argv and the relay host"
        ) from None
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        suffix = f": {detail[-1][:256]}" if detail else ""
        raise WakeRelayError(
            f"wake target exited with code {completed.returncode}{suffix}; confirm "
            "the session/thread is reachable from the relay host"
        )


def _attempt(
    row: dict[str, Any],
    target: dict[str, Any] | None,
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Deliver one claimed request and shape the result for report()."""

    result: dict[str, Any] = {
        "wake_event_id": row["wake_event_id"],
        "attempt": int(row.get("attempt") or 1),
    }
    started = time.monotonic()
    try:
        _deliver(row, target, timeout_seconds=timeout_seconds)
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            **result,
            "outcome": "failed",
            "error": str(exc)[:512],
        }
    return {
        **result,
        "outcome": "delivered",
        "delivery_seconds": round(time.monotonic() - started, 3),
    }


# ---------------------------------------------------------------------------
# Relay passes
# ---------------------------------------------------------------------------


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
) -> dict[str, Any]:
    """One local pass: claim, deliver from this host, report."""

    _validate_relay_options(
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        delivery_timeout_seconds=delivery_timeout_seconds,
        max_retry_attempts=max_retry_attempts,
    )
    reserved = claim(
        data_root,
        project_ids=project_ids,
        consumer=consumer,
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
    )
    results = [
        _attempt(
            row,
            reserved["targets"].get(row["project_id"]),
            timeout_seconds=delivery_timeout_seconds,
        )
        for row in reserved["rows"]
    ]
    applied = report(
        data_root,
        project_ids=project_ids,
        consumer=consumer,
        results=results,
        max_retry_attempts=max_retry_attempts,
    )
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
):
    from .remote_cli import forward

    return forward(
        argv, host=host, root=root, endpoint=endpoint, timeout=timeout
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
        if token:
            argv += ["--token", token]
        steps["target"] = _remote_json(
            forwarder or _forward,
            argv,
            step="target registration",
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
) -> dict[str, Any]:
    response = forwarder(argv, host=host, root=root, endpoint=endpoint, timeout=timeout)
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
    }
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("wake_event_id"), str):
            outcome["record_errors"].append("remote claim carried a malformed row")
            continue
        result = _attempt(
            row,
            targets.get(row.get("project_id")),
            timeout_seconds=delivery_timeout_seconds,
        )
        try:
            applied = _remote_json(
                forwarder,
                [
                    *common,
                    "--report",
                    "--results-json",
                    json.dumps([result], ensure_ascii=False),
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
            outcome["record_errors"].append(f"{row['wake_event_id']}: {str(exc)[:300]}")
            continue
        for key in ("applied", "stale"):
            outcome[key] += int(applied.get(key) or 0)
        for key in ("delivered", "failed"):
            outcome[key] += applied.get(key) or []
        outcome["record_errors"] += applied.get("record_errors") or []
        outcome["pending"] = applied.get("pending")
    return {
        "consumer": consumer,
        "projects": [project_id],
        "remote": host,
        "scanned": int(reserved.get("scanned") or 0),
        "deferred": int(reserved.get("deferred") or 0),
        "skipped": int(reserved.get("skipped") or 0),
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
    """Poll passes until stopped; a failing pass is logged and retried."""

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
            projects = selected_projects(data_root, project_id, all_projects)
            return relay_once(
                data_root, project_ids=projects, consumer=consumer, **kwargs
            )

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
        default=300.0,
        help="exponential backoff cap (default: 300)",
    )
    leaf.add_argument(
        "--max-retry-attempts",
        metavar="N",
        type=int,
        default=DEFAULT_MAX_RETRY_ATTEMPTS,
        help=f"give up after N attempts with a final wake-failed (default: {DEFAULT_MAX_RETRY_ATTEMPTS}; 0 = never)",
    )
    leaf.add_argument(
        "--delivery-timeout-seconds",
        metavar="SECONDS",
        type=float,
        default=30.0,
        help="kill the target command after this long (default: 30)",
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
            leaf.add_argument(
                "--token",
                help="controller lease token; defaults to CONTINUITY_CONTROLLER_TOKEN",
            )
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
    setup_leaf.add_argument("--token", help="controller lease token on the state host")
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
    "WakeRelayError",
    "claim",
    "clear_target",
    "relay",
    "relay_once",
    "relay_pass_remote",
    "report",
    "request_wake",
    "selected_projects",
    "set_target",
    "show_target",
]
