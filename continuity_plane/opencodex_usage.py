"""What opencodex served for a worker job, by provider and model.

The worker reports its own token count, but not which model answered, nor
failed requests. After a resume Codex reports the whole session again, and a
job that was stopped reports nothing. The request log has one row per request.

A row is written when its request ends, so rows are ordered by end time while
`timestamp` is the start. The log is read backwards in blocks until a request
that ended before the first job began; it is never loaded whole. Conversation
ids, account labels and message text are not returned.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from . import job_trace
from .opencodex_failure import conversation_id, read_thread_id

SCHEMA = "context.opencodex-usage/v1alpha1"
BLOCK_BYTES = 1024 * 1024
# About a day of requests on a busy host.
JOB_LIMIT_BYTES = 128 * 1024 * 1024
MAX_GROUPS = 16
_CONVERSATION = re.compile(rb'"conversationId"\s*:\s*"([0-9a-f]{32})"')
_TOKENS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "cache_write_input_tokens": "cacheCreationInputTokens",
    "output_tokens": "outputTokens",
    "reasoning_output_tokens": "reasoningOutputTokens",
}


_KEPT = (
    "conversationId", "timestamp", "durationMs", "status", "provider",
    "model", "resolvedModel", "servedModel", "usage",
)


def _milliseconds(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp() * 1000


def _is_number(value):
    # The bound also refuses infinity, not-a-number and absurdly long integers.
    return type(value) in (int, float) and abs(value) < 2**53


def _count(value):
    return int(value) if _is_number(value) and value >= 0 else 0


def _ended(line):
    """When the request of a log line ended, in milliseconds; None for a bad line."""
    try:
        row = json.loads(line)
        started, duration = row["timestamp"], row.get("durationMs", 0)
        return started + duration if _is_number(started) and _is_number(duration) else None
    except (ValueError, TypeError, KeyError):
        return None


def _blocks(stream, size, limit):
    """Whole lines from the end of the log, newest block first.

    Raises OSError when the log gets shorter while it is read.
    """
    position, tail, read = size, b"", 0
    while position > 0 and (limit is None or read < limit):
        length = min(BLOCK_BYTES, position)
        position -= length
        stream.seek(position)
        data = stream.read(length)
        if len(data) != length:
            raise OSError("the request log was cut while it was read")
        data += tail
        read += length
        if position:
            tail, newline, data = data.partition(b"\n")
            if not newline:
                tail, data = tail + data, b""
        if data:
            yield data.splitlines()


def _matching_rows(wanted, start, path, limit):
    """(rows of the wanted conversations, end time of the oldest request seen).

    Reading stops once that time is before `start`. It is None for a log
    without a readable row.
    """
    rows, oldest = [], None
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        for lines in _blocks(stream, size, limit):
            for line in lines:
                found = _CONVERSATION.search(line)
                if found is None or found[1].decode() not in wanted:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("conversationId") in wanted:
                    rows.append({key: row[key] for key in _KEPT if key in row})
            first = next((end for end in map(_ended, lines) if end is not None), None)
            if first is not None:
                oldest = first
                if first < start:
                    break
    return rows, oldest


def _owned(rows, spans):
    """The rows of each span, every row in one span at most.

    Spans of one thread overlap when a job died and was only found dead after
    the next one had started; the request is then the later job's.
    """
    by_conversation = {}
    for index, (conversations, _start, _end) in enumerate(spans):
        for name in conversations:
            by_conversation.setdefault(name, []).append(index)
    owned = [[] for _ in spans]
    for row in rows:
        at = row.get("timestamp")
        if not _is_number(at):
            continue
        covering = [
            index for index in by_conversation[row["conversationId"]]
            if spans[index][1] <= at <= spans[index][2]
        ]
        if covering:
            owned[max(covering, key=lambda index: spans[index][1])].append(row)
    return owned


def _summary(rows, complete):
    groups = {}
    for row in rows:
        # A failed request has no served model, only the one it was sent to.
        model = row.get("servedModel") or row.get("resolvedModel") or row.get("model")
        key = (str(row.get("provider") or "unknown")[:64], str(model or "unknown")[:128])
        group = groups.setdefault(
            key, {"requests": 0, "failed": 0, **dict.fromkeys(_TOKENS, 0), "failed_tokens": 0, "duration_ms": 0}
        )
        usage = row.get("usage") if isinstance(row.get("usage"), dict) else {}
        group["requests"] += 1
        group["duration_ms"] += _count(row.get("durationMs"))
        for name, field in _TOKENS.items():
            group[name] += _count(usage.get(field))
        if _count(row.get("status")) >= 400:
            group["failed"] += 1
            group["failed_tokens"] += _count(usage.get("inputTokens")) + _count(
                usage.get("outputTokens")
            )
    if not groups:
        return None
    while len(groups) > MAX_GROUPS:
        # The totals are sums over the groups, so the smallest are merged, not cut.
        least = sorted(groups, key=lambda key: (groups[key]["input_tokens"], key))
        rest = groups.setdefault(("other", "other"), dict.fromkeys(groups[least[0]], 0))
        for key in [key for key in least if key != ("other", "other")][: len(groups) - MAX_GROUPS]:
            for name, value in groups.pop(key).items():
                rest[name] += value
    return {
        "schema_version": SCHEMA,
        "complete": complete,
        "groups": [
            {"provider": provider, "served_model": model, **stats}
            for (provider, model), stats in sorted(groups.items())
        ],
    }


def _threads(job, usage):
    """Every thread the job ran on.

    The thread file names the last one. A launch that failed and was retried
    in a new session has others, named in the job's output.
    """
    threads = {read_thread_id(job.get("thread_file"))}
    if job.get("job_dir") and _count((usage or {}).get("sessions")) > 1:
        for path in job_trace.output_files(job["job_dir"]):
            try:
                with path.open("rb") as stream:
                    for line in stream:
                        if b"thread.started" not in line[:200]:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("type") == "thread.started":
                            threads.add(row.get("thread_id"))
            except OSError:
                continue
    return {thread for thread in threads if isinstance(thread, str) and thread}


def attribute(jobs, *, home=None, limit_bytes=JOB_LIMIT_BYTES):
    """One entry per (job, usage), in order, from a single pass over the log.

    Each is the usage with the attribution added, or the usage it was given.
    A job needs `thread_file`, `started_at` and `finished_at`. Without a thread
    id the log is not opened. Two jobs may share a thread; each gets the
    requests that began while it ran (see _owned). Never raises.
    """
    jobs = [(job, usage if isinstance(usage, dict) else None) for job, usage in jobs]
    unchanged = [usage for _, usage in jobs]
    spans = []
    for job, usage in jobs:
        start, end = _milliseconds(job.get("started_at")), _milliseconds(job.get("finished_at"))
        threads = _threads(job, usage) if start is not None and end is not None else ()
        spans.append(({conversation_id(thread) for thread in threads}, start, end))
    known = [span for span in spans if span[0]]
    if not known:
        return unchanged
    root = Path(home or os.environ.get("OPENCODEX_HOME") or (Path.home() / ".opencodex"))
    try:
        rows, oldest = _matching_rows(
            set().union(*(span[0] for span in known)),
            min(span[1] for span in known),
            root / "usage.jsonl",
            limit_bytes,
        )
    except OSError:
        return unchanged
    found = []
    owned = _owned(rows, spans)
    for (job, usage), (conversations, start, _end), mine in zip(jobs, spans, owned, strict=True):
        # Not complete: the log began after the job did (rotated or cut), or
        # the limit was hit.
        value = _summary(mine, oldest is not None and start is not None and oldest < start)
        # Codex counts a whole session again each time it is resumed, also
        # when that happened inside the job.
        resumed = bool(job.get("resume")) or (
            _count((usage or {}).get("sessions")) > len(conversations)
        )
        if value and usage is None:
            # The worker left no output. A part of its requests is no usage.
            usage = job_trace.summarize(
                job_trace.Trace(),
                started_at=job.get("started_at"),
                finished_at=job.get("finished_at"),
            ) if value["complete"] else None
        found.append(apply(usage, value, resumed=resumed) if usage else usage)
    return found


def apply(usage, attribution, *, resumed=False):
    """The job's usage with the attribution, and its token counts when they are better.

    The two counts are never added. The log's count replaces the worker's only
    when it is complete, and for a job that was not resumed only when it is not
    lower: a worker that reported more used requests the log does not link.
    """
    if not attribution:
        return usage
    usage = {**usage, "opencodex": attribution}
    if not attribution["complete"] or usage.get("adapter") not in (None, "codex"):
        return usage
    totals = {name: sum(g[name] for g in attribution["groups"]) for name in _TOKENS}
    prompt = totals["input_tokens"]
    if not prompt or (
        usage.get("usage_reported") and not resumed and prompt < _count(usage.get("input_tokens"))
    ):
        return usage
    return {
        **usage,
        **totals,
        "prompt_tokens": prompt,
        "total_tokens": prompt + max(totals["output_tokens"], totals["reasoning_output_tokens"]),
        "cache_hit_ratio": round(totals["cached_input_tokens"] / prompt, 4),
        "usage_reported": True,
    }


def lines(usage):
    """Report lines: who served the job."""
    attribution = usage.get("opencodex") if isinstance(usage, dict) else None
    if not isinstance(attribution, dict):
        return []
    return [
        f"served: {g['provider']} {g['served_model']} | requests={g['requests']} failed={g['failed']} "
        f"| in={g['input_tokens']} cached={g['cached_input_tokens']} out={g['output_tokens']}"
        + (f" failed_tokens={g['failed_tokens']}" if g["failed_tokens"] else "")
        + f" | request_time={g['duration_ms'] / 1000:.0f}s"
        + ("" if attribution.get("complete") else " | partial: the log does not reach back to the start")
        for g in attribution.get("groups") or []
    ]
