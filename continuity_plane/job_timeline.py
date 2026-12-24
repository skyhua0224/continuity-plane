"""Where a worker job's time went: an ordered, bounded step timeline.

``timeline(data_root, project_id, job_id)`` joins what the dispatcher recorded
about one job (job.json, result.json, the change journal) with what its
output.jsonl shows (turns, tokens, tool calls) into one document. Nothing is
invented: a step is timed only from times that were recorded, and a step whose
span is not recorded says so.

Document::

    {
      "schema_version": "context.job-timeline/v1alpha1",
      "project_id", "job_id", "task_id",
      "job": {"status", "running", "model", "channel", "effort", "assignee",
              "reason", "failure_class", "exit_code", "error_excerpt",
              "dispatched_at", "started_at", "finished_at",
              "total_duration_ms", "attempts"},
      "origin": ISO time every offset is measured from, or null,
      "span_ms": end of the last timed step from the origin, or null,
      "steps": [step, ...],
      "usage": job-end usage when stored, else read from the output, in the
               OpenTelemetry gen_ai names (see genai_usage),
      "behaviour": {"status", "source": "recorded"|"live", "warnings": [...]},
      "bounds": {"tool_steps": {"shown", "total"}, "model_turns": {...}},
      "generated_at": ISO time
    }

Step::

    {"sequence": 1-based position,
     "stage": see below,
     "started_at": ISO time or null,
     "offset_ms": start from origin or null,
     "duration_ms": integer or null,
     "data": {"timing": ..., stage fields}}

``duration_ms`` is set only when both ends of the step were recorded (or, for
a step still going, from its start to now with timing "open"). data.timing says
what the numbers are: "recorded" (both ends recorded), "open" (running now),
"instant" (a point in time), "pending" (requested, not yet delivered), "bounded" (only an upper bound, data.bound_ms:
the step lies inside a recorded window), "duration_only" (a measured length
without a recorded start) and "unrecorded" (no time at all; output rows carry
no timestamps, so model turns and tool calls are unrecorded unless a provider
stamped them). A step inside a recorded attempt carries data.attempt.

Stages:

- queued: dispatch to runner start (model, channel, effort).
- worker_start: runner start to the first worker process start.
- attempt: one worker process launch (attempt_id, retry, status, reason,
  failure_class, return_code, error_excerpt, turns, sessions).
- wait: an automatic resume or retry delay (kind, reason, resume_at).
- background_wait: waiting for the worker's own background work.
- model_turn: one reported turn: gen_ai.usage.* tokens, total_tokens,
  cache_hit_ratio, gen_ai.request.model, gen_ai.operation.name "chat", turn,
  session, tool_calls. A turn that reported no usage has usage_reported false.
  agy reports cumulative usage per conversation: data.cumulative is true.
- tool: one tool call (kind, name, text bounded and scrubbed, status,
  exit_code, turn, gen_ai.operation.name "execute_tool", gen_ai.tool.name).
- omitted: tool calls or turns left out of the bounded timeline (omitted, count).
- stall: the job was found silent or waiting for a long time (kind, message).
- identity: commits re-created under the project's identity (status, counts).
- fetch_back: commits fetched into the authority repository (status, counts).
- verify: dispatcher verification (status, passed, failed, not_run, commit).
  Its span is bounded by job end and the recorded verification time.
- wake: controller wake, request to delivery (status, attempts, latency).

Model and tool steps follow their attempt, grouped by turn. They are bounded:
the first and last few of each, with an "omitted" step for the rest.

Every field is chosen by name here; the job's documents are never copied
through, so a token or the prompt in them cannot reach the output.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import dispatcher_verify, job_trace
from .collaboration_registry import _changes_path, project_data_dir

SCHEMA = "context.job-timeline/v1alpha1"
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
HEAD_CALLS = 25
TAIL_CALLS = 60
HEAD_TURNS = 10
TAIL_TURNS = 30
MAX_JOURNAL_ROWS = 400
MAX_TEXT = 200
MAX_NOTE = 400
LIVE_CHUNK_BYTES = 8 * 1024 * 1024
ENDED = {"completed", "failed", "interrupted", "blocked", "lost"}
RUNNING = {"running", "dispatched"}

_RANK = {
    "queued": 0,
    "worker_start": 1,
    "attempt": 2,
    "wait": 3,
    "background_wait": 3,
    "stall": 4,
    "identity": 10,
    "fetch_back": 11,
    "verify": 12,
    "wake": 13,
}
# Credentials in command lines and messages: header and key=value forms,
# bearer values and the value of a --password style flag.
_SECRETS = (
    re.compile(r"(?i)(\bauthorization\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s'\"]+"),
    re.compile(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)(\b(?:[a-z_]*token|secret|password|passwd|api[_-]?key)\b\s*[=:]\s*)[^\s'\"]+"
    ),
    re.compile(
        r"(?i)(--?(?:[a-z-]*token|secret|password|passwd|api[_-]?key)[ ]+)[^\s'\"-][^\s'\"]*"
    ),
)


# ---------------------------------------------------------------- helpers


def _clip(value: Any, limit: int = MAX_TEXT) -> str | None:
    """A short single-line string with obvious credentials removed."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    for pattern in _SECRETS:
        text = pattern.sub(lambda match: match.group(1) + "[redacted]", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _epoch(value: Any) -> float | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).isoformat() if epoch is not None else None


