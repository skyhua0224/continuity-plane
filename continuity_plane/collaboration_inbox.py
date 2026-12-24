"""Durable local inbox with explicit acknowledgements; no provider execution."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import shlex
from typing import Any
import uuid

from .collaboration_registry import (
    CollaborationRegistryError,
    _ASSIGNEE_RE,
    _ID_RE,
    _atomic_write,
    _load,
    _locked,
    _now,
    _record_change,
    default_data_root,
    project_data_dir,
)
from .json_stream import JSONStream
from .vocabulary_memory import _SECRET_RE


RECIPIENT_MESSAGE_LIMIT = 1000
RECIPIENT_WARNING_COUNT = RECIPIENT_MESSAGE_LIMIT * 8 // 10
# Releases up to 0.1.0a54 reject a larger inbox. Acknowledged messages are archived
# to stay inside both bounds; sends that cannot fit are refused.
COMPACT_MESSAGE_COUNT = RECIPIENT_MESSAGE_LIMIT
COMPACT_BYTES = 4 * 1024 * 1024
# A send stops short of the read bound, so later acknowledgements still fit.
INBOX_SEND_BYTES = 60 * 1024 * 1024
INBOX_READ_BYTES = 64 * 1024 * 1024


def _path(data_root: Path | str | None, project_id: str) -> Path:
    directory = project_data_dir(data_root or default_data_root(), project_id)
    if not (directory / "project.json").is_file():
        raise CollaborationRegistryError("project is not registered")
    return directory / "inbox.json"


_SCHEMA_VERSION = "context.collaboration-inbox/v1alpha1"
_MESSAGE_FIELDS = {
    "message_id",
    "sender",
    "recipient",
    "body",
    "task_id",
    "created_at",
    "acknowledged_at",
}


def _check_read_bound(path: Path) -> None:
    if path.exists() and path.stat().st_size > INBOX_READ_BYTES:
        raise CollaborationRegistryError("inbox exceeds its bounded storage limit")


def _check_message(item: Any) -> None:
    if (
        not isinstance(item, dict)
        or set(item) != _MESSAGE_FIELDS
        or not all(
            isinstance(item[key], str)
            for key in ("message_id", "sender", "recipient", "body", "created_at")
        )
    ):
        raise CollaborationRegistryError("inbox message fields are invalid")


def _messages(path: Path) -> list[dict[str, Any]]:
    _check_read_bound(path)
    document = _load(path)
    if document is None:
        return []
    if document.get("schema_version") != _SCHEMA_VERSION or not isinstance(
        document.get("messages"), list
    ):
        raise CollaborationRegistryError("inbox is invalid")
    messages = document["messages"]
    for item in messages:
        _check_message(item)
    if len({item["message_id"] for item in messages}) != len(messages):
        raise CollaborationRegistryError("inbox message IDs must be unique")
    return messages


def _stream_messages(path: Path) -> Iterator[dict[str, Any]]:
    """Yield the inbox one checked row at a time, for readers that keep few rows.

    The same checks as ``_messages``; some can only fail after the last row, so
    consume the whole iterator before using what it yielded.
    """
    _check_read_bound(path)
    identities: set[str] = set()
    schema = None
    listed = False
    try:
        with JSONStream(path) as document:
            if document.is_blank():
                return
            for key in document.object_keys():
                if key == "schema_version":
                    schema = document.read_value()
                elif key == "messages":
                    listed = True
                    for item in document.array_values():
                        _check_message(item)
                        if item["message_id"] in identities:
                            raise CollaborationRegistryError(
                                "inbox message IDs must be unique"
                            )
                        identities.add(item["message_id"])
                        yield item
                else:
                    document.skip_value()
            document.finish()
    except FileNotFoundError:
        return
    except CollaborationRegistryError:
        raise
    except (OSError, ValueError) as exc:
        raise CollaborationRegistryError(
            f"collaboration document is unreadable: {exc}"
        ) from exc
    if schema != _SCHEMA_VERSION or not listed:
        raise CollaborationRegistryError("inbox is invalid")


def _document(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "context.collaboration-inbox/v1alpha1",
        "messages": messages,
    }


def _encoded_bytes(value: Any) -> int:
    """Size of a value as ``_atomic_write`` lays it out."""
    return len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")) + 1


def _archive_path(path: Path, message_id: str) -> Path:
    return path.parent / "inbox-archive" / (message_id + ".json")


def _ack_all_command(data_root, project_id: str, recipient: str) -> str:
    command = ["continuity", "collaboration", "inbox", "ack"]
    if data_root and Path(data_root).resolve() != default_data_root().resolve():
        command += ["--data-root", str(data_root)]
    command += ["--project-id", project_id, "--recipient", recipient]
    return shlex.join([*command, "--all", "--limit", str(RECIPIENT_MESSAGE_LIMIT)])


def _retention_warnings(
    data_root, project_id: str, messages: list[dict[str, Any]], recipient: str | None
) -> list[dict[str, Any]]:
    # Only unacknowledged messages count: acknowledged ones are archived on demand.
    counts = Counter(
        m["recipient"] for m in messages if m["acknowledged_at"] is None
    )
    return [
        {
            "recipient": name,
            "unacknowledged": count,
            "limit": RECIPIENT_MESSAGE_LIMIT,
            "command": _ack_all_command(data_root, project_id, name),
        }
        for name, count in sorted(counts.items())
        if count >= RECIPIENT_WARNING_COUNT and recipient in (None, name)
    ]


def retention_warnings(data_root, *, project_id, recipient=None):
    """Recipients close enough to their limit that sends to them may soon fail."""
    messages = _messages(_path(data_root, project_id))
    return _retention_warnings(data_root, project_id, messages, recipient)


def unread_summary(data_root, *, project_id, recipient=None):
    messages = _messages(_path(data_root, project_id))
    rows = [
        r
        for r in messages
        if r["acknowledged_at"] is None
        and (recipient is None or r["recipient"] == recipient)
    ]
    recipient_arg = recipient or "<member>"
    base = f"--project-id {project_id} --recipient {recipient_arg}"
    try:
        from .controller_wake import unacknowledged_job_ends

        job_ends = unacknowledged_job_ends(data_root, project_id)
    except (OSError, ValueError):
        job_ends = []
    summary = {
        "count": len(rows),
        "unit": "unacknowledged inbox messages",
        "oldest_at": min((r["created_at"] for r in rows), default=None),
        "recipient": recipient,
        "scope": "recipient" if recipient else "project",
        "list_command": f"continuity collaboration inbox list {base}",
        "acknowledge_command": (
            f"continuity collaboration inbox ack {base} --message-id <message-id>"
        ),
        "bulk_ack_command": (
            f"continuity collaboration inbox ack {base} "
            "--before <timezone-ISO-8601> --limit 1000"
        ),
        "ack_all_command": (
            f"continuity collaboration inbox ack {base} --all --limit 1000"
        ),
        "archive_command": (
            f"continuity collaboration inbox archive {base} --limit 1000"
        ),
        "acknowledgement": "Acknowledged messages leave the unread count; archive then moves acknowledged messages to recoverable storage without deleting them.",
    }
    warnings = _retention_warnings(data_root, project_id, messages, recipient)
    if warnings:
        summary["retention_warnings"] = warnings
    if job_ends:
        summary["unacknowledged_job_ends"] = job_ends
        summary["unacknowledged_job_ends_count"] = len(job_ends)
    return summary


def generated_message_id(sender: str, *, now: datetime | None = None) -> str:
    """Return a lowercase, bounded, collision-resistant message identity."""
    if not isinstance(sender, str) or not sender:
        raise CollaborationRegistryError("sender is required to generate a message ID")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    slug = re.sub(r"[^a-z0-9._-]+", "-", sender.casefold()).strip("-._")
    slug = (slug or "message")[:48]
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ").lower()
    return f"{slug}-{stamp}-{uuid.uuid4().hex[:8]}"


def _archivable(path: Path, messages: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Acknowledged messages, oldest first, that can move without overwriting a file."""
    for row in messages:
        if row["acknowledged_at"] is None:
            continue
        if _load(_archive_path(path, row["message_id"])) in (None, row):
            yield row


