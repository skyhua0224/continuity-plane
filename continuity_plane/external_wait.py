"""Hold the job-end wake of a worker that only waits for a queued resume.

A worker that hands a build to another machine ends its turn with
``WAIT_RC=<result files>``; a project queue resumes the card once those files
exist. Waking the controller for that end is wasted work, but only while the
queue really holds the wait. A project opts in with the queue file and the
line patterns that mean "registered". Anything that cannot be confirmed
(failed job, no marker, no queue line, unreadable input, wait too long) or
that the controller still has to read (an unread message about the card) is
delivered as a normal wake.

A queue may rewrite a line when its files exist, dropping the file list. A
project that names such lines keeps a hold for a separate, shorter time while
the resume starts.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from .collaboration_registry import default_data_root, project_data_dir

MARKER = "WAIT_RC"
# The queue learns about a wait after the job ended (a periodic scan), and may
# drop its line just before the resumed job is bound. Seven minutes covers two
# three-minute scans with a minute to spare.
DEFAULT_GRACE_SECONDS = 420
# Three quarters of the waits measured on the first adopting project (203 of
# them) were resumed within six hours; a longer one is worth a controller look.
DEFAULT_MAX_WAIT_SECONDS = 6 * 3600
# A queue that has activated a wait still needs a free slot to start the
# resume; 37% of activations on the first adopting project took over 420 s.
DEFAULT_ACTIVATION_GRACE_SECONDS = 1800
MAX_GRACE_SECONDS = 3600
MAX_WAIT_LIMIT = 7 * 24 * 3600
_MAX_PATTERNS = 8
_MAX_PATTERN_CHARS = 512
_MAX_REPORT_BYTES = 1024 * 1024
_MAX_QUEUE_BYTES = 4 * 1024 * 1024
_MAX_PATHS = 32
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# A line that opens with `WAIT_RC=a.rc,b.rc`, also `WAIT_RC：` and markdown
# around the marker and separator.
_MARKED = re.compile(r" {0,3}[*_`]*" + MARKER + r"[\s*]*[=:\uff1a][\s*]*`?([^\s`]+)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_RC_PATH = re.compile(r"/[^\s,;:，；（()`|。]+(?:\.rc|/rc)(?![\w.-])")
_BRACES = re.compile(r"\{([^{}]*)\}")

# Why a wake that could have been held is sent after all.
NOT_REGISTERED = "wait-not-registered"
OVERDUE = "wait-overdue"
UNREADABLE = "wait-check-failed"
DISABLED = "wait-hold-disabled"
UNREAD = "wait-unread-message"
STALLED = "wait-resume-stalled"
# No headline: a report that names results it already had is an ordinary one.
ANSWERED = "wait-results-already-there"
HEADLINES = {
    NOT_REGISTERED: "Continuity: a worker ended waiting on result files, but the project queue does not hold that wait; nothing will resume it.",
    OVERDUE: "Continuity: a worker has waited on result files longer than the project limit; check the queue.",
    UNREADABLE: "Continuity: a worker ended waiting on result files and the wait check failed; check that it will be resumed.",
    UNREAD: "Continuity: a worker ended waiting on result files and there is an unread message about this card; read the inbox.",
    STALLED: "Continuity: the project queue activated a worker's wait but no resumed job started in time; check the queue.",
}


def normalize(value) -> dict:
    """A complete hold policy; raises ValueError when it cannot work."""
    value = value if isinstance(value, dict) else {}
    enabled = bool(value.get("enabled", False))
    queue_file = value.get("queue_file")
    patterns = value.get("patterns") or []
    grace = value.get("grace_seconds", DEFAULT_GRACE_SECONDS)
    max_wait = value.get("max_wait_seconds", DEFAULT_MAX_WAIT_SECONDS)
    activated = value.get("activated_patterns") or []
    activation_grace = value.get("activation_grace_seconds", DEFAULT_ACTIVATION_GRACE_SECONDS)
    if type(activation_grace) is not int or not 1 <= activation_grace <= MAX_GRACE_SECONDS:
        raise ValueError(
            f"activation-grace-seconds must be an integer between 1 and {MAX_GRACE_SECONDS}"
        )
    if type(grace) is not int or not 0 <= grace <= MAX_GRACE_SECONDS:
        raise ValueError(f"grace-seconds must be an integer between 0 and {MAX_GRACE_SECONDS}")
    if type(max_wait) is not int or not 1 <= max_wait <= MAX_WAIT_LIMIT:
        raise ValueError(f"max-wait-seconds must be an integer between 1 and {MAX_WAIT_LIMIT}")
    if queue_file is not None and (
        not isinstance(queue_file, str) or not os.path.isabs(queue_file)
    ):
        raise ValueError("queue-file must be an absolute path on the state host")
    for items in (patterns, activated):
        if (
            not isinstance(items, list)
            or len(items) > _MAX_PATTERNS
            or any(
                not isinstance(item, str) or not 0 < len(item) <= _MAX_PATTERN_CHARS
                for item in items
            )
        ):
            raise ValueError(f"at most {_MAX_PATTERNS} line patterns of 1–{_MAX_PATTERN_CHARS} characters")
    for item in patterns + activated:
        # Without the task id a single line would vouch for every card.
        if "{task_id}" not in item:
            raise ValueError("every line pattern must contain {task_id}")
        try:
            compiled = re.compile(item.replace("{task_id}", "task"))
        except re.error as exc:
            raise ValueError(f"line pattern is not a valid regular expression: {exc}") from None
        # Without it a line could vouch for a wait on other files.
        if item in patterns and "files" not in compiled.groupindex:
            raise ValueError("every line pattern must capture the awaited files as (?P<files>...)")
    # An unanchored one would also match the line after it was parked.
    if any(not item.startswith("^") for item in activated):
        raise ValueError("every activated line pattern must start with ^")
    if enabled and (queue_file is None or not patterns):
        raise ValueError("an enabled external wait needs queue-file and at least one pattern")
    return {
        "enabled": enabled,
        "queue_file": queue_file,
        "patterns": list(patterns),
        "grace_seconds": grace,
        "max_wait_seconds": max_wait,
        "activated_patterns": list(activated),
        "activation_grace_seconds": activation_grace,
    }


def _marked_tokens(report: str) -> list[str]:
    """What follows the marker where a hand-back is written.

    Only a line opening with the marker in the first or last paragraph counts
    (queues ask for the first line). Mentions in between, in code or in quotes
    are history or examples.
    """
    # Continuity appends its behaviour notes to the worker's report.
    lines = report.split("\n## Behaviour\n", 1)[0].splitlines()
    paragraphs: list[list[str]] = [[]]
    fence = None
    for line in lines:
        if not line.strip():
            if paragraphs[-1]:
                paragraphs.append([])
            continue
        opened = _FENCE.match(line)
        if fence is None and opened:
            fence = opened.group(1)
            line = ""
        elif fence is not None:
            closing = line.strip()
            if closing.startswith(fence) and not closing.strip(fence[0]):
                fence = None
            line = ""
        paragraphs[-1].append(line)
    paragraphs = [rows for rows in paragraphs if rows]
    ends = paragraphs[:1] + paragraphs[1:][-1:]
    return [
        found.group(1)
        for rows in ends
        for found in map(_MARKED.match, rows)
        if found
    ]


def wait_paths(report: str) -> list[str]:
    """The absolute result files a hand-back waits for, in report order."""

    def expand(token: str) -> list[str]:
        found = _BRACES.search(token)
        if not found or len(token) > 2048:
            return [token]
        head, tail = token[: found.start()], token[found.end() :]
        return [
            item
            for part in found.group(1).split(",")[:_MAX_PATHS]
            for item in expand(head + part + tail)
        ]

    home = os.path.expanduser("~") + "/"
    paths = [
        path
        for token in _marked_tokens(report)[:_MAX_PATHS]
        for item in expand(token.replace("~/", home))
        for path in _RC_PATH.findall(item)
    ]
    return list(dict.fromkeys(paths))[:_MAX_PATHS]


# A resident relay rechecks every held end each second; unchanged files are
# not read again.
_CACHE: dict[str, tuple[tuple[int, int, int], object]] = {}
_MAX_CACHED = 64


def _cached(path: Path, read):
    """``read(path)``, reused while the file keeps its mtime, size and inode."""
    info = os.stat(path)
    stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    hit = _CACHE.get(str(path))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    value = read(path)
    if len(_CACHE) >= _MAX_CACHED:
        _CACHE.clear()
    _CACHE[str(path)] = (stamp, value)
    return value


def _read(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path.name} is larger than {limit} bytes")
    return raw.decode("utf-8")


def report_paths(data_root, project_id: str, job_id) -> list[str]:
    if not isinstance(job_id, str) or _JOB_ID.fullmatch(job_id) is None:
        raise ValueError("job_id is invalid")
    path = (
        project_data_dir(Path(data_root or default_data_root()), project_id)
        / "worker-jobs" / job_id / "report.md"
    )
    return wait_paths(_read(path, _MAX_REPORT_BYTES))


def _queue_lines(policy: dict) -> list[str]:
    return _cached(
        Path(policy["queue_file"]), lambda path: _read(path, _MAX_QUEUE_BYTES)
    ).splitlines()


def _compiled(patterns: list[str], task_id: str) -> list[re.Pattern]:
    return [re.compile(item.replace("{task_id}", re.escape(task_id))) for item in patterns]


def registered(policy: dict, task_id: str, paths: list[str]) -> bool:
    """Whether a queue line for this card waits for every reported file."""
    patterns = _compiled(policy["patterns"], task_id)
    for line in _queue_lines(policy):
        for pattern in patterns:
            found = pattern.search(line)
            if found and set(paths) <= set((found.group("files") or "").split(",")):
                return True
    return False


def activated(policy: dict, task_id: str) -> bool:
    """Whether the queue now holds a runnable line for this card."""
    patterns = _compiled(policy["activated_patterns"], task_id)
    return bool(patterns) and any(
        pattern.search(line) for line in _queue_lines(policy) for pattern in patterns
    )


def already_there(paths: list[str], started: float | None) -> bool:
    """Whether every result file existed before the run that names it began.

    Such a run had the results already, so the marker is left over. Files that
    cannot be seen from the state host are not judged.
    """
    if started is None:
        return False
    try:
        return all(os.stat(path).st_mtime < started for path in paths)
    except OSError:
        return False


def _job(data_root, project_id: str, job_id: str) -> dict:
    """The job record: who dispatched it and when it started."""
    path = (
        project_data_dir(Path(data_root or default_data_root()), project_id)
        / "worker-jobs" / job_id / "job.json"
    )
    job = json.loads(_read(path, _MAX_REPORT_BYTES))
    if not isinstance(job, dict):
        raise ValueError("job.json is not an object")
    return job


def unread_message(data_root, project_id: str, row: dict, dispatcher) -> bool:
    """Whether a controller has not yet read something about this card.

    That is a message from the card's worker, or one addressed to the lease
    holder or the job's dispatcher. Messages to the worker do not count.
    """
    from .collaboration_inbox import _messages, _path as inbox_path
    from .project_context import _load, _path as context_path

    try:
        messages = _cached(inbox_path(data_root, project_id), _messages)
    except FileNotFoundError:
        return False
    try:
        lease = _cached(context_path(data_root, project_id), _load).get("controller_lease")
    except FileNotFoundError:
        lease = None
    controllers = {"controller", dispatcher, (lease or {}).get("owner")} - {None}
    worker = row.get("assignee")
    return any(
        item["task_id"] == row.get("task_id")
        and item["acknowledged_at"] is None
        and item["recipient"] != worker
        and (worker is None or item["sender"] == worker or item["recipient"] in controllers)
        for item in messages
    )


def load_policy(data_root, project_id: str) -> dict | None:
    """The project's hold policy, or None when the project never configured one.

    A configuration that cannot be read or used counts as disabled.
    """
    from .worker_policy import _path, load

    try:
        value = _cached(
            _path(data_root, project_id), lambda _: load(data_root, project_id)
        ).get("external_wait")
    except (AttributeError, OSError, ValueError):  # AttributeError: not a JSON object
        return None
    if value is None:
        return None
    try:
        return normalize(value)
    except ValueError:
        return {"enabled": False}


def _stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _seconds(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def assess(
    data_root,
    project_id: str,
    policy: dict | None,
    row: dict,
    held: dict | None,
    *,
    now: float,
) -> dict | None:
    """The next hold record for one job end; None when it was never a wait.

    ``row`` uses the delivery-record field names and ``held`` is the record's
    earlier hold. The result's ``state`` is ``held`` or ``released``.
    """
    if held and held.get("state") == "released":
        return held
    release = dict(held or {})

    def released(reason: str) -> dict:
        return {**release, "state": "released", "release_reason": reason, "released_at": _stamp(now)}

    if not (policy and policy.get("enabled")):
        return released(DISABLED) if held else None
    if (
        row.get("job_status") != "completed"
        or row.get("failure_class")
        or row.get("reason")
    ):
        return None
    try:
        paths = release.get("rc_paths") or report_paths(data_root, project_id, row.get("job_id"))
    except (OSError, ValueError):
        return released(UNREADABLE) if held else None
    if not paths:
        return None
    release["rc_paths"] = paths
    finished = _seconds(row.get("finished_at"))
    task_id = row.get("task_id")
    if finished is None or not isinstance(task_id, str) or not task_id:
        return released(UNREADABLE)
    deadline = finished + policy["max_wait_seconds"]
    if now >= deadline:
        return released(OVERDUE)
    try:
        if "dispatcher" not in release:
            job = _job(data_root, project_id, row.get("job_id"))
            release["dispatcher"] = job.get("controller")
            release["job_started_at"] = job.get("started_at")
        if unread_message(data_root, project_id, row, release["dispatcher"]):
            return released(UNREAD)
        if already_there(paths, _seconds(release.get("job_started_at"))):
            return released(ANSWERED)
        found = registered(policy, task_id, paths)
        runnable = not found and held is not None and activated(policy, task_id)
    except (OSError, ValueError, TypeError, AttributeError, re.error):
        return released(UNREADABLE)
    record = {
        **release,
        "state": "held",
        "held_at": release.get("held_at") or _stamp(now),
        "deadline": _stamp(deadline),
    }
    if found:
        record["confirmed_at"] = release.get("confirmed_at") or _stamp(now)
        record.pop("missing_since", None)
        # Waiting on the files again: the earlier activation no longer counts.
        record.pop("activated_at", None)
        return record
    since = _seconds(release.get("activated_at"))
    if since is None and runnable:
        since = now
        record["activated_at"] = _stamp(now)
    # The limit holds even after the runnable line is gone, so a resume that
    # fails to start cannot extend it.
    if since is not None:
        limit = min(deadline, since + policy["activation_grace_seconds"])
        record["deadline"] = _stamp(limit)
        if now >= limit:
            return released(STALLED)
    if runnable:
        record.pop("missing_since", None)
        return record
    missing = _seconds(release.get("missing_since"))
    if missing is None:
        missing = now if release.get("confirmed_at") else finished
    if now - missing >= policy["grace_seconds"]:
        return released(NOT_REGISTERED)
    record["missing_since"] = _stamp(missing)
    return record
