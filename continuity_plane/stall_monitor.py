"""Periodic sweep over running jobs: lost processes, long silences, long waits.

Lost jobs were found only when someone dispatched or listed jobs, so a
supervisor killed by the OOM killer or a reboot stayed "running" until the
controller happened to look. The owner channel runs this sweep about once a
minute on the state host; `continuity worker sweep` runs it from cron or by
hand on any host.

A lost job is ended through the existing reaper, which records `job.lost` and a
controller wake. A job that is alive but silent, or waiting a long time to
auto-resume, gets one wake and one `job.stalled` event per episode; the job
itself is left alone (its own idle timeout decides when to end it).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    _record_change,
    default_data_root,
    list_projects,
    project_data_dir,
)

SILENT_SECONDS = 30 * 60
LONG_WAIT_SECONDS = 30 * 60
SWEEP_EVERY_SECONDS = 60
# A job that keeps hitting capacity or rate limits writes those reconnect lines
# as output, so it never looks silent while it barely moves.
CRAWL_AFTER_SECONDS = 60 * 60
CRAWL_RECONNECTS = 10
_RECONNECT_MARKERS = ("at capacity", "rate limit", "rate_limit", "429", "too many requests", "overloaded")
_TAIL_BYTES = 512 * 1024
_RUNNING = {"running", "dispatched"}


def _running_rows(data: Path, project_id: str) -> list[dict[str, Any]]:
    index = project_data_dir(data, project_id) / "worker-jobs.json"
    try:
        rows = json.loads(index.read_text(encoding="utf-8")) if index.exists() else {}
    except (OSError, ValueError):
        return []
    return [
        {**row, "task_id": task_id}
        for task_id, row in rows.items()
        if isinstance(row, dict) and (row.get("job_status") or row.get("status")) in _RUNNING
    ]


def _parse(stamp: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _notify(data: Path, project_id: str, row: dict[str, Any], *, kind: str, headline: str,
            detail: dict[str, Any]) -> bool:
    """One wake and one `job.stalled` event per job and episode (idempotent by event id)."""
    from .controller_wake import request_wake

    from .collaboration_registry import _changes_path
    from .journal_index import find_event

    job_id = row["job_id"]
    episode = detail.get("episode", kind)
    event_id = f"job-stalled:{project_id}:{job_id}:{episode}"
    if find_event(_changes_path(data, project_id), event_id) is not None:
        return False
    _record_change(
        data,
        project_id,
        "job.stalled",
        row["task_id"],
        event_id=event_id,
        job_id=job_id,
        kind=kind,
        model=row.get("model"),
        assignee=row.get("assignee"),
        message=headline,
        **{k: v for k, v in detail.items() if k != "episode"},
    )
    request_wake(
        data,
        project_id,
        row["task_id"],
        job_id=job_id,
        assignee=row.get("assignee"),
        status="running",
        reason=kind,
        model=row.get("model"),
        headline=headline,
        event_suffix=episode,
    )
    return True


def sweep(data_root=None, *, now: datetime | None = None,
          silent_seconds: int = SILENT_SECONDS,
          long_wait_seconds: int = LONG_WAIT_SECONDS) -> dict[str, Any]:
    """Reap lost jobs and flag silent or long-waiting ones in every project."""
    from .worker_dispatch import _job_liveness, reap_lost_jobs

    data = Path(data_root or default_data_root())
    moment = now or datetime.now(UTC)
    summary: dict[str, Any] = {"projects": 0, "running": 0, "lost": [], "stalled": []}
    for project in list_projects(data):
        project_id = project["project_id"]
        if not _running_rows(data, project_id):
            continue
        summary["projects"] += 1
        try:
            lost = reap_lost_jobs(data, project_id, now=moment)
        except (OSError, ValueError):
            lost = []
        summary["lost"].extend(
            {"project_id": project_id, "task_id": row["task_id"], "job_id": row["job_id"]}
            for row in lost
        )
        for row in _running_rows(data, project_id):
            if not row.get("job_id"):
                continue
            summary["running"] += 1
            live = _job_liveness(data, project_id, row, moment)
            if live.get("runner") != "alive":
                continue  # gone jobs are the reaper's; remote ones are their host's
            job = _job_document(data, project_id, row)
            waiting = job.get("auto_resume_waiting")
            if isinstance(waiting, dict):
                resume_at = _parse(waiting.get("resume_at"))
                if resume_at and (resume_at - moment).total_seconds() >= long_wait_seconds:
                    headline = (
                        f"Continuity: {row['task_id']} is waiting for {waiting.get('reason')} "
                        f"and resumes at {waiting.get('resume_at')}; stop or hand it off if that is too long."
                    )
                    if _notify(data, project_id, row, kind="long-wait", headline=headline,
                               detail={"episode": f"wait-{waiting.get('attempt')}",
                                       "resume_at": waiting.get("resume_at")}):
                        summary["stalled"].append({"task_id": row["task_id"], "kind": "long-wait"})
                continue
            started = _parse(job.get("started_at") or job.get("dispatched_at"))
            output = project_data_dir(data, project_id) / "worker-jobs" / row["job_id"] / "output.jsonl"
            if started and (moment - started).total_seconds() >= CRAWL_AFTER_SECONDS:
                reconnects = _reconnects(output)
                if reconnects >= CRAWL_RECONNECTS:
                    minutes = int((moment - started).total_seconds() // 60)
                    headline = (
                        f"Continuity: {row['task_id']} ({row.get('model')}) has hit {reconnects} capacity or "
                        f"rate-limit reconnects in {minutes} min; it is barely moving. Consider worker handoff "
                        f"to another model."
                    )
                    if _notify(data, project_id, row, kind="crawling", headline=headline,
                               detail={"episode": "crawling", "reconnects": reconnects}):
                        summary["stalled"].append({"task_id": row["task_id"], "kind": "crawling"})
                if not _has_structured_output(output):
                    minutes = int((moment - started).total_seconds() // 60)
                    headline = (
                        f"Continuity: {row['task_id']} ({row.get('model')}) has run {minutes} min without "
                        f"reporting any model event; its output is only text (for example connection "
                        f"warnings). The agent may never have started; check the adapter or hand it off."
                    )
                    if _notify(data, project_id, row, kind="no-model-output", headline=headline,
                               detail={"episode": "no-model-output"}):
                        summary["stalled"].append({"task_id": row["task_id"], "kind": "no-model-output"})
            idle = live.get("idle_seconds")
            if idle is not None and idle >= silent_seconds:
                minutes = int(idle // 60)
                headline = (
                    f"Continuity: {row['task_id']} ({row.get('model')}) has written no output for "
                    f"{minutes} min while its processes are alive; check it with worker jobs or stop it."
                )
                # One episode per silence: a new burst of output starts a new one.
                episode = f"silent-{live.get('last_output_at')}"
                if _notify(data, project_id, row, kind="silent", headline=headline,
                           detail={"episode": episode, "idle_seconds": idle,
                                   "last_output_at": live.get("last_output_at")}):
                    summary["stalled"].append({"task_id": row["task_id"], "kind": "silent"})
    return summary


def _reconnects(path: Path) -> int:
    """Provider-limit error lines in the output (its last 512 KB)."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - _TAIL_BYTES))
            tail = stream.read().decode("utf-8", "replace").lower()
    except OSError:
        return 0
    count = 0
    for line in tail.splitlines():
        if '"type":"error"' in line.replace(" ", "") and any(marker in line for marker in _RECONNECT_MARKERS):
            count += 1
    return count