def _write_archive(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write archive copies; the caller then removes the rows from the inbox."""
    for row in rows:
        target = _archive_path(path, row["message_id"])
        old = _load(target)
        if old is not None and old != row:
            raise CollaborationRegistryError(
                "archive conflict; original inbox preserved"
            )
        if old is None:
            _atomic_write(target, row)


def _make_room(
    data_root, project_id: str, path: Path, messages: list[dict], item: dict
) -> list[dict[str, Any]]:
    """Choose the acknowledged messages to archive so that ``item`` can be added."""
    recipient = item["recipient"]
    chosen = []
    kept = [*messages, item]
    candidates = _archivable(
        path, sorted(messages, key=lambda message: message["created_at"])
    )
    while (
        len(kept) > COMPACT_MESSAGE_COUNT
        or _encoded_bytes(_document(kept)) > COMPACT_BYTES
    ):
        try:
            row = next(candidates)
        except StopIteration:
            counts = Counter(
                message["recipient"] for message in messages
                if message["acknowledged_at"] is None
            )
            leaders = sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))[:3]
            top_recipients = [
                {"recipient": name, "unacknowledged": count}
                for name, count in leaders
            ]
            commands = [
                _ack_all_command(data_root, project_id, name)
                for name, _ in leaders
            ]
            command = commands[0] if commands else _ack_all_command(
                data_root, project_id, recipient
            )
            summary = ", ".join(f"{name}: {count}" for name, count in leaders)
            raise CollaborationRegistryError(
                f"inbox for recipient {recipient} is full: {counts[recipient]} "
                f"unacknowledged messages for this recipient; project storage limit "
                f"({COMPACT_MESSAGE_COUNT} messages, {COMPACT_BYTES} bytes). "
                f"Top unacknowledged recipients: {summary}. After handling their "
                f"messages, run: {'; '.join(commands) or command}",
                recipient=recipient,
                unacknowledged=counts[recipient],
                top_recipients=top_recipients,
                command=command,
                commands=commands,
            ) from None
        chosen.append(row)
        kept.remove(row)
    return chosen


def send_message(
    data_root: Path | str | None,
    *,
    project_id: str,
    message_id: str | None = None,
    sender: str,
    recipient: str,
    body: str,
    task_id: str | None = None,
) -> dict[str, Any]:
    message_id = message_id or generated_message_id(sender)
    if (
        not isinstance(message_id, str)
        or not _ID_RE.fullmatch(message_id)
        or not _ASSIGNEE_RE.fullmatch(sender)
        or not _ASSIGNEE_RE.fullmatch(recipient)
    ):
        raise CollaborationRegistryError("message ID, sender or recipient is invalid")
    if (
        not isinstance(body, str)
        or not body.strip()
        or len(body.encode("utf-8")) > 2048
    ):
        raise CollaborationRegistryError(
            "message body must contain 1..2048 UTF-8 bytes; use a file reference for longer handoffs"
        )
    path = _path(data_root, project_id)
    if _SECRET_RE.search(body):
        raise CollaborationRegistryError(
            "credential assignments must not be stored in inbox messages; use a protected reference"
        )
    with _locked(path):
        messages = _messages(path)
        existing = next((m for m in messages if m["message_id"] == message_id), None)
        payload = {
            "message_id": message_id,
            "sender": sender,
            "recipient": recipient,
            "body": body,
            "task_id": task_id,
        }
        archived = _load(_archive_path(path, message_id))
        if archived is not None:
            if any(archived.get(k) != v for k, v in payload.items()):
                raise CollaborationRegistryError(
                    "archived message ID already exists with different content"
                )
            return archived  # A retry is not a new notification.
        if existing:
            if any(existing[k] != v for k, v in payload.items()):
                raise CollaborationRegistryError(
                    "message ID already exists with different content"
                )
            return existing
        item = {**payload, "created_at": _now(), "acknowledged_at": None}
        evicted = _make_room(data_root, project_id, path, messages, item)
        identities = {row["message_id"] for row in evicted}
        kept = [m for m in messages if m["message_id"] not in identities] + [item]
        document = _document(kept)
        if _encoded_bytes(document) > INBOX_SEND_BYTES:
            raise CollaborationRegistryError(
                "inbox storage limit reached by unacknowledged messages; acknowledge "
                "handled messages (see: continuity collaboration inbox unread "
                f"--project-id {project_id}) before sending"
            )
        _write_archive(path, evicted)
        _atomic_write(path, document)
        for name, count in Counter(row["recipient"] for row in evicted).items():
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                "message.archived",
                None,
                recipient=name,
                count=count,
                automatic=True,
            )
        _record_change(
            Path(data_root or default_data_root()),
            project_id,
            "message.sent",
            task_id,
            recipient=recipient,
            message_id=message_id,
        )
        return item


def list_archived(
    data_root: Path | str | None, *, project_id: str, recipient: str, limit: int = 3
) -> list[dict[str, Any]]:
    """The recipient's newest archived messages, oldest first."""
    if not _ASSIGNEE_RE.fullmatch(recipient) or not 1 <= limit <= 1000:
        raise CollaborationRegistryError("recipient or inbox limit is invalid")
    directory = _path(data_root, project_id).parent / "inbox-archive"
    rows = [
        row
        for file in directory.glob("*.json")
        if (row := _load(file)) and row.get("recipient") == recipient
    ]
    rows.sort(key=lambda row: (row["created_at"], row["message_id"]))
    return rows[-limit:]


def list_messages(
    data_root: Path | str | None, *, project_id: str, recipient: str, limit: int = 3
) -> list[dict[str, Any]]:
    if not _ASSIGNEE_RE.fullmatch(recipient) or not 1 <= limit <= 1000:
        raise CollaborationRegistryError("recipient or inbox limit is invalid")
    # Streamed: long-lived MCP servers list often and must not hold a document
    # of up to INBOX_READ_BYTES for a few rows.
    rows: list[dict[str, Any]] = []
    for row in _stream_messages(_path(data_root, project_id)):
        if (
            len(rows) < limit
            and row["recipient"] == recipient
            and row["acknowledged_at"] is None
        ):
            rows.append(row)
    return rows


def archive(data_root, *, project_id, recipient, limit=100, before=None):
    """Move only acknowledged messages to recoverable per-ID immutable files."""
    if not _ASSIGNEE_RE.fullmatch(recipient) or not 1 <= limit <= 1000:
        raise CollaborationRegistryError("recipient or archive limit is invalid")
    cutoff = None
    if before is not None:
        try:
            cutoff = datetime.fromisoformat(before.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise CollaborationRegistryError(
                "archive before must be ISO-8601"
            ) from None
        if cutoff.tzinfo is None:
            raise CollaborationRegistryError("archive before must include a timezone")
    path = _path(data_root, project_id)
    with _locked(path):
        messages = _messages(path)
        selected = [
            r
            for r in messages
            if r["recipient"] == recipient
            and r["acknowledged_at"] is not None
            and (
                cutoff is None
                or datetime.fromisoformat(r["acknowledged_at"].replace("Z", "+00:00"))
                <= cutoff
            )
        ][:limit]
        _write_archive(path, selected)
        identities = {r["message_id"] for r in selected}
        _atomic_write(
            path,
            _document([r for r in messages if r["message_id"] not in identities]),
        )
        if selected:
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                "message.archived",
                None,
                recipient=recipient,
                count=len(selected),
            )
    return {
        "archived": len(selected),
        "unacknowledged_preserved": True,
        "deleted": False,
        "recovery": str(path.parent / "inbox-archive"),
        "duplicate_sends_suppressed": True,
    }


def acknowledge_many(
    data_root,
    *,
    project_id,
    recipient,
    before=None,
    all_messages=False,
    limit=1000,
    now=None,
):
    """Acknowledge one recipient's messages in a bounded, explicit batch."""
    if not _ASSIGNEE_RE.fullmatch(recipient) or not 1 <= limit <= 1000:
        raise CollaborationRegistryError("recipient or acknowledgment limit is invalid")
    if all_messages and before is not None:
        raise CollaborationRegistryError("choose --all or --before, not both")
    if not all_messages and before is None:
        raise CollaborationRegistryError(
            "bulk acknowledgement requires --all or --before"
        )
    cutoff = None
    if before is not None:
        try:
            cutoff = datetime.fromisoformat(before.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise CollaborationRegistryError(
                "acknowledge before must be ISO-8601"
            ) from None
        if cutoff.tzinfo is None:
            raise CollaborationRegistryError(
                "acknowledge before must include a timezone"
            )
    acknowledged_at = (now or datetime.now(UTC)).isoformat()
    path = _path(data_root, project_id)
    with _locked(path):
        messages = _messages(path)
        selected = []
        for item in messages:
            if (
                item["recipient"] != recipient
                or item["acknowledged_at"] is not None
                or (
                    cutoff is not None
                    and datetime.fromisoformat(
                        item["created_at"].replace("Z", "+00:00")
                    )
                    > cutoff
                )
            ):
                continue
            selected.append(item)
            if len(selected) >= limit:
                break
        for item in selected:
            item["acknowledged_at"] = acknowledged_at
        if selected:
            _atomic_write(path, _document(messages))
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                "message.acknowledged-bulk",
                None,
                recipient=recipient,
                count=len(selected),
                before=before,
                all=all_messages,
                first_message_id=selected[0]["message_id"],
                last_message_id=selected[-1]["message_id"],
            )
    return {
        "status": "acknowledged",
        "recipient": recipient,
        "count": len(selected),
        "limit": limit,
        "before": before,
        "all": all_messages,
        "message_ids": [item["message_id"] for item in selected],
    }


def acknowledge(
    data_root: Path | str | None, *, project_id: str, recipient: str, message_id: str
) -> dict[str, Any]:
    path = _path(data_root, project_id)
    with _locked(path):
        messages = _messages(path)
        item = next(
            (
                m
                for m in messages
                if m["message_id"] == message_id and m["recipient"] == recipient
            ),
            None,
        )
        if item is None:
            # A send may have archived it after it was acknowledged.
            if _ID_RE.fullmatch(message_id or ""):
                archived = _load(_archive_path(path, message_id))
                if archived and archived.get("recipient") == recipient:
                    return archived
            raise CollaborationRegistryError("message is not in this recipient's inbox")
        if item["acknowledged_at"] is None:
            item["acknowledged_at"] = _now()
            _atomic_write(path, _document(messages))
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                "message.acknowledged",
                item.get("task_id"),
                recipient=recipient,
                message_id=message_id,
            )
        return item
