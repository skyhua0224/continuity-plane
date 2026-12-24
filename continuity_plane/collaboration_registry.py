"""Generic, non-blocking project and task collaboration metadata."""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import mmap
import os
import re
import tempfile
import threading
import math
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from .release_version import VERSION


PROJECT_REGISTRATION_SCHEMA = "context.project-registration/v1alpha1"
DISPATCH_LEDGER_SCHEMA = "context.dispatch-ledger/v3alpha1"
GUARDED_DISPATCH_LEDGER_SCHEMA = "context.dispatch-ledger/v4alpha1"
PREVIOUS_DISPATCH_LEDGER_SCHEMA = "context.dispatch-ledger/v2alpha1"
LEGACY_DISPATCH_LEDGER_SCHEMA = "context.dispatch-ledger/v1alpha1"
TASK_CARD_SCHEMA = "context.task-card/v1alpha1"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_ASSIGNEE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
_RACY_NS = 2_000_000_000
_TASK_RECORD_MEMO: OrderedDict[tuple[str, str], tuple[tuple, dict[str, Any]]] = OrderedDict()
_TASK_RECORD_MEMO_LIMIT = 16
_TASK_RECORD_LOCK = threading.Lock()
_TASK_SCHEMA_HEADER = b'\n    {\n      "schema_version": "context.task-card/v1alpha1",\n      "task_id": "'
_CONTROL_RE = re.compile("[\x00-\x1f]")
_CONTROL_MULTILINE_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_PRIORITY = {"p0", "p1", "p2"}
_MODE = {"scout", "review", "patch", "integration", "cleanup", "infra", "decision"}
_TASK_STATUS = {
    "queued",
    "active",
    "blocked",
    "ready-for-review",
    "accepted",
    "rejected",
    "superseded",
    "dispatched",
    "completed",
    "merged",
}
_EFFECT_STATUS = {"queued", "approved", "rejected", "executed"}
_REPORT_POLICY = {
    "silent_until_stage_complete",
    "on_blocker",
    "on_decision",
    "verbose",
}


NEXT_ACTION_LIMIT = 4096  # handoff notes live in next_action


class CollaborationRegistryError(ValueError):
    """A collaboration document or operation is invalid."""

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        # Machine-readable hints the CLI adds to its JSON error (e.g. missing_argument).
        self.details = details


def default_data_root() -> Path:
    configured = os.environ.get("CONTINUITY_DATA_ROOT")
    if configured:
        return Path(configured).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "continuity"
    return Path.home() / ".local" / "share" / "continuity"


def project_data_dir(data_root: Path | str, project_id: str) -> Path:
    """Return a project's local collaboration data directory."""
    root = Path(data_root) if data_root is not None else default_data_root()
    return _project_dir(root, project_id)