def _has_structured_output(path: Path) -> bool:
    """Whether any JSON event line appears at the start or end of the output.

    Agent CLIs report their events as JSON lines; a job whose output is only
    text such as repeated connection warnings has not shown any model work.
    """
    try:
        with path.open("rb") as stream:
            head = stream.read(_TAIL_BYTES)
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - _TAIL_BYTES))
            tail = stream.read()
    except OSError:
        return True
    return any(line.lstrip().startswith(b"{") for chunk in (head, tail) for line in chunk.splitlines())


def _job_document(data: Path, project_id: str, row: dict[str, Any]) -> dict[str, Any]:
    path = project_data_dir(data, project_id) / "worker-jobs" / row["job_id"] / "job.json"
    try:
        return {**row, **json.loads(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return row


def register_cli(sub) -> None:
    parser = sub.add_parser(
        "sweep",
        help="end lost jobs and flag silent or long-waiting ones in every project (cron-friendly)",
    )
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--silent-minutes", type=int, default=SILENT_SECONDS // 60)
    parser.add_argument("--long-wait-minutes", type=int, default=LONG_WAIT_SECONDS // 60)
    parser.set_defaults(handler=_command, worker_action="sweep")


def _command(args) -> int:
    value = sweep(
        args.data_root,
        silent_seconds=max(60, args.silent_minutes * 60),
        long_wait_seconds=max(60, args.long_wait_minutes * 60),
    )
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return 0