def _ms(start: float | None, end: float | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, round((end - start) * 1000))


def _number(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _integer(value: Any) -> int | None:
    return value if type(value) is int else None


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _pick(*sources: dict[str, Any], key: str, fallback: str | None = None) -> Any:
    for name in (key, fallback):
        for source in sources:
            if name and source.get(name) is not None:
                return source[name]
    return None


# ---------------------------------------------------------------- usage


def genai_usage(usage: Any) -> dict[str, Any]:
    """A stored or computed job usage in the OpenTelemetry gen_ai names.

    gen_ai.usage.input_tokens counts every input token including the cached
    ones (job_trace's prompt_tokens); cache_read and cache_creation say how
    many of them were read from or written to the cache; output_tokens is the
    output (the larger of output and reasoning, as job_trace totals it).
    Tokens are null when the adapter reported none, never zero.
    """
    usage = usage if isinstance(usage, dict) else {}
    reported = bool(usage.get("usage_reported", usage.get("prompt_tokens") is not None))
    output = None
    if reported:
        output = max(
            usage.get("output_tokens") or 0, usage.get("reasoning_output_tokens") or 0
        )
    def tokens(key: str) -> int | None:
        return _integer(usage.get(key)) if reported else None

    return {
        "gen_ai.usage.input_tokens": tokens("prompt_tokens"),
        "gen_ai.usage.output_tokens": output,
        "gen_ai.usage.cache_read.input_tokens": tokens("cached_input_tokens"),
        "gen_ai.usage.cache_creation.input_tokens": tokens("cache_write_input_tokens"),
        "gen_ai.usage.reasoning.output_tokens": tokens("reasoning_output_tokens"),
        "total_tokens": tokens("total_tokens"),
        "cache_hit_ratio": _number(usage.get("cache_hit_ratio")) if reported else None,
        "usage_reported": reported,
    }


def compact_usage(usage: Any, *, live: bool = False) -> dict[str, Any] | None:
    """The usage cell of a job row: tokens, cache hit, turns and tool calls."""
    if not isinstance(usage, dict):
        return None
    if usage.get("schema_version") != job_trace.USAGE_SCHEMA:
        return None
    value = genai_usage(usage)
    value.update(
        {
            "turns": _integer(usage.get("turns")),
            "tool_calls": _integer(usage.get("tool_calls")),
            "tool_calls_failed": _integer(usage.get("tool_calls_failed")),
            "wall_seconds": _number(usage.get("wall_seconds")),
            "partial": bool(usage.get("partial")),
            "live": bool(live),
        }
    )
    return value


def compact_behaviour(behaviour: Any) -> dict[str, Any] | None:
    """A stored behaviour record as a status, a warning count and short warnings."""
    if not isinstance(behaviour, dict):
        return None
    found = [item for item in behaviour.get("diagnostics") or [] if isinstance(item, dict)]
    warnings = [
        {
            "check_id": _clip(item.get("check_id"), 80),
            "severity": _clip(item.get("severity"), 16),
            "message": _clip(item.get("message"), MAX_NOTE),
        }
        for item in found[:8]
    ]
    if not warnings and isinstance(behaviour.get("warnings"), list):
        warnings = [
            {
                "check_id": _clip(item.get("check_id"), 80),
                "severity": _clip(item.get("severity"), 16),
                "message": _clip(item.get("message"), MAX_NOTE),
            }
            for item in behaviour["warnings"][:8]
            if isinstance(item, dict)
        ]
    counts = behaviour.get("counts") if isinstance(behaviour.get("counts"), dict) else {}
    total = _integer(counts.get("total"))
    return {
        "status": _clip(behaviour.get("status"), 32)
        or ("recorded" if warnings else "clean"),
        "total": total if total is not None else len(warnings),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- reading


def _read_trace(job_dir: Path, *, running: bool, test_commands=()) -> job_trace.Trace:
    """The job's output as a trace that also keeps its first calls and turns."""
    trace = _TimelineTrace(test_commands)
    for path in job_trace.output_files(job_dir):
        try:
            stream = path.open("rb")
        except OSError:
            trace.unreadable_files += 1
            continue
        with stream:
            for line in stream:
                if len(line) > job_trace.MAX_LINE_BYTES:
                    trace.oversized_rows += 1
                    continue
                trace.feed_bytes(line)
    if not running:
        # A run still going has not ended: its calls are not a failed turn.
        trace.finish()
    return trace


class _TimelineTrace(job_trace.Trace):
    """A Trace that keeps the first calls and turns beside the latest ones."""

    def __init__(self, test_commands=()):
        super().__init__(test_commands)
        self.head_calls: list[dict[str, Any]] = []
        self.head_turns: list[dict[str, Any]] = []
        self.reported_turns = 0

    def _call(self, *args, **kwargs):
        super()._call(*args, **kwargs)
        if len(self.head_calls) < HEAD_CALLS:
            self.head_calls.append(self.recent_calls[-1])

    def _add_report(self, report, adapter, *, cumulative):
        super()._add_report(report, adapter, cumulative=cumulative)
        if report is None:
            return
        self.reported_turns += 1
        if len(self.head_turns) < HEAD_TURNS:
            self.head_turns.append(self.turn_usage[-1])


def _journal(data_root: Path, project_id: str, job_id: str) -> list[dict[str, Any]]:
    """The change-journal rows of one job, in journal order; heartbeats skipped."""
    needle = job_id.encode()
    rows: list[dict[str, Any]] = []
    try:
        with _changes_path(data_root, project_id).open("rb") as stream:
            for line in stream:
                if needle not in line or b"attempt.heartbeat" in line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(row, dict) or not _belongs(row, job_id):
                    continue
                rows.append(row)
                if len(rows) >= MAX_JOURNAL_ROWS:
                    break
    except OSError:
        return []
    return rows


def _belongs(row: dict[str, Any], job_id: str) -> bool:
    if row.get("job_id") == job_id:
        return True
    attempt = row.get("attempt_id")
    if isinstance(attempt, str) and (
        attempt == job_id or attempt.startswith(job_id + "-retry-")
    ):
        return True
    wake = row.get("wake_event_id")
    return isinstance(wake, str) and wake.endswith(job_id)


# ---------------------------------------------------------------- builder


class _Builder:
    def __init__(self, now: float):
        self.now = now
        self.origin: float | None = None
        self.main: list[tuple[tuple[float, int, int], dict[str, Any]]] = []
        self.children: dict[int, list[dict[str, Any]]] = {}
        self._order = 0

    def add(
        self,
        stage: str,
        started: float | None,
        duration_ms: int | None,
        data: dict[str, Any],
        *,
        timing: str | None = None,
        anchor: float | None = None,
        bound_ms: int | None = None,
    ) -> dict[str, Any]:
        if timing is None:
            timing = (
                "recorded"
                if started is not None and duration_ms is not None
                else "duration_only"
                if duration_ms is not None
                else "unrecorded"
            )
        data = {"timing": timing, **data}
        if bound_ms is not None:
            data["bound_ms"] = bound_ms
        step = {
            "stage": stage,
            "started_at": _iso(started),
            "_start": started,
            "duration_ms": duration_ms,
            "data": data,
        }
        key_time = started if started is not None else anchor
        self._order += 1
        self.main.append(
            ((key_time if key_time is not None else float("inf"), _RANK[stage], self._order), step)
        )
        return step


def timeline(
    data_root: Path | str,
    project_id: str,
    job_id: str,
    *,
    now: float | None = None,
    test_commands=(),
) -> dict[str, Any] | None:
    """The job's timeline, or None when it has no job directory."""
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        return None
    root = Path(data_root)
    job_dir = project_data_dir(root, project_id) / "worker-jobs" / job_id
    job = _read(job_dir / "job.json")
    result = _read(job_dir / "result.json")
    if not job and not result:
        return None
    clock = time.time() if now is None else float(now)
    status = str(_pick(result, job, key="status") or job.get("job_status") or "unknown")
    running = status in RUNNING
    rows = _journal(root, project_id, job_id)
    trace = _read_trace(job_dir, running=running, test_commands=test_commands)

    builder = _Builder(clock)
    dispatched = _epoch(job.get("dispatched_at"))
    runner_start = _epoch(_pick(job, result, key="started_at"))
    finished = _epoch(_pick(result, job, key="finished_at"))
    attempts = _attempts(builder, job, result, rows, status, running, finished)
    first_start = attempts[0]["start"] if attempts else None

    origin = next(
        (t for t in (dispatched, runner_start, first_start) if t is not None), None
    )
    builder.origin = origin

    _queue_steps(builder, job, dispatched, runner_start, first_start, running)
    _wait_steps(builder, job, result, rows, attempts, running)
    _post_steps(builder, job, result, rows, finished)
    shown = _trace_steps(builder, trace, attempts, job, running)

    steps = _finish(builder, attempts)
    outcome_end = finished if finished is not None else (clock if running else None)
    usage = _usage(job, result, trace, attempts, running, finished)
    behaviour = _behaviour(job, result, trace, status)
    return {
        "schema_version": SCHEMA,
        "project_id": project_id,
        "job_id": job_id,
        "task_id": _clip(job.get("task_id"), 128),
        "job": {
            "status": _clip(status, 32),
            "running": running,
            "model": _clip(_pick(job, result, key="model"), 128),
            "channel": _clip(_pick(job, result, key="channel"), 128),
            "effort": _clip(job.get("effort"), 32),
            "assignee": _clip(job.get("assignee"), 128),
            "reason": _clip(_pick(result, job, key="reason"), 200),
            "failure_class": _clip(_pick(result, job, key="failure_class"), 64),
            "exit_code": _integer(_pick(result, job, key="return_code", fallback="exit_code")),
            "error_excerpt": _clip(_pick(result, job, key="error_excerpt"), MAX_NOTE),
            "dispatched_at": _iso(dispatched),
            "started_at": _iso(runner_start),
            "finished_at": _iso(finished),
            "total_duration_ms": _ms(origin, outcome_end),
            "attempts": len(attempts),
        },
        "origin": _iso(origin),
        "span_ms": _span(steps),
        "steps": steps,
        "usage": usage,
        "behaviour": behaviour,
        "bounds": shown,
        "generated_at": _iso(clock),
    }


def _span(steps: list[dict[str, Any]]) -> int | None:
    ends = [
        step["offset_ms"] + (step["duration_ms"] or step["data"].get("bound_ms") or 0)
        for step in steps
        if step.get("offset_ms") is not None
    ]
    return max(ends) if ends else None


def _finish(builder: _Builder, attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = [step for _key, step in sorted(builder.main, key=lambda item: item[0])]
    out: list[dict[str, Any]] = []
    for step in ordered:
        out.append(step)
        index = step.pop("_attempt_index", None)
        if index is not None:
            out.extend(builder.children.get(index, []))
    # Model steps of a job whose attempts are all unknown still belong somewhere.
    if not attempts:
        for index in sorted(builder.children):
            out.extend(builder.children[index])
    for number, step in enumerate(out, start=1):
        start = step.pop("_start", None)
        step["sequence"] = number
        step["offset_ms"] = _ms(builder.origin, start)
        step.pop("_attempt_index", None)
    return [
        {
            "sequence": step["sequence"],
            "stage": step["stage"],
            "started_at": step["started_at"],
            "offset_ms": step["offset_ms"],
            "duration_ms": step["duration_ms"],
            "data": step["data"],
        }
        for step in out
    ]


# ---------------------------------------------------------------- continuity steps


def _attempts(
    builder: _Builder,
    job: dict[str, Any],
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    status: str,
    running: bool,
    finished: float | None,
) -> list[dict[str, Any]]:
    starts = sorted(
        (row for row in rows if row.get("event") == "attempt.started"),
        key=lambda row: (_epoch(row.get("started_at") or row.get("observed_at")) or 0, row.get("cursor", 0)),
    )
    ends: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("event") in {"attempt.retrying", "attempt.finished"} and isinstance(
            row.get("attempt_id"), str
        ):
            ends[row["attempt_id"]] = row
    found: list[dict[str, Any]] = []
    for row in starts:
        attempt_id = str(row.get("attempt_id") or "")
        found.append(
            {
                "attempt_id": attempt_id,
                "retry": _integer(row.get("retry")),
                "model": row.get("model"),
                "start": _epoch(row.get("started_at") or row.get("observed_at")),
                "end_row": ends.get(attempt_id),
            }
        )
    if not found:
        begun = _epoch(job.get("worker_started_at")) or _epoch(_pick(job, result, key="started_at"))
        if begun is not None:
            found.append(
                {
                    "attempt_id": str(job.get("worker_attempt_id") or job.get("job_id") or ""),
                    "retry": 0,
                    "model": job.get("model"),
                    "start": begun,
                    "end_row": None,
                }
            )
    for index, item in enumerate(found):
        last = index == len(found) - 1
        end_row = item["end_row"]
        end = _epoch(end_row.get("finished_at")) if end_row else None
        row_status = end_row.get("status") if end_row else None
        if end is None and last and finished is not None:
            end = finished
        item["end"] = end
        item["status"] = row_status or (status if last and not running else None) or (
            "running" if last and running else "ended"
        )
        item["index"] = index + 1
        open_ = end is None and last and running
        duration = _ms(item["start"], end) if end is not None else (
            _ms(item["start"], builder.now) if open_ else None
        )
        item["open"] = open_
        source = end_row or ({**result, **{"status": status}} if last and not running else {})
        data = {
            "attempt": index + 1,
            "attempt_id": _clip(item["attempt_id"], 160),
            "retry": item["retry"],
            "model": _clip(item["model"], 128),
            "status": _clip(item["status"], 32),
            "reason": _clip(source.get("reason"), 200),
            "failure_class": _clip(source.get("failure_class"), 64),
            "return_code": _integer(source.get("return_code")),
            "error_excerpt": _clip(source.get("error_excerpt"), MAX_NOTE),
        }
        step = builder.add(
            "attempt",
            item["start"],
            duration,
            data,
            timing="open" if open_ else None,
            anchor=item["end"],
        )
        step["_attempt_index"] = index + 1
        item["step"] = step
    return found


def _queue_steps(
    builder: _Builder,
    job: dict[str, Any],
    dispatched: float | None,
    runner_start: float | None,
    first_start: float | None,
    running: bool,
) -> None:
    if dispatched is not None:
        waiting = runner_start is None and running and first_start is None
        end = runner_start if runner_start is not None else (builder.now if waiting else None)
        builder.add(
            "queued",
            dispatched,
            _ms(dispatched, end),
            {
                "model": _clip(job.get("model"), 128),
                "channel": _clip(job.get("channel"), 128),
                "effort": _clip(job.get("effort"), 32),
                "task_id": _clip(job.get("task_id"), 128),
            },
            timing="open" if waiting else None,
        )
    if runner_start is not None and first_start is not None:
        builder.add(
            "worker_start",
            runner_start,
            _ms(runner_start, first_start),
            {"note": "runner start to worker process start"},
        )
    elif runner_start is not None and running:
        builder.add(
            "worker_start",
            runner_start,
            _ms(runner_start, builder.now),
            {"note": "runner started, worker process not yet recorded"},
            timing="open",
        )


def _wait_steps(
    builder: _Builder,
    job: dict[str, Any],
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    running: bool,
) -> None:
    entries = _pick(result, job, key="auto_resume")
    entries = [item for item in entries or [] if isinstance(item, dict)]
    last_start = attempts[-1]["start"] if attempts else None
    for position, entry in enumerate(entries, start=1):
        at = _epoch(entry.get("at"))
        resume = _epoch(entry.get("resume_at"))
        waited = _number(entry.get("waited_seconds"))
        later = last_start is not None and at is not None and last_start > at
        open_ = running and resume is not None and resume > builder.now and not later
        if open_ and at is not None:
            duration, timing = _ms(at, builder.now), "open"
        else:
            duration = round(waited * 1000) if waited is not None else None
            timing = None
        builder.add(
            "wait",
            at,
            duration,
            {
                "kind": "auto-resume",
                "attempt": _integer(entry.get("attempt")) or position,
                "reason": _clip(entry.get("reason"), 64),
                "after_attempt_id": _clip(entry.get("after_attempt_id"), 160),
                "resume_at": _iso(resume),
                "stopped": bool(entry.get("stopped")),
                "error_excerpt": _clip(entry.get("error_excerpt"), MAX_NOTE),
            },
            timing=timing,
        )
    for row in rows:
        if row.get("event") != "attempt.retry-scheduled":
            continue
        if row.get("mode") == "auto-resume" and entries:
            continue  # the job's own auto-resume record already holds it
        at = _epoch(row.get("observed_at"))
        seconds = _number(row.get("wait_seconds"))
        builder.add(
            "wait",
            at,
            round(seconds * 1000) if seconds is not None and at is not None else None,
            {
                "kind": "auto-resume" if row.get("mode") == "auto-resume" else "retry",
                "mode": _clip(row.get("mode"), 32),
                "reason": _clip(row.get("reason") or row.get("failure_class"), 64),
                "resume_at": _clip(row.get("resume_at"), 64),
                "planned_seconds": seconds,
                "after_attempt_id": _clip(row.get("attempt_id"), 160),
            },
        )
    pending: dict[str, float | None] = {}
    for row in rows:
        event = row.get("event")
        at = _epoch(row.get("observed_at"))
        if event == "attempt.background-wait":
            pending[str(row.get("attempt_id"))] = at
        elif event == "attempt.background-resume":
            began = pending.pop(str(row.get("attempt_id")), None)
            waited = _number(row.get("waited_seconds"))
            builder.add(
                "background_wait",
                began,
                _ms(began, at) if began is not None and at is not None else (
                    round(waited * 1000) if waited is not None else None
                ),
                {
                    "attempt_id": _clip(row.get("attempt_id"), 160),
                    "still_running": _integer(row.get("still_running")),
                    "resume": _integer(row.get("resume")),
                },
            )
    for attempt, began in pending.items():
        if began is not None:
            builder.add(
                "background_wait",
                began,
                _ms(began, builder.now) if running else None,
                {"attempt_id": _clip(attempt, 160)},
                timing="open" if running else None,
            )
    for row in rows:
        if row.get("event") == "job.stalled":
            at = _epoch(row.get("observed_at"))
            builder.add(
                "stall",
                at,
                0,
                {
                    "kind": _clip(row.get("kind"), 64),
                    "message": _clip(row.get("message"), MAX_NOTE),
                },
                timing="instant",
            )


def _post_steps(
    builder: _Builder,
    job: dict[str, Any],
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    finished: float | None,
) -> None:
    identity = result.get("commit_identity")
    if isinstance(identity, dict) and identity.get("status"):
        builder.add(
            "identity",
            None,
            None,
            {
                "status": _clip(identity.get("status"), 32),
                "rewritten": _integer(identity.get("rewritten")),
                "old_head": _clip(str(identity.get("old_head") or "")[:12] or None, 16),
                "new_head": _clip(str(identity.get("new_head") or "")[:12] or None, 16),
                "reason": _clip(identity.get("reason"), MAX_NOTE),
            },
            anchor=finished,
        )
    if "commits_fetch" in result:
        fetch = result.get("commits_fetch")
        fetch = fetch if isinstance(fetch, dict) else {}
        failures = [row for row in rows if row.get("event") == "worker.commits-fetch-failed"]
        notes = [_clip(note, 200) for note in (fetch.get("notes") or [])[:3]] if isinstance(
            fetch.get("notes"), list
        ) else []
        builder.add(
            "fetch_back",
            None,
            None,
            {
                "status": _clip(fetch.get("status"), 32) or "unavailable",
                "verified": len(fetch["verified"]) if isinstance(fetch.get("verified"), list) else None,
                "missing": len(fetch["missing"]) if isinstance(fetch.get("missing"), list) else None,
                "branch_action": _clip(fetch.get("branch_action"), 64),
                "notes": notes,
                "failure": _clip(failures[-1].get("reason"), MAX_NOTE) if failures else None,
            },
            anchor=finished,
        )
    verify = result.get("dispatcher_verify")
    verify = verify if isinstance(verify, dict) else None
    mark = job.get("verification") if isinstance(job.get("verification"), dict) else None
    if mark and (mark.get("rerun") or (not verify and "rerun" in mark)):
        verify = mark if mark.get("status") not in {"queued", "running"} else None
    unfinished = False
    if verify is None and mark is not None and mark.get("status") in {"queued", "running"}:
        verify = {key: mark.get(key) for key in ("status", "commit", "commands")}
        unfinished = bool(mark.get("rerun")) or not dispatcher_verify.runner_gone(job)
        if not unfinished:
            verify["reason"] = "the job stopped while " + (
                "queued and ran no verify commands" if mark["status"] == "queued"
                else "its verify commands ran"
            )
    if verify and verify.get("status") not in {None, "none"}:
        sentence = dispatcher_verify.closing_sentence(verify.get("reason"))
        recorded = [row for row in rows if row.get("event") == "worker.verification-recorded"]
        end = _epoch(recorded[-1].get("observed_at")) if recorded else _epoch(verify.get("recorded_at"))
        is_open = unfinished
        bound = _ms(finished, end) if finished is not None and end is not None else None
        builder.add(
            "verify",
            finished,
            _ms(finished, builder.now) if is_open and finished is not None else None,
            {
                "status": _clip(verify.get("status"), 32),
                "commit": _clip(str(verify.get("commit") or "")[:12] or None, 16),
                "passed": _integer(verify.get("passed")),
                "failed": _integer(verify.get("failed")),
                "not_run": _integer(verify.get("not_run")),
                "required_failed": _integer(verify.get("required_failed")),
                "commands": _integer(verify.get("commands")),
                "reason": _clip(verify.get("reason"), MAX_NOTE),
                **({"sentence": sentence} if sentence else {}),
            },
            timing="open" if is_open else ("bounded" if bound is not None else "unrecorded"),
            bound_ms=bound,
            anchor=finished,
        )
    requested = [row for row in rows if row.get("event") == "controller.wake-requested"]
    delivered = {
        row.get("wake_event_id"): row
        for row in rows
        if row.get("event") == "controller.wake-delivered"
    }
    failed: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("event") == "controller.wake-failed":
            failed.setdefault(row.get("wake_event_id"), []).append(row)
    for row in requested:
        at = _epoch(row.get("observed_at"))
        done = delivered.get(row.get("event_id"))
        misses = failed.get(row.get("event_id"), [])
        arrived = _epoch((done or {}).get("delivered_at") or (done or {}).get("observed_at"))
        state = "delivered" if done else ("failed" if misses and misses[-1].get("exhausted") else "pending")
        builder.add(
            "wake",
            at,
            _ms(at, arrived) if done else None,
            {
                "status": state,
                "attempts": _integer((done or {}).get("attempts")) or (len(misses) or None),
                "latency_seconds": _number((done or {}).get("latency_seconds")),
                "delivery_seconds": _number((done or {}).get("delivery_seconds")),
                "error": _clip(misses[-1].get("error"), MAX_NOTE) if misses else None,
            },
            timing=None if done else "pending",
        )


# ---------------------------------------------------------------- model steps


def _bounded(head: list[Any], tail: list[Any], total: int, key: str) -> tuple[list[Any], int]:
    """First and last entries without repeats, and how many of `total` are left out."""
    seen = {item[key] for item in head}
    merged = list(head) + [item for item in tail if item[key] not in seen]
    return merged, max(0, total - len(merged))


def _trace_steps(
    builder: _Builder,
    trace: _TimelineTrace,
    attempts: list[dict[str, Any]],
    job: dict[str, Any],
    running: bool,
) -> dict[str, Any]:
    model = _clip(job.get("model"), 128)
    adapters = sorted(trace.adapters)
    calls, call_gap = _bounded(
        trace.head_calls[:HEAD_CALLS],
        list(trace.recent_calls)[-TAIL_CALLS:],
        trace.calls,
        "i",
    )
    turns, turn_gap = _bounded(
        trace.head_turns[:HEAD_TURNS],
        list(trace.turn_usage)[-TAIL_TURNS:],
        trace.reported_turns,
        "turn",
    )
    # Turns that reported no usage are not in turn_usage; calls still name them.
    by_turn = {item["turn"]: item for item in turns}
    for call in calls:
        by_turn.setdefault(call.get("turn"), None)
    per_turn: dict[Any, list[dict[str, Any]]] = {}
    for call in calls:
        per_turn.setdefault(call.get("turn"), []).append(call)
    last_attempt = len(attempts) or 1

    def attempt_of(session: Any) -> int:
        number = session if isinstance(session, int) and session > 0 else last_attempt
        return min(number, last_attempt)

    sessions: dict[int, set[Any]] = {}
    turn_counts: dict[int, int] = {}
    shown_calls = 0
    for number in sorted(key for key in by_turn if isinstance(key, int)):
        report = by_turn[number]
        owner = attempt_of(report["session"]) if report else last_attempt
        bucket = builder.children.setdefault(owner, [])
        sessions.setdefault(owner, set()).add(report["session"] if report else None)
        turn_counts[owner] = turn_counts.get(owner, 0) + 1
        mine = per_turn.get(number, [])
        window = attempts[owner - 1] if attempts and owner - 1 < len(attempts) else None
        usage = (
            genai_usage(
                {
                    **report,
                    "usage_reported": True,
                    "total_tokens": _total(report),
                    "cache_hit_ratio": round(report["cached_input_tokens"] / report["prompt_tokens"], 4)
                    if report.get("prompt_tokens")
                    else None,
                }
            )
            if report
            else genai_usage({"usage_reported": False})
        )
        data = {
            "timing": "unrecorded",
            "turn": number,
            "attempt": owner,
            "session": report["session"] if report else None,
            "adapter": _clip(report["adapter"], 32) if report else (adapters[0] if len(adapters) == 1 else None),
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": model,
            **usage,
            "cumulative": bool(report and report.get("adapter") == "agy"),
            "tool_calls": len(mine),
            "tool_calls_failed": sum(1 for call in mine if call.get("status") == "failed"),
            "in_progress": bool(running and not report and number == trace.turns + 1),
        }
        if window and window.get("start") is not None:
            data["window"] = {
                "start": _iso(window["start"]),
                "end": _iso(window["end"]) if window.get("end") is not None else None,
            }
        bucket.append(_child("model_turn", data))
        for call in mine:
            shown_calls += 1
            bucket.append(
                _child(
                    "tool",
                    {
                        "timing": "unrecorded",
                        "i": call.get("i"),
                        "kind": _clip(call.get("kind"), 32),
                        "name": _clip(call.get("name"), 80),
                        "text": _clip(call.get("text"), MAX_TEXT),
                        "status": _clip(call.get("status"), 16),
                        "exit_code": _integer(call.get("exit_code")),
                        "turn": number,
                        "attempt": owner,
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": _clip(call.get("name"), 80),
                    },
                )
            )
    if call_gap:
        builder.children.setdefault(last_attempt, []).append(
            _child("omitted", {"timing": "unrecorded", "omitted": "tool", "count": call_gap})
        )
    if turn_gap:
        builder.children.setdefault(last_attempt, []).append(
            _child("omitted", {"timing": "unrecorded", "omitted": "model_turn", "count": turn_gap})
        )
    for step_owner, step in ((attempt["index"], attempt["step"]) for attempt in attempts):
        step["data"]["turns"] = turn_counts.get(step_owner, 0)
        step["data"]["sessions"] = len(sessions.get(step_owner, ()))
    return {
        "tool_steps": {"shown": shown_calls, "total": trace.calls},
        "model_turns": {
            "shown": sum(1 for key in by_turn if isinstance(key, int)),
            "total": trace.turns,
        },
    }


def _total(report: dict[str, Any]) -> int:
    return report["prompt_tokens"] + max(
        report.get("output_tokens", 0), report.get("reasoning_output_tokens", 0)
    )


def _child(stage: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "stage": stage,
        "started_at": None,
        "_start": None,
        "duration_ms": None,
        "data": data,
    }


# ---------------------------------------------------------------- usage and behaviour


def _usage(
    job: dict[str, Any],
    result: dict[str, Any],
    trace: job_trace.Trace,
    attempts: list[dict[str, Any]],
    running: bool,
    finished: float | None,
) -> dict[str, Any]:
    stored = _pick(result, job, key="usage")
    live = not (isinstance(stored, dict) and stored.get("schema_version") == job_trace.USAGE_SCHEMA)
    if live:
        first = attempts[0]["start"] if attempts else None
        stored = job_trace.summarize(
            trace,
            attempt_id=(attempts[-1]["attempt_id"] if attempts else None) or None,
            auto_resumes=_pick(result, job, key="auto_resume"),
            background_resumes=result.get("background_resumes"),
            started_at=_iso(first),
            finished_at=_iso(finished),
            partial=running,
            pending=running,
        )
    value = compact_usage(stored, live=live) or {}
    for key in (
        "attempts",
        "retries",
        "auto_resumes",
        "sessions",
        "commands",
        "commands_failed",
        "check_commands",
        "files_changed",
        "active_seconds",
    ):
        value[key] = _number(stored.get(key))
    value["adapter"] = _clip(stored.get("adapter"), 64)
    return value


def _behaviour(
    job: dict[str, Any],
    result: dict[str, Any],
    trace: job_trace.Trace,
    status: str,
) -> dict[str, Any]:
    stored = compact_behaviour(_pick(result, job, key="behaviour"))
    if stored is not None:
        return {**stored, "source": "recorded"}
    try:
        report = job_trace.behaviour_report(trace, completed=status == "completed")
    except Exception:  # informational; never fails the timeline
        return {"status": "unavailable", "source": "live", "total": 0, "warnings": []}
    value = compact_behaviour({"diagnostics": report["diagnostics"], "counts": report["counts"]})
    return {**(value or {}), "source": "live"}


# ---------------------------------------------------------------- live usage for a roster


class LiveUsage:
    """Usage of running jobs, read incrementally from the end of their output.

    A running job has no stored usage yet. Each call reads only the bytes
    appended since the last one (complete lines only) into a kept Trace, so a
    roster that refreshes every few seconds never re-reads a whole log.
    """

    def __init__(self, limit: int = 16):
        self.limit = limit
        self._lock = threading.Lock()
        self._states: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def usage(self, job_dir: Path | str) -> dict[str, Any] | None:
        job_dir = Path(job_dir)
        files = job_trace.output_files(job_dir)
        if len(files) != 1:
            return None
        path = files[0]
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            return None
        with self._lock:
            state = self._states.get(key)
            if state is None or size < state["offset"]:
                state = {"trace": job_trace.Trace(), "offset": 0, "value": None}
            self._states[key] = state
            self._states.move_to_end(key)
            while len(self._states) > self.limit:
                self._states.popitem(last=False)
            if size > state["offset"]:
                try:
                    with path.open("rb") as stream:
                        stream.seek(state["offset"])
                        chunk = stream.read(min(size - state["offset"], LIVE_CHUNK_BYTES))
                except OSError:
                    return state["value"]
                cut = chunk.rfind(b"\n") + 1
                for line in chunk[:cut].splitlines():
                    if len(line) <= job_trace.MAX_LINE_BYTES:
                        state["trace"].feed_bytes(line)
                state["offset"] += cut
                summary = job_trace.summarize(state["trace"], partial=True, pending=True)
                state["value"] = compact_usage(summary, live=True)
            return state["value"]