def write_json_atomic(path: Path, document: dict[str, Any]) -> None:
    """Atomically write one collaboration JSON document."""
    _atomic_write(path, document)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write(path: Path, document: dict[str, Any]) -> None:
    if (
        isinstance(document, dict)
        and document.get("schema_version") == GUARDED_DISPATCH_LEDGER_SCHEMA
    ):
        document["writer_version"] = VERSION
        document["minimum_reader_schema"] = 4
        document["controller_fencing_required"] = True
    if (
        isinstance(document, dict)
        and document.get("schema_version") == DISPATCH_LEDGER_SCHEMA
    ):
        document["writer_version"] = VERSION
        active = [
            (r.get("assignee"), r.get("lane_id"))
            for r in document.get("tasks", [])
            if r.get("status") == "active"
        ]
        if (
            len(active) != len(set(active))
            or document.get("minimum_reader_schema") == 3
        ):
            document["minimum_reader_schema"] = 3
        else:
            document["schema_version"] = PREVIOUS_DISPATCH_LEDGER_SCHEMA
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _replace(temporary, path)
        from .persistent_storage import sync_directory

        sync_directory(path.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


if os.name == "nt":
    import msvcrt

    # msvcrt reports a held byte-range lock as EACCES or EDEADLOCK.
    _LOCK_BUSY = {errno.EACCES, errno.EDEADLOCK}

    def _lock_file(handle) -> None:
        # Lock byte 0. Windows allows locking past end of file, and the lock
        # file is never written, so readers and writers agree on the range.
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in _LOCK_BUSY:
                    raise
            time.sleep(0.01)

    def _unlock_file(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_file(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _unlock_file(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _replace(source: str, target: Path) -> None:
    # On Windows a lock-free reader holding the target open makes the rename
    # fail with a sharing violation. Readers close quickly, so retry briefly.
    attempts = 200 if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.01)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock a stable inode: the document itself is replaced by atomic writes.
    with path.with_name(path.name + ".lock").open("a+", encoding="utf-8") as handle:
        _lock_file(handle)
        try:
            yield
        finally:
            _unlock_file(handle)


def _read_text(path: Path) -> tuple[bytes | None, tuple | None]:
    """Read one document; the identity is None while metadata could still be racy."""
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            # Decoding bytes avoids the text layer's newline translation pass.
            content = stream.read()
    except FileNotFoundError:
        return None, None
    except (OSError, json.JSONDecodeError) as exc:
        raise CollaborationRegistryError(
            f"collaboration document is unreadable: {exc}"
        ) from exc
    return content, _stable_identity(info)


def _stable_identity(info: os.stat_result) -> tuple | None:
    # A file rewritten within the clock granularity could keep its metadata.
    if time.time_ns() - info.st_mtime_ns < _RACY_NS:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def _parse(content: bytes | str | None) -> dict[str, Any] | None:
    if content is None or not content.strip():
        return None
    try:
        document = json.loads(content)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise CollaborationRegistryError(
            f"collaboration document is unreadable: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise CollaborationRegistryError("collaboration document is invalid")
    return document


def _load(path: Path) -> dict[str, Any] | None:
    return _parse(_read_text(path)[0])


def _text(value: Any, field: str, limit: int = 4096, *, multiline=False) -> str:
    if not isinstance(value, str):
        raise CollaborationRegistryError(f"{field} must be a string")
    if not value.strip():
        raise CollaborationRegistryError(f"{field} must not be empty")
    size = len(value) if value.isascii() else len(value.encode("utf-8"))
    if size > limit:
        raise CollaborationRegistryError(
            f"{field} is too long: {size} bytes, limit {limit}"
        )
    if (_CONTROL_MULTILINE_RE if multiline else _CONTROL_RE).search(value):
        raise CollaborationRegistryError(
            f"{field} contains a control character"
            + ("" if multiline else " (newlines are not allowed)")
        )
    return value


def _string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise CollaborationRegistryError(f"{field} must be a list")
    result = [_text(item, field, 2048) for item in value]
    if len(result) != len(set(result)):
        raise CollaborationRegistryError(f"{field} must contain unique values")
    return result


def _absolute_path(value: Any, field: str) -> str:
    path = Path(_text(value, field, 4096))
    if not path.is_absolute():
        raise CollaborationRegistryError(f"{field} must be absolute")
    return str(path)


def _project_dir(data_root: Path, project_id: str) -> Path:
    if _ID_RE.fullmatch(project_id) is None:
        raise CollaborationRegistryError("project_id is invalid")
    return data_root / "projects" / project_id


def register_project(
    data_root: Path | str | None = None,
    *,
    project_id: str,
    control_root: Path | str,
    repository_roots: list[Path | str] | None = None,
) -> dict[str, Any]:
    """Register one project and its participating repository roots."""
    root = Path(data_root) if data_root is not None else default_data_root()
    if _ID_RE.fullmatch(project_id) is None:
        raise CollaborationRegistryError("project_id is invalid")
    control = str(Path(control_root).resolve())
    roots = [control]
    for item in repository_roots or []:
        path = str(Path(item).resolve())
        if path not in roots:
            roots.append(path)
    document = {
        "schema_version": PROJECT_REGISTRATION_SCHEMA,
        "project_id": project_id,
        "control_root": control,
        "repository_roots": roots,
        "updated_at": _now(),
    }
    target = _project_dir(root, project_id) / "project.json"
    with _locked(target):
        _atomic_write(target, document)
    return document


def list_projects(data_root: Path | str | None = None) -> list[dict[str, Any]]:
    root = Path(data_root) if data_root is not None else default_data_root()
    directory = root / "projects"
    if not directory.is_dir():
        return []
    result: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*/project.json")):
        document = _load(path)
        if document is None:
            continue
        if document.get(
            "schema_version"
        ) != PROJECT_REGISTRATION_SCHEMA or not isinstance(
            document.get("project_id"), str
        ):
            raise CollaborationRegistryError(
                f"unsupported project registration: {path}"
            )
        result.append(document)
    return result


def resolve_project(
    root: Path | str,
    data_root: Path | str | None = None,
) -> dict[str, Any] | None:
    """Resolve the registered project that contains ``root``.

    An exact registered control or repository root wins. Otherwise the deepest
    registered ancestor directory is used. When the walk leaves a linked Git
    worktree without a match, the same path inside the main checkout of its
    Git common dir, then the worktree's bound control root, are tried. The
    lookup never writes; an unregistered path returns ``None``.
    """
    requested = Path(root).resolve()
    index: dict[str, dict[str, Any]] = {}
    for project in list_projects(data_root):
        for value in (project.get("control_root"), *project.get("repository_roots", [])):
            if isinstance(value, str):
                index.setdefault(value, project)
    if not index:
        return None
    for candidate in (requested, *requested.parents):
        if str(candidate) in index:
            return index[str(candidate)]
        if _is_linked_checkout(candidate):
            match = _resolve_through_worktree(requested, candidate, index)
            if match is not None:
                return match
    return None


def _nearest_registered(
    path: Path, index: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    for candidate in (path, *path.parents):
        if str(candidate) in index:
            return index[str(candidate)]
    return None


def _is_linked_checkout(path: Path) -> bool:
    try:
        return (path / ".git").is_file()
    except OSError:
        return False


def _resolve_through_worktree(
    requested: Path, toplevel: Path, index: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Map a path inside a linked worktree to its main checkout or bound root."""
    from .workspace_binding import _bound_root, _common_dir

    common_dir = _common_dir(toplevel)
    if common_dir is None:
        return None
    candidates: list[Path] = []
    if common_dir.name == ".git":
        candidates.append(common_dir.parent / requested.relative_to(toplevel))
    bound = _bound_root(common_dir)
    if bound is not None:
        candidates.append(bound)
    for candidate in candidates:
        match = _nearest_registered(candidate, index)
        if match is not None:
            return match
    return None


def _validate_task(task: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "schema_version",
        "task_id",
        "lane_id",
        "mode",
        "priority",
        "status",
        "title",
        "objective",
        "next_action",
        "assignee",
        "worktree",
        "report_policy",
        "allowed_files",
        "preauthorized_effects",
        "queued_effects",
        "dependencies",
        "exit_criteria",
        "blocked_reason",
        "result",
        "branch",
        "commit",
        "verification",
        "landed_commit",
        "released_in",
        "created_at",
        "updated_at",
    }
    if not isinstance(task, dict) or set(task) != fields:
        raise CollaborationRegistryError("task fields are invalid")
    if task["schema_version"] != TASK_CARD_SCHEMA:
        raise CollaborationRegistryError("task schema is unsupported")
    for field in ("task_id", "lane_id"):
        if _ID_RE.fullmatch(str(task[field])) is None:
            raise CollaborationRegistryError(f"{field} is invalid")
    if task["mode"] not in _MODE:
        raise CollaborationRegistryError(
            f"task mode {task['mode']!r} is invalid; valid modes: {', '.join(sorted(_MODE))}"
        )
    if task["priority"] not in _PRIORITY:
        raise CollaborationRegistryError(
            f"task priority {task['priority']!r} is invalid; valid priorities: {', '.join(sorted(_PRIORITY))}"
        )
    if task["status"] not in _TASK_STATUS:
        raise CollaborationRegistryError(
            f"task status {task['status']!r} is invalid; valid statuses: {', '.join(sorted(_TASK_STATUS))}"
        )
    _text(task["title"], "title", 512)
    _text(task["objective"], "objective")
    _text(task["next_action"], "next_action", NEXT_ACTION_LIMIT)
    if (
        task["assignee"] is not None
        and _ASSIGNEE_RE.fullmatch(task["assignee"]) is None
    ):
        raise CollaborationRegistryError("assignee is invalid")
    if task["status"] == "active" and task["assignee"] is None:
        raise CollaborationRegistryError(
            "active task requires assignee; use task update --assignee ACTOR or task claim --assignee ACTOR"
        )
    if task["worktree"] is not None:
        _absolute_path(task["worktree"], "worktree")
    if task["report_policy"] not in _REPORT_POLICY:
        raise CollaborationRegistryError("report_policy is invalid")
    for field in (
        "allowed_files",
        "preauthorized_effects",
        "queued_effects",
        "dependencies",
        "exit_criteria",
    ):
        _string_list(task[field], field)
    if len(task["dependencies"]) > 64 or any(
        _ID_RE.fullmatch(value) is None for value in task["dependencies"]
    ):
        raise CollaborationRegistryError(
            "dependencies must contain at most 64 stable task IDs"
        )
    if task["task_id"] in task["dependencies"]:
        raise CollaborationRegistryError("task cannot depend on itself")
    if not task["exit_criteria"]:
        raise CollaborationRegistryError("exit_criteria must not be empty")
    overlap = set(task["preauthorized_effects"]) & set(task["queued_effects"])
    if overlap:
        raise CollaborationRegistryError(
            "effect cannot be both preauthorized and queued"
        )
    if task["blocked_reason"] is not None:
        _text(task["blocked_reason"], "blocked_reason")
    if task["result"] is not None:
        _text(task["result"], "result")
    if task["branch"] is not None:
        _text(task["branch"], "branch", 512)
    if task["commit"] is not None:
        if not isinstance(task["commit"], str) or not re.fullmatch(
            r"[0-9a-f]{7,64}", task["commit"]
        ):
            raise CollaborationRegistryError("commit is invalid")
    if task["verification"] is not None:
        _text(task["verification"], "verification", 4096)
    for field in ("landed_commit",):
        if task[field] is not None and (
            not isinstance(task[field], str)
            or not re.fullmatch(r"[0-9a-f]{7,64}", task[field])
        ):
            raise CollaborationRegistryError(f"{field} is invalid")
    if task["released_in"] is not None:
        _text(task["released_in"], "released_in", 256)
    _text(task["created_at"], "created_at", 64)
    _text(task["updated_at"], "updated_at", 64)
    return task


def _ledger_path(data_root: Path, project_id: str) -> Path:
    return _project_dir(data_root, project_id) / "dispatch.json"


def _changes_path(data_root: Path, project_id: str) -> Path:
    return _project_dir(data_root, project_id) / "changes.jsonl"


def _record_change(
    data_root: Path,
    project_id: str,
    event: str,
    task_id: str | None = None,
    **fields: Any,
) -> dict[str, Any] | None:
    path = _changes_path(data_root, project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        prefix = ""
        if fields.get("event_id"):
            from .journal_index import find_event

            existing = find_event(path, fields["event_id"])
            if existing is not None:
                return existing
        cursor = latest_change_cursor(data_root, project_id=project_id)
        try:
            with path.open("rb") as stream:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    prefix = "\n"
        except (FileNotFoundError, OSError):
            pass
        payload = {
            **fields,
            "cursor": cursor + 1,
            "observed_at": _now(),
            "event": event,
            "task_id": task_id,
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                prefix + json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
        return payload


def list_changes(
    data_root: Path | str | None,
    *,
    project_id: str,
    since: int = 0,
    max_results: int = 50,
) -> dict[str, Any]:
    root = Path(data_root) if data_root is not None else default_data_root()
    if (
        type(since) is not int
        or type(max_results) is not int
        or since < 0
        or max_results < 1
        or max_results > 500
    ):
        raise CollaborationRegistryError("since or max_results is invalid")
    path = _changes_path(root, project_id)
    if path.exists():
        from .journal_index import read_page

        # The index answers without parsing history; None means scan the journal.
        indexed = read_page(path, since, max_results)
        if indexed is not None:
            selected, total, high_water, corrupt = indexed
            return {
                "schema_version": "context.collaboration-changes/v1alpha1",
                "since": since,
                "next_cursor": selected[-1]["cursor"] if selected else since,
                "high_water_cursor": high_water,
                "changes": selected,
                "total_changes": total,
                "truncated": len(selected) < total,
                "corrupt_lines": corrupt,
            }
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    rows = []
    corrupt = 0
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            corrupt += 1
            continue
        if not isinstance(row, dict) or type(row.get("cursor")) is not int:
            corrupt += 1
            continue
        rows.append(row)
    rows.sort(key=lambda row: row["cursor"])
    pending = [row for row in rows if row["cursor"] > since]
    selected = pending[:max_results]
    return {
        "schema_version": "context.collaboration-changes/v1alpha1",
        "since": since,
        "next_cursor": selected[-1]["cursor"] if selected else since,
        "high_water_cursor": max([row["cursor"] for row in rows] or [0]),
        "changes": selected,
        "total_changes": len(pending),
        "truncated": len(selected) < len(pending),
        "corrupt_lines": corrupt,
    }


def iter_changes(
    data_root: Path | str | None,
    *,
    project_id: str,
    since: int = 0,
):
    """Stream valid appended events without repeatedly reparsing pages."""

    if type(since) is not int or since < 0:
        raise CollaborationRegistryError("since is invalid")
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _changes_path(root, project_id)
    try:
        from .journal_index import offset_after

        offset = offset_after(path, since) if since else 0
        with path.open("rb") as stream:
            stream.seek(offset)
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if (
                    isinstance(row, dict)
                    and type(row.get("cursor")) is int
                    and row["cursor"] > since
                ):
                    yield row
    except FileNotFoundError:
        return


def latest_change_cursor(data_root: Path | str | None, *, project_id: str) -> int:
    """Read the last valid cursor without parsing the full append-only history."""
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _changes_path(root, project_id)
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 1024 * 1024))
            lines = stream.read().splitlines()
    except FileNotFoundError:
        return 0
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and type(row.get("cursor")) is int:
            return row["cursor"]
    return 0


def change_cursor_at_or_before(
    data_root: Path | str | None,
    *,
    project_id: str,
    timestamp: str,
) -> int:
    """Find the newest event cursor at or before an ISO time by scanning backward."""
    cutoff = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if cutoff.tzinfo is None:
        raise CollaborationRegistryError("change cursor timestamp requires a timezone")
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _changes_path(root, project_id)
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return 0
    with stream:
        stream.seek(0, os.SEEK_END)
        position = stream.tell()
        carry = b""
        while position > 0:
            size = min(1024 * 1024, position)
            position -= size
            stream.seek(position)
            block = stream.read(size) + carry
            lines = block.split(b"\n")
            carry = lines[0] if position > 0 else b""
            if position > 0:
                lines = lines[1:]
            for line in reversed(lines):
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(row, dict) or type(row.get("cursor")) is not int:
                    continue
                try:
                    observed = datetime.fromisoformat(
                        str(row["observed_at"]).replace("Z", "+00:00")
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if observed.tzinfo is not None and observed <= cutoff:
                    return row["cursor"]
    return 0


def wait_for_changes(
    data_root,
    *,
    project_id: str,
    since: int = 0,
    event: str | list[str] | None = None,
    task_id: str | None = None,
    assignee: str | None = None,
    timeout_seconds: float = 300,
    poll_seconds: float = 0.1,
) -> dict[str, Any]:
    """Wait quietly for matching facts; never launch or wake another provider."""
    names = [event] if isinstance(event, str) else event
    if names is not None and (
        not isinstance(names, (list, tuple))
        or not names
        or any(
            not isinstance(name, str) or not name.strip() or len(name) > 128
            for name in names
        )
    ):
        raise CollaborationRegistryError(
            "event must be a nonempty event name or list of names"
        )
    events = set(names) if names is not None else None
    if (
        not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
        or not math.isfinite(poll_seconds)
        or poll_seconds <= 0
    ):
        raise CollaborationRegistryError("wait timeout/poll interval is invalid")
    deadline = time.monotonic() + timeout_seconds
    cursor = since
    while True:
        page = list_changes(
            data_root, project_id=project_id, since=cursor, max_results=500
        )
        selected = [
            row
            for row in page["changes"]
            if (events is None or row.get("event") in events)
            and (task_id is None or row.get("task_id") == task_id)
            and (assignee is None or row.get("assignee") == assignee)
        ]
        cursor = page["next_cursor"]
        page.update(since=since, changes=selected, timed_out=False)
        if selected:
            return page
        if time.monotonic() >= deadline:
            page["timed_out"] = True
            return page
        if not page["truncated"]:
            time.sleep(min(poll_seconds, max(0, deadline - time.monotonic())))


def _empty_ledger() -> dict[str, Any]:
    return {
        "schema_version": DISPATCH_LEDGER_SCHEMA,
        "writer_version": VERSION,
        "tasks": [],
        "effect_requests": [],
        "updated_at": _now(),
    }


def _load_ledger(data_root: Path, project_id: str) -> dict[str, Any]:
    path = _ledger_path(data_root, project_id)
    content, _ = _read_text(path)
    return _checked_ledger(_parse(content) or _empty_ledger())


def load_ledger_outline(
    data_root: Path | str | None, project_id: str, *, detail=None
) -> dict[str, Any]:
    """The ledger without its card details, which are most of the file.

    The details are read one card at a time and dropped. With `detail`, the
    value `detail(card_details)` is kept for each card instead. Every other
    member gets the checks of a full load. Read only: never write this back.
    """
    from .json_stream import JSONStream

    root = Path(data_root) if data_root is not None else default_data_root()
    document: dict[str, Any] = {}
    try:
        with JSONStream(_ledger_path(root, project_id)) as stream:
            for key in stream.object_keys():
                if key != "task_details":
                    document[key] = stream.read_value()
                    continue
                kept = document[key] = {}
                for task_id in stream.object_keys():
                    value = stream.read_value()
                    if detail is not None:
                        kept[task_id] = detail(value if isinstance(value, dict) else {})
            stream.finish()
    except (OSError, ValueError, AttributeError, TypeError):
        # Missing, empty or damaged: the full reader decides and words the error.
        document = _load_ledger(root, project_id)
        details = document.get("task_details") or {}
        document["task_details"] = (
            {
                key: detail(value if isinstance(value, dict) else {})
                for key, value in details.items()
            }
            if detail
            else {}
        )
        return document
    return _checked_ledger(document or _empty_ledger())


def _checked_ledger(document: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise CollaborationRegistryError("dispatch ledger is invalid")
    if document.get("schema_version") == GUARDED_DISPATCH_LEDGER_SCHEMA:
        document["controller_fencing_required"] = True
        document.setdefault("minimum_reader_schema", 4)
    if document.get("schema_version") == DISPATCH_LEDGER_SCHEMA and document.get(
        "tasks"
    ):
        document.setdefault("minimum_reader_schema", 3)
    if document.get("schema_version") in {
        LEGACY_DISPATCH_LEDGER_SCHEMA,
        PREVIOUS_DISPATCH_LEDGER_SCHEMA,
    }:
        document["schema_version"] = DISPATCH_LEDGER_SCHEMA
        document.setdefault("writer_version", "legacy")
    elif document.get("schema_version") not in {
        DISPATCH_LEDGER_SCHEMA,
        GUARDED_DISPATCH_LEDGER_SCHEMA,
    }:
        raise CollaborationRegistryError(
            "ledger was written by a newer Continuity build; upgrade this CLI/MCP before reading it"
        )
    # Sidecar metadata is forward-compatible: older alpha14 ledgers did not
    # contain report_policy or effect_requests.
    document.setdefault("effect_requests", [])
    for item in document.get("tasks", []):
        if isinstance(item, dict):
            item.setdefault("report_policy", "silent_until_stage_complete")
            item.setdefault("dependencies", [])
            item.setdefault("branch", None)
            item.setdefault("commit", None)
            item.setdefault("verification", None)
            item.setdefault("landed_commit", None)
            item.setdefault("released_in", None)
    tasks = [_validate_task(item) for item in document.get("tasks", [])]
    ids = [item["task_id"] for item in tasks]
    if len(ids) != len(set(ids)):
        raise CollaborationRegistryError("task_id must be unique")
    effects = document.get("effect_requests", [])
    if not isinstance(effects, list):
        raise CollaborationRegistryError("effect_requests must be a list")
    effect_ids = []
    for effect in effects:
        if not isinstance(effect, dict) or set(effect) != {
            "schema_version",
            "effect_id",
            "task_id",
            "requested_by",
            "effect",
            "target",
            "reason",
            "evidence_refs",
            "status",
            "created_at",
            "updated_at",
        }:
            raise CollaborationRegistryError("effect request fields are invalid")
        if effect["schema_version"] != "context.effect-request/v1alpha1":
            raise CollaborationRegistryError("effect request schema is unsupported")
        if _ID_RE.fullmatch(effect["effect_id"]) is None:
            raise CollaborationRegistryError("effect_id is invalid")
        _text(effect["task_id"], "effect.task_id")
        if _ASSIGNEE_RE.fullmatch(effect["requested_by"]) is None:
            raise CollaborationRegistryError("effect.requested_by is invalid")
        _text(effect["effect"], "effect.effect", 256)
        _text(effect["target"], "effect.target", 2048)
        _text(effect["reason"], "effect.reason")
        _string_list(effect["evidence_refs"], "effect.evidence_refs")
        if effect["status"] not in _EFFECT_STATUS:
            raise CollaborationRegistryError("effect.status is invalid")
        _text(effect["created_at"], "effect.created_at", 64)
        _text(effect["updated_at"], "effect.updated_at", 64)
        effect_ids.append(effect["effect_id"])
    if len(effect_ids) != len(set(effect_ids)):
        raise CollaborationRegistryError("effect_id must be unique")
    return document


def load_ledger_metadata(
    data_root: Path | str | None, project_id: str
) -> dict[str, Any]:
    """Read fence metadata without materializing task and event records."""
    from .json_stream import object_member

    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    try:
        if not path.exists():
            return {"controller_fencing_required": False}
        with path.open("rb") as stream:
            chunk = stream.read(65536)
            empty = not chunk.strip()
            while empty and (chunk := stream.read(65536)):
                empty = not chunk.strip()
        if empty:
            return {"controller_fencing_required": False}
        version = object_member(path, "schema_version")
        fenced = (
            True
            if version == GUARDED_DISPATCH_LEDGER_SCHEMA
            else object_member(path, "controller_fencing_required")
        )
    except (OSError, ValueError, UnicodeError) as exc:
        raise CollaborationRegistryError(
            f"collaboration document is unreadable: {exc}"
        ) from exc
    if version in {LEGACY_DISPATCH_LEDGER_SCHEMA, PREVIOUS_DISPATCH_LEDGER_SCHEMA}:
        version = DISPATCH_LEDGER_SCHEMA
    if version not in {DISPATCH_LEDGER_SCHEMA, GUARDED_DISPATCH_LEDGER_SCHEMA}:
        raise CollaborationRegistryError(
            "ledger was written by a newer Continuity build; upgrade this CLI/MCP before reading it"
        )
    return {
        "controller_fencing_required": (
            version == GUARDED_DISPATCH_LEDGER_SCHEMA or fenced is True
        )
    }


def load_task_record(
    data_root: Path | str | None, *, project_id: str, task_id: str
) -> dict[str, Any] | None:
    """Read one task and its detail record without materializing the ledger."""
    from .json_stream import JSONStream

    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    cache_key = (str(path), task_id)
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CollaborationRegistryError(
            f"collaboration document is unreadable: {exc}"
        ) from exc
    with stream:
        identity = _stable_identity(os.fstat(stream.fileno()))
        remembered = _recall_task_record(path, cache_key, identity)
        if remembered is not None:
            return remembered

        fast_record = None
        try:
            if os.fstat(stream.fileno()).st_size:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                    fast_record = _mapped_task_record(mapped, task_id)
        except (OSError, ValueError, UnicodeError):
            pass
    if fast_record is not None:
        _remember_task_record(path, cache_key, identity, fast_record)
        return fast_record

    task = None
    details = {}
    execution_binding = {}
    archived_entry = None
    version = None
    try:
        with JSONStream(path) as document:
            for key in document.object_keys():
                if key == "schema_version":
                    version = document.read_value()
                elif key == "tasks":
                    seen = set()
                    for item in document.array_values():
                        if not isinstance(item, dict):
                            raise CollaborationRegistryError("task fields are invalid")
                        item.setdefault("report_policy", "silent_until_stage_complete")
                        item.setdefault("dependencies", [])
                        item.setdefault("branch", None)
                        item.setdefault("commit", None)
                        item.setdefault("verification", None)
                        item.setdefault("landed_commit", None)
                        item.setdefault("released_in", None)
                        validated = _validate_task(item)
                        if validated["task_id"] in seen:
                            raise CollaborationRegistryError("task_id must be unique")
                        seen.add(validated["task_id"])
                        if validated["task_id"] == task_id:
                            task = validated
                elif key == "task_details":
                    for detail_id in document.object_keys():
                        if detail_id == task_id:
                            value = document.read_value()
                            if not isinstance(value, dict):
                                raise CollaborationRegistryError("task details are invalid")
                            details = value
                        else:
                            document.skip_value()
                elif key == "execution_bindings":
                    for binding_id in document.object_keys():
                        if binding_id == task_id:
                            value = document.read_value()
                            if not isinstance(value, dict):
                                raise CollaborationRegistryError(
                                    "execution binding is invalid"
                                )
                            execution_binding = value
                        else:
                            document.skip_value()
                elif key == "archived_tasks":
                    for archived_id in document.object_keys():
                        if archived_id == task_id:
                            value = document.read_value()
                            if isinstance(value, dict):
                                archived_entry = value
                        else:
                            document.skip_value()
                else:
                    document.skip_value()
            document.finish()
    except (OSError, ValueError, UnicodeError) as exc:
        if isinstance(exc, CollaborationRegistryError):
            raise
        raise CollaborationRegistryError(f"collaboration document is unreadable: {exc}") from exc

    if version in {LEGACY_DISPATCH_LEDGER_SCHEMA, PREVIOUS_DISPATCH_LEDGER_SCHEMA}:
        version = DISPATCH_LEDGER_SCHEMA
    if version not in {DISPATCH_LEDGER_SCHEMA, GUARDED_DISPATCH_LEDGER_SCHEMA}:
        raise CollaborationRegistryError(
            "ledger was written by a newer Continuity build; upgrade this CLI/MCP before reading it"
        )

    if task is None and isinstance(archived_entry, dict):
        from .task_lifecycle import _read_archive_record

        task = _read_archive_record(_project_dir(root, project_id), archived_entry, task_id)
        if task is not None:
            details = task.pop("details", {})
            task["archived"] = True
    record = {
        "task": task,
        "details": details,
        "execution_binding": execution_binding,
        "archived": bool(task and task.get("archived")),
    }
    if task is None:
        return None
    _remember_task_record(path, cache_key, identity, record)
    return record


def _is_current(path, identity) -> bool:
    try:
        return _stable_identity(path.stat()) == identity
    except OSError:
        return False


def _recall_task_record(path, cache_key, identity):
    if identity is None:
        return None
    with _TASK_RECORD_LOCK:
        for key in [k for k in _TASK_RECORD_MEMO if k[0] == str(path)]:
            if _TASK_RECORD_MEMO[key][0] != identity:
                del _TASK_RECORD_MEMO[key]
        memo = _TASK_RECORD_MEMO.get(cache_key)
        if memo is None or not _is_current(path, identity):
            return None
        _TASK_RECORD_MEMO.move_to_end(cache_key)
        return copy.deepcopy(memo[1])


def _remember_task_record(path, cache_key, identity, record) -> None:
    if identity is None or not _is_current(path, identity):
        return
    with _TASK_RECORD_LOCK:
        _TASK_RECORD_MEMO[cache_key] = (identity, copy.deepcopy(record))
        _TASK_RECORD_MEMO.move_to_end(cache_key)
        while len(_TASK_RECORD_MEMO) > _TASK_RECORD_MEMO_LIMIT:
            _TASK_RECORD_MEMO.popitem(last=False)


def _mapped_task_record(mapped, task_id):
    parts = _mapped_task_parts(mapped, task_id)
    return parts[0] if parts else None


def _mapped_task_parts(mapped, task_id):
    try:
        encoded_id = task_id.encode("ascii")
    except UnicodeEncodeError:
        return None
    task_key = _TASK_SCHEMA_HEADER + encoded_id + b'",'
    task_position = mapped.find(task_key)
    if task_position < 0 or mapped.find(task_key, task_position + len(task_key)) >= 0:
        return None
    schema = re.match(
        rb'\s*\{\s*"schema_version"\s*:\s*"([^\"]+)"', mapped[:256]
    )
    if schema is None or schema.group(1) not in {
        DISPATCH_LEDGER_SCHEMA.encode("ascii"),
        GUARDED_DISPATCH_LEDGER_SCHEMA.encode("ascii"),
        PREVIOUS_DISPATCH_LEDGER_SCHEMA.encode("ascii"),
        LEGACY_DISPATCH_LEDGER_SCHEMA.encode("ascii"),
    }:
        return None
    task_start = task_position
    task_end = _task_row_end(mapped, task_position)
    if task_start < 0 or task_end < 0:
        return None
    task = json.loads(mapped[task_start + 1 : task_end])
    if not isinstance(task, dict):
        raise CollaborationRegistryError("task fields are invalid")
    task.setdefault("report_policy", "silent_until_stage_complete")
    task.setdefault("dependencies", [])
    task.setdefault("branch", None)
    task.setdefault("commit", None)
    task.setdefault("verification", None)
    task.setdefault("landed_commit", None)
    task.setdefault("released_in", None)
    task = _validate_task(task)

    try:
        details_span = _section_entry(mapped, "task_details", encoded_id)
        binding_span = _section_entry(mapped, "execution_bindings", encoded_id)
    except ValueError:
        return None
    details = json.loads(mapped[slice(*details_span)]) if details_span else {}
    execution_binding = json.loads(mapped[slice(*binding_span)]) if binding_span else {}
    updated_key = b'\n  "updated_at": "'
    updated_position = mapped.find(updated_key)
    if updated_position < 0:
        updated_span = None
    else:
        updated_start = updated_position + len(updated_key)
        updated_end = mapped.find(b'"', updated_start)
        updated_span = (updated_start, updated_end) if updated_end >= 0 else None
    return (
        {
            "task": task,
            "details": details,
            "execution_binding": execution_binding,
            "archived": False,
        },
        (task_start, task_end),
        details_span,
        updated_span,
    )


def _section_entry(mapped, section, encoded_id):
    """Span of one entry's object in a top-level section; None when absent.

    The search ends with the section: the same id is also a key in others, and
    this span is what an update overwrites. ValueError means "parse the file".
    """
    header = b'\n  "' + section.encode("ascii") + b'": {'
    start = mapped.find(header)
    if start < 0:
        return None
    start += len(header)
    if mapped[start : start + 1] == b"}":
        return None
    end = mapped.find(b"\n  }", start)
    if end < 0 or mapped.find(header, start) >= 0:
        raise ValueError("section layout is not the expected one")
    entry_key = b'\n    "' + encoded_id + b'":'
    position = mapped.find(entry_key, start, end)
    if position < 0:
        return None
    position += len(entry_key)
    while position < end and mapped[position] in b" \t\r\n":
        position += 1
    if mapped[position] != 123:
        raise ValueError("section entry is not an object")
    entry_end = _matching_object_end(mapped, position)
    if not position < entry_end <= end:
        raise ValueError("section entry is not closed")
    return position, entry_end


def _task_row_end(mapped, position):
    comma_end = mapped.find(b"\n    },", position)
    last_end = mapped.find(b"\n    }\n  ]", position)
    ends = [end for end in (comma_end, last_end) if end >= 0]
    if not ends:
        return -1
    end = min(ends)
    return end + 6


def _matching_object_end(mapped, start):
    depth = 0
    in_string = False
    escaped = False
    for position in range(start, len(mapped)):
        value = mapped[position]
        if in_string:
            if escaped:
                escaped = False
            elif value == 92:
                escaped = True
            elif value == 34:
                in_string = False
        elif value == 34:
            in_string = True
        elif value == 123:
            depth += 1
        elif value == 125:
            depth -= 1
            if depth == 0:
                return position + 1
    return -1


def _indent_json(value, indentation, *, leading_newline=False):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    prefix = " " * indentation
    encoded = text.replace("\n", "\n" + prefix).encode("utf-8")
    if leading_newline:
        return b"\n" + prefix.encode("ascii") + encoded
    return encoded


def _replace_mapped_ranges(path, mapped, replacements, stream):
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            position = 0
            for start, end, value in sorted(replacements, key=lambda item: item[0]):
                if start < position or end < start:
                    raise CollaborationRegistryError("task record ranges overlap")
                while position < start:
                    length = min(65536, start - position)
                    output.write(mapped[position : position + length])
                    position += length
                output.write(value)
                position = end
            while position < len(mapped):
                length = min(65536, len(mapped) - position)
                output.write(mapped[position : position + length])
                position += length
            output.flush()
            os.fsync(output.fileno())
        mapped.close()
        stream.close()
        _replace(temporary, path)
        from .persistent_storage import sync_directory

        sync_directory(path.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _note_lane(ledger, task):
    peers = [
        r["task_id"]
        for r in ledger["tasks"]
        if r["task_id"] != task["task_id"]
        and r["status"] == "active"
        and r["assignee"] == task["assignee"]
        and r["lane_id"] == task["lane_id"]
    ]
    existing = ledger.get("task_details", {}).get(task["task_id"], {})
    if task["status"] == "active" and peers:
        ledger.setdefault("task_details", {}).setdefault(task["task_id"], {})[
            "planning_warnings"
        ] = [
            f"{len(peers)} other active cards share this assignee/lane; coordinate checkout and build scope before execution"
        ]
    elif existing.get("planning_warnings"):
        existing["planning_warnings"] = []


def _set_body(details, body, actor=None):
    """Record a card body; every changed text is a new revision with its sha256."""
    text = _text(body, "task body", 32768, multiline=True)
    digest = hashlib.sha256(text.encode()).hexdigest()
    previous = details.get("body")
    if previous == text and details.get("body_sha256") == digest:
        return False
    revision = 1 if previous is None else int(details.get("body_revision") or 1) + 1
    details.update(
        body=text,
        body_sha256=digest,
        body_revision=revision,
        body_updated_at=_now(),
    )
    if actor is not None:
        details["body_updated_by"] = actor
    return True


def dependencies_ready(task, tasks):
    archived = {}
    if isinstance(tasks, dict):
        archived = tasks.get("archived_tasks", {})
        tasks = tasks.get("tasks", [])
    by_id = {item["task_id"]: item for item in tasks}
    return all(
        (
            by_id.get(dependency_id, {}).get("status")
            or archived.get(dependency_id, {}).get("status")
        )
        in {"completed", "merged", "superseded"}
        for dependency_id in task.get("dependencies", [])
    )


_dependencies_ready = dependencies_ready


def add_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    lane_id: str,
    mode: str,
    priority: str,
    title: str,
    objective: str,
    next_action: str,
    exit_criteria: list[str],
    worktree: Path | str | None = None,
    allowed_files: list[str] | None = None,
    preauthorized_effects: list[str] | None = None,
    queued_effects: list[str] | None = None,
    dependencies: list[str] | None = None,
    assignee: str | None = None,
    report_policy: str = "silent_until_stage_complete",
    branch: str | None = None,
    commit: str | None = None,
    verification: str | None = None,
    landed_commit: str | None = None,
    released_in: str | None = None,
    body: str | None = None,
    actor: str | None = None,
    min_tier: str | None = None,
    only_families: list[str] | None = None,
    deny_models: list[str] | None = None,
    requires: list[str] | None = None,
    requires_policy: str | None = None,
    milestone_id: str | None = None,
    domains: list[str] | None = None,
    worker_kill_guard: str | None = None,
    origin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add a bounded task card without granting execution authority.

    origin records where an automatically created card came from (for example
    a native subagent run); it is stored with the card details, never trusted
    as authority.
    """
    if actor is not None and (
        not isinstance(actor, str) or _ASSIGNEE_RE.fullmatch(actor) is None
    ):
        raise CollaborationRegistryError("actor must be a valid stable assignee")
    root = Path(data_root) if data_root is not None else default_data_root()
    if milestone_id is not None:
        from .goals import milestone_exists

        if not milestone_exists(root, project_id, milestone_id):
            raise CollaborationRegistryError("milestone_id does not exist")
    if domains is not None and (
        not isinstance(domains, list)
        or len(domains) > 32
        or any(
            not isinstance(item, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", item)
            for item in domains
        )
    ):
        raise CollaborationRegistryError("domains must be a list of short labels")
    task = {
        "schema_version": TASK_CARD_SCHEMA,
        "task_id": task_id,
        "lane_id": lane_id,
        "mode": mode,
        "priority": priority,
        "status": "active" if assignee is not None else "queued",
        "title": title,
        "objective": objective,
        "next_action": next_action,
        "assignee": assignee,
        "worktree": str(Path(worktree).resolve()) if worktree is not None else None,
        "report_policy": report_policy,
        "allowed_files": list(allowed_files or []),
        "preauthorized_effects": list(preauthorized_effects or []),
        "queued_effects": list(queued_effects or []),
        "dependencies": list(dependencies or []),
        "exit_criteria": list(exit_criteria),
        "blocked_reason": None,
        "result": None,
        "branch": branch,
        "commit": commit,
        "verification": verification,
        "landed_commit": landed_commit,
        "released_in": released_in,
        "created_at": _now(),
        "updated_at": _now(),
    }
    task = _validate_task(task)
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        if any(item["task_id"] == task_id for item in ledger["tasks"]):
            raise CollaborationRegistryError("task_id already exists")
        if task["status"] == "active" and not dependencies_ready(task, ledger):
            # Declare the dependency graph up front: the card waits, queued,
            # and the claim/activate/dispatch gates keep it from starting.
            task["status"] = "queued"
        _note_lane(ledger, task)
        ledger["tasks"].append(task)
        if actor is not None:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "created_by"
            ] = actor
        if body is not None:
            _set_body(
                ledger.setdefault("task_details", {}).setdefault(task_id, {}),
                body,
                actor,
            )
        if milestone_id and milestone_id != "none":
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "milestone_id"
            ] = milestone_id
        if domains is not None:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "domains"
            ] = list(dict.fromkeys(domains))
        if origin is not None:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "origin"
            ] = _origin(origin)
        if _kill_guard_choice(worker_kill_guard) in {"on", "off"}:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "worker_kill_guard"
            ] = worker_kill_guard
        from .model_constraints import validate as validate_constraints

        constraints = validate_constraints(min_tier, deny_models, only_families)
        if constraints:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "model_constraints"
            ] = constraints
        from .runtime_env import validate_requirements

        requirements = validate_requirements(requires, requires_policy)
        if requirements:
            ledger.setdefault("task_details", {}).setdefault(task_id, {})[
                "runtime_requirements"
            ] = requirements
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        _record_change(
            root,
            project_id,
            "task.added",
            task_id,
            status=task["status"],
            assignee=task["assignee"],
            actor=actor,
        )
    return task


def _kill_guard_choice(value: Any) -> str | None:
    if value not in {None, "on", "off", "inherit"}:
        raise CollaborationRegistryError("worker-kill-guard must be on, off or inherit")
    return value


def _origin(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 32:
        raise CollaborationRegistryError("origin must be an object of at most 32 fields")
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode("utf-8")) > 4096:
        raise CollaborationRegistryError("origin must be at most 4 KiB")
    return json.loads(encoded)


_FAST_UPDATE_FALLBACK = object()


def _active_lane_peers(mapped, task):
    tasks_start = mapped.find(b'\n  "tasks": [')
    tasks_end = mapped.find(b"\n  ]", tasks_start)
    if tasks_start < 0 or tasks_end < 0:
        return None
    pattern = b'\n      "status": "active",'
    peers = []
    position = tasks_start
    while True:
        position = mapped.find(pattern, position, tasks_end)
        if position < 0:
            break
        task_start = mapped.rfind(b"\n    {", tasks_start, position + 1)
        task_end = _task_row_end(mapped, position)
        if task_start >= 0 and task_end >= 0 and task_end <= tasks_end:
            try:
                candidate = json.loads(mapped[task_start + 1 : task_end])
            except json.JSONDecodeError:
                candidate = None
            if (
                isinstance(candidate, dict)
                and candidate.get("schema_version") == TASK_CARD_SCHEMA
                and candidate.get("task_id") != task["task_id"]
                and candidate.get("assignee") == task["assignee"]
                and candidate.get("lane_id") == task["lane_id"]
            ):
                peers.append(candidate["task_id"])
        position += len(pattern)
    return peers


def _stream_progress_update(
    data_root, *, project_id, task_id, next_action, assignee, actor, dry_run
):
    path = _ledger_path(Path(data_root) if data_root is not None else default_data_root(), project_id)
    if not path.exists():
        return _FAST_UPDATE_FALLBACK
    with _locked(path):
        with path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return _FAST_UPDATE_FALLBACK
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                parts = _mapped_task_parts(mapped, task_id)
                if parts is None:
                    return _FAST_UPDATE_FALLBACK
                record, task_span, details_span, updated_span = parts
                if record["archived"]:
                    raise CollaborationRegistryError("task_id does not exist")
                task = copy.deepcopy(record["task"])
                details = copy.deepcopy(record["details"])
                if assignee is not None and assignee != task["assignee"]:
                    return _FAST_UPDATE_FALLBACK
                if task["status"] == "merged":
                    return _FAST_UPDATE_FALLBACK  # the full path recomputes its evidence gaps
                if task["status"] == "active":
                    if task["dependencies"]:
                        return _FAST_UPDATE_FALLBACK
                    peers = _active_lane_peers(mapped, task)
                    if peers is None:
                        return _FAST_UPDATE_FALLBACK
                else:
                    peers = []
                previous_assignee = task["assignee"]
                task["next_action"] = _text(next_action, "next_action", NEXT_ACTION_LIMIT)
                now = _now()
                task["updated_at"] = now
                if task["status"] == "active" and peers:
                    details["planning_warnings"] = [
                        f"{len(peers)} other active cards share this assignee/lane; coordinate checkout and build scope before execution"
                    ]
                elif details.get("planning_warnings"):
                    details["planning_warnings"] = []
                _validate_task(task)
                if dry_run:
                    return task
                replacements = [
                    (
                        task_span[0],
                        task_span[1],
                        _indent_json(task, 4, leading_newline=True),
                    )
                ]
                if details_span and details != record["details"]:
                    replacements.append(
                        (details_span[0], details_span[1], _indent_json(details, 4))
                    )
                if details_span is None and details != record["details"]:
                    return _FAST_UPDATE_FALLBACK
                if updated_span:
                    replacements.append(
                        (updated_span[0], updated_span[1], now.encode("utf-8"))
                    )
                _replace_mapped_ranges(path, mapped, replacements, stream)
        _record_change(
            Path(data_root) if data_root is not None else default_data_root(),
            project_id,
            "task.updated",
            task_id,
            status=task["status"],
            assignee=task["assignee"],
            actor=actor,
            previous_assignee=previous_assignee,
        )
        return task


def _stream_report_update(
    data_root,
    *,
    project_id,
    task_id,
    status,
    blocked_reason,
    result,
    branch,
    commit,
    verification,
    verification_data,
    report,
    actor,
    dry_run,
):
    path = _ledger_path(Path(data_root) if data_root is not None else default_data_root(), project_id)
    root = Path(data_root) if data_root is not None else default_data_root()
    if not path.exists():
        return _FAST_UPDATE_FALLBACK
    with _locked(path):
        with path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return _FAST_UPDATE_FALLBACK
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                parts = _mapped_task_parts(mapped, task_id)
                if parts is None:
                    return _FAST_UPDATE_FALLBACK
                record, task_span, details_span, updated_span = parts
                task = record["task"]
                details = record["details"]
                if (
                    record["archived"]
                    or details_span is None
                    or updated_span is None
                    or task.get("mode") == "review"
                    or details.get("subject_task")
                ):
                    return _FAST_UPDATE_FALLBACK
                if status not in {"ready-for-review", "blocked"}:
                    return _FAST_UPDATE_FALLBACK
                text = report.get("text", "") if isinstance(report, dict) else None
                if not isinstance(text, str) or not 1 <= len(text.encode()) <= 65536:
                    raise CollaborationRegistryError("report must contain 1–65536 bytes")
                task = copy.deepcopy(task)
                details = copy.deepcopy(details)
                previous_assignee = task["assignee"]
                for field, value in (
                    ("branch", branch),
                    ("commit", commit),
                    ("verification", verification),
                ):
                    if value is not None:
                        task[field] = value
                if verification_data is not None:
                    from .delivery_records import verification_record

                    verified = verification_record(verification_data, task.get("commit"))
                    details["verification_records"] = (
                        details.get("verification_records", []) + [verified]
                    )[-32:]
                writing_warnings = []
                try:
                    from .report_writing import lint_for_card

                    writing_warnings = lint_for_card(
                        text,
                        data_root=root,
                        project_id=project_id,
                        task=task,
                        details=details,
                    )
                except Exception:
                    pass
                details["report"] = {
                    "text": text,
                    "bytes": len(text.encode()),
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "recorded_at": _now(),
                    "commit": task.get("commit"),
                    **({"writing_warnings": writing_warnings} if writing_warnings else {}),
                }
                if writing_warnings:
                    details["writing_warnings"] = writing_warnings
                else:
                    details.pop("writing_warnings", None)
                if result is not None:
                    task["result"] = result
                if blocked_reason is not None:
                    task["blocked_reason"] = blocked_reason
                if status != "blocked":
                    task["blocked_reason"] = None
                if details.get("planning_warnings"):
                    details["planning_warnings"] = []
                task["status"] = status
                task["updated_at"] = _now()
                _validate_task(task)
                if dry_run:
                    return task
                updated_at = _now()
                _replace_mapped_ranges(
                    path,
                    mapped,
                    [
                        (
                            task_span[0],
                            task_span[1],
                            _indent_json(task, 4, leading_newline=True),
                        ),
                        (details_span[0], details_span[1], _indent_json(details, 4)),
                        (updated_span[0], updated_span[1], updated_at.encode("utf-8")),
                    ],
                    stream,
                )
        _record_change(
            root,
            project_id,
            "task.updated",
            task_id,
            status=status,
            assignee=task["assignee"],
            actor=actor,
            previous_assignee=previous_assignee,
        )
        return task


def _stream_append_check_changes(data_root, *, project_id, task_id, record):
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    if not path.exists():
        return _FAST_UPDATE_FALLBACK
    with _locked(path):
        with path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return _FAST_UPDATE_FALLBACK
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                parts = _mapped_task_parts(mapped, task_id)
                if parts is None:
                    return _FAST_UPDATE_FALLBACK
                current, _, details_span, updated_span = parts
                if current["task"] is None or details_span is None or updated_span is None:
                    return _FAST_UPDATE_FALLBACK
                details = copy.deepcopy(current["details"])
                changes = details.setdefault("check_changes", [])
                for existing in changes:
                    if (
                        existing.get("commit") == record["commit"]
                        and existing.get("base") == record["base"]
                        and existing.get("files") == record["files"]
                    ):
                        return existing, False
                changes.append(record)
                del changes[:-32]
                updated_at = _now()
                _replace_mapped_ranges(
                    path,
                    mapped,
                    [
                        (details_span[0], details_span[1], _indent_json(details, 4)),
                        (updated_span[0], updated_span[1], updated_at.encode("utf-8")),
                    ],
                    stream,
                )
                return record, True


def set_task_origin(
    data_root: Path | str | None,
    project_id: str,
    task_id: str,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Merge fields into a card's recorded origin; no status or authority change."""
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        if not any(item["task_id"] == task_id for item in ledger["tasks"]):
            raise CollaborationRegistryError("task_id does not exist")
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        details["origin"] = _origin({**(details.get("origin") or {}), **updates})
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    return details["origin"]


def update_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    status: str | None = None,
    next_action: str | None = None,
    blocked_reason: str | None = None,
    result: str | None = None,
    assignee: str | None = None,
    branch: str | None = None,
    commit: str | None = None,
    clear_commit: bool = False,
    verification: str | None = None,
    landed_commit: str | None = None,
    released_in: str | None = None,
    worktree: Path | str | None = None,
    allowed_files: list[str] | None = None,
    dependencies: list[str] | None = None,
    report: dict | None = None,
    verification_data: dict | None = None,
    body: str | None = None,
    title: str | None = None,
    objective: str | None = None,
    priority: str | None = None,
    exit_criteria: list[str] | None = None,
    min_tier: str | None = None,
    only_families: list[str] | None = None,
    deny_models: list[str] | None = None,
    clear_model_constraints: bool = False,
    requires: list[str] | None = None,
    requires_policy: str | None = None,
    clear_requires: bool = False,
    unassign: bool = False,
    force: bool = False,
    force_reason: str | None = None,
    actor: str | None = None,
    controller_token: str | None = None,
    dry_run: bool = False,
    accept_check_changes: str | None = None,
    unverified_reason: str | None = None,
    milestone_id: str | None = None,
    domains: list[str] | None = None,
    batch: str | None = None,
    guard: Callable[[dict, dict], None] | None = None,
    worker_kill_guard: str | None = None,
) -> dict[str, Any]:
    """Update a card; local completion is ready-for-review, not acceptance.

    A transition to completed or merged passes the project's verification gate
    (see verification_gate). accept_check_changes and unverified_reason are
    audited controller decisions and need the controller lease.

    dry_run validates and returns the resulting card without writing it.

    guard(task, details) sees the stored card under the ledger lock and raises
    to refuse the update, so a caller can require the card it showed.
    """
    if actor is not None and (
        not isinstance(actor, str) or _ASSIGNEE_RE.fullmatch(actor) is None
    ):
        raise CollaborationRegistryError("actor must be a valid stable assignee")
    if force and (not isinstance(force_reason, str) or not force_reason.strip()):
        raise CollaborationRegistryError("--force requires a recorded --force-reason")
    if clear_commit and commit not in (None, ""):
        raise CollaborationRegistryError("choose --commit or --clear-commit, not both")
    # An empty commit is the MCP/CLI spelling of the same intent: a card whose
    # recorded commit is stale should be dispatchable again without inventing
    # a placeholder SHA.
    if commit == "":
        clear_commit = True
        commit = None
    if unassign and assignee is not None:
        raise CollaborationRegistryError("choose --assignee or --unassign, not both")
    progress_only = (
        guard is None
        and next_action is not None
        and status is None
        and all(
            value is None
            for value in (
                blocked_reason,
                result,
                branch,
                commit,
                verification,
                landed_commit,
                released_in,
                worktree,
                allowed_files,
                dependencies,
                report,
                verification_data,
                body,
                title,
                objective,
                priority,
                exit_criteria,
                min_tier,
                only_families,
                deny_models,
                requires,
                requires_policy,
                accept_check_changes,
                unverified_reason,
                milestone_id,
                domains,
                batch,
                worker_kill_guard,
            )
        )
        and not any(
            (
                clear_commit,
                clear_model_constraints,
                clear_requires,
                unassign,
                force,
            )
        )
    )
    if progress_only:
        fast = _stream_progress_update(
            data_root,
            project_id=project_id,
            task_id=task_id,
            next_action=next_action,
            assignee=assignee,
            actor=actor,
            dry_run=dry_run,
        )
        if fast is not _FAST_UPDATE_FALLBACK:
            return fast
    report_only = (
        report is not None
        and status in {"ready-for-review", "blocked"}
        and all(
            value is None
            for value in (
                next_action,
                worktree,
                allowed_files,
                dependencies,
                landed_commit,
                released_in,
                body,
                title,
                objective,
                priority,
                exit_criteria,
                min_tier,
                only_families,
                deny_models,
                requires,
                requires_policy,
                milestone_id,
                domains,
                batch,
                accept_check_changes,
                unverified_reason,
                worker_kill_guard,
            )
        )
        and assignee is None
        and not any(
            (
                clear_commit,
                clear_model_constraints,
                clear_requires,
                unassign,
                force,
            )
        )
    )
    if report_only:
        fast = _stream_report_update(
            data_root,
            project_id=project_id,
            task_id=task_id,
            status=status,
            blocked_reason=blocked_reason,
            result=result,
            branch=branch,
            commit=commit,
            verification=verification,
            verification_data=verification_data,
            report=report,
            actor=actor,
            dry_run=dry_run,
        )
        if fast is not _FAST_UPDATE_FALLBACK:
            return fast
    root = Path(data_root) if data_root is not None else default_data_root()
    if milestone_id is not None and milestone_id != "none":
        from .goals import milestone_exists

        if not milestone_exists(root, project_id, milestone_id):
            raise CollaborationRegistryError("milestone_id does not exist")
    if domains is not None and (
        not isinstance(domains, list)
        or len(domains) > 32
        or any(
            not isinstance(item, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", item)
            for item in domains
        )
    ):
        raise CollaborationRegistryError("domains must be a list of short labels")
    if batch is not None and batch != "none" and (
        not isinstance(batch, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,63}", batch) is None
    ):
        raise CollaborationRegistryError(
            "batch must start with a letter or digit and contain at most 64 "
            "letters, digits, '.', '_', ':', '/', '@' or '-'"
        )
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task = next(
            (item for item in ledger["tasks"] if item["task_id"] == task_id), None
        )
        if task is None:
            raise CollaborationRegistryError("task_id does not exist")
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        if guard is not None:
            guard(task, details)
        previous_status = task["status"]
        submission_observation = None
        previous_assignee = task["assignee"]
        if unassign:
            assignee = None
        reassigning = unassign or (
            assignee is not None and assignee != previous_assignee
        )
        controller_can_reassign = False
        if reassigning and previous_assignee is not None and not force:
            binding = ledger.get("execution_bindings", {}).get(task_id, {})
            from .controller_lease import active_owner

            controller_can_reassign = (
                actor is not None
                and active_owner(data_root, project_id) == actor
            )
            if controller_can_reassign:
                from .controller_lease import _require
                from .project_context import _load as load_context, _path as context_path

                _require(load_context(context_path(root, project_id)), actor, controller_token)
            if controller_can_reassign and (
                not isinstance(force_reason, str) or not force_reason.strip()
            ):
                raise CollaborationRegistryError(
                    "active controller reassignment requires --reason so the ownership transfer is auditable",
                    missing_argument="--reason",
                )
            creator_can_reassign = (
                actor is not None
                and details.get("created_by") == actor
                and details.get("claimed_by") != previous_assignee
                and task["status"] != "dispatched"
            )
            if binding.get("status") == "running" or not (
                actor == previous_assignee
                or creator_can_reassign
                or controller_can_reassign
            ):
                raise CollaborationRegistryError(
                    "task is already assigned to another session; use the current "
                    "owner, recorded creator, or active controller-lease holder to "
                    "reassign an unclaimed card, "
                    "declaring the caller with --actor; "
                    "a running attempt requires explicit --force --force-reason. "
                    f"If you are the recorded owner, use --actor {previous_assignee} --assignee {assignee}.",
                    **(
                        {
                            "missing_argument": "--actor",
                            "current_assignee": previous_assignee,
                        }
                        if actor is None
                        else {}
                    ),
                )
        status_supplied = status is not None
        if not status_supplied:
            status = task["status"]
        if status == "accepted":
            raise CollaborationRegistryError(
                "acceptance requires project review; submit ready-for-review instead"
            )
        if status not in _TASK_STATUS:
            raise CollaborationRegistryError(
                f"task status {status!r} is invalid; valid statuses: {', '.join(sorted(_TASK_STATUS))}"
            )
        candidate_dependencies = (
            task["dependencies"] if dependencies is None else dependencies
        )
        if (
            status == "active"
            and not dependencies_ready(
                {**task, "dependencies": candidate_dependencies},
                ledger,
            )
            and not force
        ):
            raise CollaborationRegistryError(
                "task dependencies are not complete; set --status queued to wait for them, resolve them, or use an audited force override"
            )
        previous_commit = task.get("commit") if clear_commit else None
        for field, value in (
            ("branch", branch),
            ("commit", commit),
            ("verification", verification),
        ):
            if value is not None:
                task[field] = value
        if clear_commit:
            task["commit"] = None
        for field, value in (
            ("landed_commit", landed_commit),
            ("released_in", released_in),
        ):
            if value is not None:
                task[field] = value
        from .delivery_records import verification_record, merge_gate

        if verification_data is not None:
            verified = verification_record(verification_data, task.get("commit"))
            details["verification_records"] = (
                details.get("verification_records", []) + [verified]
            )[-32:]
        review_record = None
        if report is not None:
            import hashlib

            content = report.get("text", "")
            if not isinstance(content, str) or not 1 <= len(content.encode()) <= 65536:
                raise CollaborationRegistryError("report must contain 1–65536 bytes")
            writing_warnings: list[dict[str, str]] = []
            try:
                from .report_writing import lint_for_card

                writing_warnings = lint_for_card(
                    content,
                    data_root=root,
                    project_id=project_id,
                    task=task,
                    details=details,
                    body_override=body,
                )
            except Exception:
                # Writing checks are advisory and must never block report attachment.
                writing_warnings = []
            from .review_binding import (
                MAX_VERDICT_CORRECTIONS,
                _MAX_VERDICT_REASON_CHARS as MAX_VERDICT_REASON_CHARS,
                record_verdict,
                validate_verdict_block,
            )

            verdict_text = "\n".join(part for part in (result, content) if part)
            if task.get("mode") == "review" and status in {"ready-for-review", "completed", "merged"}:
                structured_verdict, verdict_err = validate_verdict_block(verdict_text)
                if verdict_err is not None:
                    used = int(details.get("verdict_corrections") or 0)
                    if used < MAX_VERDICT_CORRECTIONS:
                        used += 1
                        details["verdict_corrections"] = used
                        details["last_verdict_error"] = verdict_err
                        if not dry_run:
                            ledger["updated_at"] = _now()
                            _atomic_write(path, ledger)
                            _record_change(
                                root,
                                project_id,
                                "task.verdict-correction-requested",
                                task_id,
                                correction=used,
                                max_corrections=MAX_VERDICT_CORRECTIONS,
                                reason=verdict_err[:MAX_VERDICT_REASON_CHARS],
                                actor=actor,
                            )
                        raise CollaborationRegistryError(
                            f"review verdict invalid (correction {used}/{MAX_VERDICT_CORRECTIONS}): {verdict_err}",
                            failed_gate="review_verdict",
                            correction=used,
                            remaining_corrections=MAX_VERDICT_CORRECTIONS - used,
                        )
                    status = "blocked"
                    blocked_reason = (
                        f"invalid review verdict after {MAX_VERDICT_CORRECTIONS} corrections: {verdict_err}"
                    )
                    status_supplied = True
                else:
                    details.pop("verdict_corrections", None)
                    details.pop("last_verdict_error", None)
            details["report"] = {
                "text": content,
                "bytes": len(content.encode()),
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
                "recorded_at": _now(),
                "commit": task.get("commit"),
                **({"writing_warnings": writing_warnings} if writing_warnings else {}),
            }
            if writing_warnings:
                details["writing_warnings"] = writing_warnings
            else:
                details.pop("writing_warnings", None)
            # A review card's report carries its verdict to the reviewed card.
            review_record = record_verdict(
                ledger,
                task_id,
                task,
                details,
                text=verdict_text,
                status=status,
                actor=actor,
            )
        body_changed = body is not None and _set_body(details, body, actor)
        for field, value in (
            ("title", title),
            ("objective", objective),
            ("priority", priority),
            ("exit_criteria", exit_criteria),
        ):
            if value is not None:
                task[field] = value
        if clear_model_constraints:
            details.pop("model_constraints", None)
        if min_tier is not None or deny_models or only_families:
            from .model_constraints import validate as validate_constraints

            current = details.get("model_constraints") or {}
            merged = validate_constraints(
                min_tier or current.get("min_tier"),
                deny_models if deny_models else current.get("deny_models"),
                only_families if only_families else current.get("only_families"),
            )
            if merged:
                details["model_constraints"] = merged
        if _kill_guard_choice(worker_kill_guard) == "inherit":
            details.pop("worker_kill_guard", None)
        elif worker_kill_guard is not None:
            details["worker_kill_guard"] = worker_kill_guard
        if clear_requires:
            details.pop("runtime_requirements", None)
        if requires is not None or requires_policy is not None:
            from .runtime_env import validate_requirements

            current = details.get("runtime_requirements") or {}
            merged = validate_requirements(
                requires if requires is not None else current.get("requires"),
                requires_policy if requires_policy is not None else current.get("policy"),
            )
            if merged:
                details["runtime_requirements"] = merged
            else:
                details.pop("runtime_requirements", None)
        if status == "merged":
            details["evidence_gaps"] = merge_gate(task, details)
        gate_record = None
        if accept_check_changes is not None or unverified_reason is not None:
            from .controller_lease import require as require_controller

            for name, value in (
                ("accept-check-changes", accept_check_changes),
                ("unverified-reason", unverified_reason),
            ):
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    raise CollaborationRegistryError(f"--{name} needs a non-empty reason")
            require_controller(root, project_id, actor, controller_token)
        if accept_check_changes is not None:
            from .verification_gate import accept_check_changes as accept_changes

            if accept_changes(
                details,
                task.get("commit"),
                actor=actor,
                reason=_text(accept_check_changes, "accept_check_changes", 2048),
            ) is None:
                raise CollaborationRegistryError(
                    "no recorded check changes at the card's current commit to accept"
                )
        if status_supplied and status in {"completed", "merged"} and status != task["status"]:
            from .verification_gate import evaluate as evaluate_gate

            gate_record, refusal = evaluate_gate(
                root,
                project_id,
                task,
                details,
                actor=actor,
                reason=(
                    _text(unverified_reason, "unverified_reason", 2048)
                    if unverified_reason
                    else None
                ),
            )
            if refusal:
                raise CollaborationRegistryError(
                    refusal,
                    failed_gate="verification_gate",
                    gaps=gate_record["gaps"],
                )
            if gate_record is not None:
                details["completion_gate"] = gate_record
        if force:
            details.setdefault("overrides", []).append(
                {"reason": _text(force_reason, "force_reason", 2048), "at": _now()}
            )
        if assignee is not None:
            task["assignee"] = assignee
        if reassigning:
            details.pop("claimed_by", None)
            details["reassignments"] = (
                details.get("reassignments", [])
                + [
                    {
                        "from": previous_assignee,
                        "to": None if unassign else assignee,
                        "actor": actor,
                        "at": _now(),
                        "forced": force,
                        "reason": force_reason,
                        "authority": (
                            "controller-lease"
                            if controller_can_reassign
                            else "recorded-owner-or-creator"
                        ),
                    }
                ]
            )[-32:]
        if (
            status_supplied
            and status == "active"
            and actor == task["assignee"]
            and actor is not None
        ):
            details["claimed_by"] = actor
        if status_supplied and status == "ready-for-review":
            from .verification_gate import review_submission_gate_mode

            if review_submission_gate_mode(root, project_id) == "enforce":
                submission = details.get("submission")
                if (
                    not isinstance(submission, dict)
                    or submission.get("state") != "eligible"
                    or submission.get("commit") != task.get("commit")
                ):
                    status = "active"
                    next_action = "Submit and pass the dispatcher evidence gate before review."
        task["status"] = status
        if next_action is not None:
            task["next_action"] = _text(next_action, "next_action", NEXT_ACTION_LIMIT)
        if worktree is not None:
            task["worktree"] = str(Path(worktree).resolve())
        if allowed_files is not None:
            task["allowed_files"] = allowed_files
        if dependencies is not None:
            task["dependencies"] = dependencies
        if blocked_reason is not None:
            task["blocked_reason"] = blocked_reason
        if result is not None:
            task["result"] = result
        if status_supplied and status != "blocked":
            task["blocked_reason"] = None
            if status in {"active", "queued"}:
                details.pop("verdict_corrections", None)
                details.pop("last_verdict_error", None)
        if unassign:
            task["assignee"] = None
            details.pop("claimed_by", None)
        elif status_supplied and status == "queued":
            details.pop("claimed_by", None)
        if milestone_id is not None:
            if milestone_id == "none":
                details.pop("milestone_id", None)
            else:
                details["milestone_id"] = milestone_id
        if domains is not None:
            details["domains"] = list(dict.fromkeys(domains))
        batch_changed = False
        if batch is not None:
            if batch == "none":
                batch_changed = details.pop("batch", None) is not None
            else:
                batch_changed = details.get("batch") != batch
                details["batch"] = batch
        task["updated_at"] = _now()
        _validate_task(task)
        if dry_run:
            return task
        _note_lane(ledger, task)
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        if (
            status_supplied
            and status == "ready-for-review"
            and previous_status != "ready-for-review"
            and not dry_run
        ):
            from .verification_gate import record_review_submission

            binding = ledger.get("execution_bindings", {}).get(task_id, {})
            submission_observation = record_review_submission(
                root,
                project_id,
                task,
                details,
                actor=actor,
                attempt_id=binding.get("attempt_id"),
            )
            details["evidence_bundle"] = submission_observation["bundle"]
            ledger["updated_at"] = _now()
            _atomic_write(path, ledger)
        if review_record is not None:
            _record_change(
                root,
                project_id,
                "task.review-recorded",
                details.get("subject_task") or task_id,
                event_id=(
                    f"review:{task_id}:{review_record.get('subject_commit') or 'none'}"
                ),
                review_task_id=task_id,
                subject_commit=review_record["subject_commit"],
                verdict=review_record["verdict"],
                reviewer=review_record["reviewer"],
                actor=actor,
                findings=review_record.get("findings", []),
            )
        if gate_record is not None and gate_record["outcome"] != "clean":
            _record_change(
                root,
                project_id,
                "task.verification-gate",
                task_id,
                outcome=gate_record["outcome"],
                mode=gate_record["mode"],
                commit=gate_record["commit"],
                gaps=gate_record["gaps"],
                actor=actor,
            )
        _record_change(
            root,
            project_id,
            "task.updated",
            task_id,
            status=status,
            assignee=task["assignee"],
            actor=actor,
            previous_assignee=previous_assignee,
            **({"batch": details.get("batch")} if batch_changed else {}),
            **(
                {
                    "body_revision": details["body_revision"],
                    "body_sha256": details["body_sha256"],
                }
                if body_changed
                else {}
            ),
        )
        if clear_commit:
            _record_change(
                root,
                project_id,
                "task.commit-cleared",
                task_id,
                previous_commit=previous_commit,
                actor=actor,
            )
    if status_supplied and status in {"completed", "merged", "accepted", "rejected", "superseded"}:
        try:
            from .controller_wake import supersede_task_wakes

            supersede_task_wakes(
                root, project_id, task_id, superseded_by=f"task-status:{status}"
            )
        except (OSError, ValueError):
            pass
    return task


def append_check_changes(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    record: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Store a job's check-change record on the card under the ledger lock.

    A record already on the card for the same commit, base and files is kept
    as it is instead of being appended again, so running the check twice after
    the same fetch neither piles up duplicates nor hides an acceptance the
    controller already gave. The last 32 records are kept. Returns the stored
    record and whether it was appended.
    """
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    fast = _stream_append_check_changes(
        root, project_id=project_id, task_id=task_id, record=record
    )
    if fast is not _FAST_UPDATE_FALLBACK:
        return fast
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task = next(
            (item for item in ledger["tasks"] if item["task_id"] == task_id), None
        )
        if task is None:
            raise CollaborationRegistryError("task_id does not exist")
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        changes = details.setdefault("check_changes", [])
        for existing in changes:
            if (
                existing.get("commit") == record["commit"]
                and existing.get("base") == record["base"]
                and existing.get("files") == record["files"]
            ):
                return existing, False
        changes.append(record)
        del changes[:-32]
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        return record, True

def record_dispatcher_verification(data_root, project_id, task_id, record):
    """Append a dispatcher-observed verification record bound to a full tip commit.

    The record is validated like a declared one, then stamped with the
    dispatcher authority (verification_gate VI-3). Only the job's post-processing
    (dispatcher_verify.after_job) calls this: update_task, the CLI and the MCP
    tools have no parameter that reaches this authority.
    """
    from . import verification_gate
    from .delivery_records import verification_record

    commit = record.get("commit") if isinstance(record, dict) else None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(
            "a dispatcher verification record must name the full 40-character tip commit"
        )
    verified = {
        **verification_record(record, commit),
        "authority": verification_gate.DISPATCHER_AUTHORITY,
    }
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        if not any(item["task_id"] == task_id for item in ledger["tasks"]):
            raise CollaborationRegistryError("task_id does not exist")
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        origin = verified.get("reused_from")
        verified["recorded_at"] = origin["recorded_at"] if origin else _now()
        if origin:
            verified["job_id"] = origin["job_id"]
        commands = {check["command"] for check in verified["checks"]
                    if origin or check["status"] == "fail"}
        if commands and verified.get("dirty") is False:
            for other in ledger["task_details"].values():
                records = other.get("verification_records") or []
                for previous in reversed(records):
                    if previous.get("authority") != verified["authority"] or previous.get("commit") != commit:
                        continue
                    matching = [check for check in previous["checks"] if check["command"] in commands]
                    if origin:
                        if (matching and not previous.get("reused_from") and previous.get("dirty") is False
                                and previous["recorded_at"] > verified["recorded_at"]):
                            raise ValueError("a newer verification supersedes this pass")
                        continue
                    if other is not details and any(check["status"] == "pass" for check in matching):
                        source = {key: verified.get(key) for key in ("recorded_at", "job_id")}
                        other["verification_records"] = [*records[-31:], {
                            **verified, "reused_from": {**source, "task_id": task_id},
                        }]
                    break
        details["verification_records"] = (
            details.get("verification_records", []) + [verified]
        )[-32:]
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    return verified


def claim_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    assignee: str,
    worktree: Path | str | None = None,
) -> dict[str, Any]:
    """Assign one queued card to a session without granting review authority."""
    root = Path(data_root) if data_root is not None else default_data_root()
    if _ASSIGNEE_RE.fullmatch(assignee) is None:
        raise CollaborationRegistryError("assignee is invalid")
    resolved_worktree = str(Path(worktree).resolve()) if worktree is not None else None
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task = next(
            (item for item in ledger["tasks"] if item["task_id"] == task_id), None
        )
        if task is None:
            raise CollaborationRegistryError("task_id does not exist")
        if task["status"] not in {"queued", "active"}:
            raise CollaborationRegistryError(
                "only queued or active tasks can be claimed"
            )
        if task["assignee"] not in (None, assignee):
            raise CollaborationRegistryError(
                "task is already assigned to another session"
            )
        if task["status"] == "queued" and not dependencies_ready(task, ledger):
            raise CollaborationRegistryError(
                "task dependencies are not complete; claim after dependency cards are completed or merged"
            )
        task["status"] = "active"
        task["assignee"] = assignee
        ledger.setdefault("task_details", {}).setdefault(task_id, {})["claimed_by"] = (
            assignee
        )
        if resolved_worktree is not None:
            task["worktree"] = resolved_worktree
        task["updated_at"] = _now()
        _validate_task(task)
        _note_lane(ledger, task)
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        _record_change(
            root,
            project_id,
            "task.claimed",
            task_id,
            status="active",
            assignee=assignee,
        )
        return task


def list_tasks(
    data_root: Path | str | None,
    *,
    project_id: str,
    status: str | None = None,
    assignee: str | None = None,
    lane_id: str | None = None,
    updated_after: str | None = None,
    query: str | None = None,
    dependencies_ready: bool = False,
    max_results: int | None = None,
    ledger: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if ledger is None:
        ledger = load_ledger_outline(data_root, project_id)
    tasks = ledger["tasks"]
    if status:
        tasks = [item for item in tasks if item["status"] == status]
    if assignee:
        tasks = [item for item in tasks if item["assignee"] == assignee]
    if lane_id:
        tasks = [item for item in tasks if item["lane_id"] == lane_id]
    if updated_after:
        tasks = [item for item in tasks if item["updated_at"] >= updated_after]
    if query:
        needle = query.casefold()
        tasks = [
            item
            for item in tasks
            if needle in json.dumps(item, ensure_ascii=False).casefold()
        ]
    if dependencies_ready:
        tasks = [item for item in tasks if _dependencies_ready(item, ledger)]
    if dependencies_ready or any(
        value is not None
        for value in (
            status,
            assignee,
            lane_id,
            updated_after,
            query,
            max_results,
        )
    ):
        tasks.sort(key=lambda item: (item["updated_at"], item["task_id"]), reverse=True)
    return tasks[:max_results] if max_results is not None else tasks


def request_effect(
    data_root: Path | str | None,
    *,
    project_id: str,
    effect_id: str,
    task_id: str,
    requested_by: str,
    effect: str,
    target: str,
    reason: str,
    evidence_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Queue an external effect for review without executing it."""
    root = Path(data_root) if data_root is not None else default_data_root()
    if _ID_RE.fullmatch(effect_id) is None:
        raise CollaborationRegistryError("effect_id is invalid")
    if _ASSIGNEE_RE.fullmatch(requested_by) is None:
        raise CollaborationRegistryError("requested_by is invalid")
    document = {
        "schema_version": "context.effect-request/v1alpha1",
        "effect_id": effect_id,
        "task_id": _text(task_id, "task_id"),
        "requested_by": requested_by,
        "effect": _text(effect, "effect", 256),
        "target": _text(target, "target", 2048),
        "reason": _text(reason, "reason"),
        "evidence_refs": _string_list(evidence_refs or [], "evidence_refs"),
        "status": "queued",
        "created_at": _now(),
        "updated_at": _now(),
    }
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        if any(item["effect_id"] == effect_id for item in ledger["effect_requests"]):
            raise CollaborationRegistryError("effect_id already exists")
        ledger["effect_requests"].append(document)
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    return document


def list_effects(
    data_root: Path | str | None,
    *,
    project_id: str,
) -> list[dict[str, Any]]:
    root = Path(data_root) if data_root is not None else default_data_root()
    return _load_ledger(root, project_id)["effect_requests"]


def update_effect(
    data_root: Path | str | None,
    *,
    project_id: str,
    effect_id: str,
    status: str,
) -> dict[str, Any]:
    """Update a request receipt; execution remains outside this metadata ledger."""
    if status not in _EFFECT_STATUS:
        raise CollaborationRegistryError("effect status is invalid")
    root = Path(data_root) if data_root is not None else default_data_root()
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        effect = next(
            (
                item
                for item in ledger["effect_requests"]
                if item["effect_id"] == effect_id
            ),
            None,
        )
        if effect is None:
            raise CollaborationRegistryError("effect_id does not exist")
        effect["status"] = status
        effect["updated_at"] = _now()
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        return effect


def next_task(
    data_root: Path | str | None,
    *,
    project_id: str,
    assignee: str | None = None,
) -> dict[str, Any] | None:
    """Return an assignee's active task or the highest-priority queued card."""
    root = Path(data_root) if data_root is not None else default_data_root()
    ledger = _load_ledger(root, project_id)
    order = {"p0": 0, "p1": 1, "p2": 2}
    if assignee is not None:
        active = [
            item
            for item in ledger["tasks"]
            if item["status"] in {"active", "dispatched", "blocked"}
            and item["assignee"] == assignee
        ]
        if active:
            return min(
                active, key=lambda item: (order[item["priority"]], item["task_id"])
            )
    queued = [
        item
        for item in ledger["tasks"]
        if item["status"] == "queued" and dependencies_ready(item, ledger)
    ]
    if not queued:
        return None
    return min(queued, key=lambda item: (order[item["priority"]], item["task_id"]))


def scan_task_integrity(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    base: str | None = None,
    commit: str | None = None,
) -> dict[str, Any]:
    """Run read-only integrity scan for a task submission without mutating state."""
    from .integrity_scan import load_project_scan_policy, scan_diff
    from .project_context import integration

    root = Path(data_root) if data_root is not None else default_data_root()
    record = load_task_record(root, project_id=project_id, task_id=task_id)
    if record is None:
        raise CollaborationRegistryError(f"task not found: {task_id}")
    task = record.get("task") or {}
    details = record.get("details") or {}
    registration = next((p for p in list_projects(root) if p.get('project_id') == project_id), {})
    fallback_root = registration.get("control_root")
    integ = integration(root, project_id, fallback_root)
    repo_root = (integ.get("integration") or {}).get("root") or fallback_root
    if not repo_root:
        raise CollaborationRegistryError(
            f"integration repository root is unavailable for project {project_id}"
        )
    target_commit = commit or task.get("commit")
    if not target_commit:
        raise CollaborationRegistryError(
            f"task {task_id} has no recorded commit; pass --commit explicitly"
        )
    # load_task_record returns the ledger's execution binding at the top
    # level; older detail records may still carry a copy under details.
    binding = record.get("execution_binding") or details.get("execution_binding") or {}
    bundle = details.get("evidence_bundle") or {}
    target_base = (
        base
        or binding.get("base")
        or binding.get("integration_commit")
        or bundle.get("integration_commit")
    )
    policy = load_project_scan_policy(root, project_id)
    if not target_base:
        from .integrity_scan import SCANNER_VERSION, categorize_indeterminate_reasons

        reasons = ["missing_base_commit"]
        return {
            "project_id": project_id,
            "task_id": task_id,
            "repo_root": str(repo_root),
            "status": "indeterminate",
            "scanner_version": SCANNER_VERSION,
            "mode": policy.mode,
            "base": None,
            "commit": target_commit,
            "findings": [],
            "warn_high_count": 0,
            "warn_low_count": 0,
            "truncated": False,
            "unsupported_files": [],
            "indeterminate_reasons": reasons,
            "indeterminate_breakdown": categorize_indeterminate_reasons(reasons),
            "policy": policy.to_dict(),
        }
    result = scan_diff(repo_root, target_base, target_commit, policy=policy)
    return {
        "project_id": project_id,
        "task_id": task_id,
        "repo_root": str(repo_root),
        **result,
    }
