"""Background work a worker leaves running when its turn ends.

A print-mode executor (``agy -p``, ``claude -p``, ``codex exec``) exits when the
model ends its turn. A model that started a build in the background and ended
the turn "waiting for it" leaves nothing to wake it again, so the job used to
end as ``completed`` with a "waiting for ..." report.

At the end of an attempt the supervisor collects three kinds of evidence:

- processes still alive in the worker's session or process group (``cmd &``,
  ``nohup``), which only Linux ``/proc`` can list; other POSIX hosts only
  learn whether the process group still exists;
- tool steps the adapter's stream reported as started but never finished
  (agy ``step_update`` rows still ``ACTIVE`` at the ``result`` row);
- a final report whose last lines say it is waiting for a build, test, task or
  command to finish.

Leftover processes alone are only noted: tools such as compiler caches or
build servers legitimately outlive a worker. They count when the report says
it is waiting or the stream shows an unfinished tool step, after a short grace
period that lets the executor's own helpers (MCP servers, for example) exit.
Running work may be waited for and resumed in the same session, bounded by the
project policy and the job timeout. A report that only says it is waiting, with
nothing observed running, is never resumed: the job ends nonterminal so the
controller decides, and the same claim cannot loop.
"""

from __future__ import annotations

import os
import re
import signal
import time
from pathlib import Path

MODES = ("resume", "nonterminal", "off")
DEFAULT_POLICY = {"mode": "resume", "max_resumes": 2, "max_wait_seconds": 3600}
MAX_RESUMES_LIMIT = 5
MAX_WAIT_LIMIT = 24 * 60 * 60
FAILURE_CLASS = "waiting-on-background"
WAIT_POLL_SECONDS = 1.0
GRACE_SECONDS = 3.0
REPORT_TAIL_CHARS = 800
LISTED = 20

CONTINUATION = (
    "Continuity: your previous turn ended while background work you started was "
    "still running, so nothing could wake you when it finished.\n"
    "{background_work}\n"
    "Check the results of that work now (exit codes, logs, test output) and continue "
    "the assigned task. Do not end your turn while a build, test or measurement you "
    "started is still running: run it in the foreground, or keep checking it until it "
    "finishes, and only then write the final report."
)

_WAITING = (
    re.compile(
        r"\b(?:waiting|wait|waits)\s+(?:for|on|until)\b[^\n]{0,200}?"
        r"(?:\b(?:finish(?:es|ed)?|complet(?:e|es|ed|ion)|done|exit|end)\b"
        r"|\b(?:build|builds|test|tests|ctest|suite|run|measurement|benchmark|job|task|tasks|command|process)\b"
        r"|\btask-\d+\b)",
        re.I,
    ),
    re.compile(
        r"\bstill\s+running\b"
        r"|\brunning\s+in\s+the\s+background\b"
        r"|\b(?:will|I'll)\s+(?:check|report|continue|resume)\b[^\n]{0,80}\b(?:once|when|after)\b[^\n]{0,80}\b(?:finish(?:es)?|complete[sd]?|done)\b",
        re.I,
    ),
    re.compile(r"等待[^。\n]{0,60}(?:完成|结束|跑完|结果)|仍在(?:运行|跑|执行)|后台(?:运行|执行)中"),
)
_NEGATED = re.compile(
    r"\b(?:no|not|nothing|none|never|without)\b[^.\n]{0,40}"
    r"(?:running|waiting|in\s+the\s+background)"
    r"|没有[^。\n]{0,20}(?:运行|等待|后台)",
    re.I,
)
_TASK_ID = re.compile(r"\btask-\d{1,9}\b")


def normalize_policy(value=None):
    """A complete background-work policy; unknown or absent fields get defaults."""
    value = value if isinstance(value, dict) else {}
    mode = value.get("mode", DEFAULT_POLICY["mode"])
    if mode not in MODES:
        raise ValueError("background-work mode must be one of: " + ", ".join(MODES))
    resumes = value.get("max_resumes", DEFAULT_POLICY["max_resumes"])
    if type(resumes) is not int or not 0 <= resumes <= MAX_RESUMES_LIMIT:
        raise ValueError(f"max-resumes must be an integer between 0 and {MAX_RESUMES_LIMIT}")
    wait = value.get("max_wait_seconds", DEFAULT_POLICY["max_wait_seconds"])
    if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT_LIMIT:
        raise ValueError(f"max-wait-seconds must be between 0 and {MAX_WAIT_LIMIT}")
    return {"mode": mode, "max_resumes": resumes, "max_wait_seconds": wait}


def reports_waiting(text):
    """True when the report's closing lines say it waits on unfinished work."""
    if not isinstance(text, str) or not text.strip():
        return False
    tail = text.strip()[-REPORT_TAIL_CHARS:]
    for line in re.split(r"(?<=[.!?。！？])\s+|\n+", tail):
        if _NEGATED.search(line):
            continue
        if any(pattern.search(line) for pattern in _WAITING):
            return True
    return False


def reported_task_ids(text):
    if not isinstance(text, str):
        return []
    tail = text.strip()[-REPORT_TAIL_CHARS:]
    return list(dict.fromkeys(_TASK_ID.findall(tail)))[:LISTED]


def _stat(pid):
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    fields = raw.rsplit(")", 1)[1].split()
    return fields[0], int(fields[2]), int(fields[3])  # state, pgrp, session


def _command(pid):
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    text = raw.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
    return text[:200] or None


def leftover_processes(leader_pid):
    """Live processes still in the exited worker's session or process group.

    The worker is started with ``start_new_session``, so its pid is both its
    session and process-group id. Work detached with ``setsid`` or a daemon
    double-fork leaves the session and is not reported.
    """
    if os.name == "nt" or type(leader_pid) is not int or leader_pid <= 0:
        return []
    proc = Path("/proc")
    if not (proc / "self" / "stat").exists():
        try:
            os.killpg(leader_pid, 0)
        except PermissionError:
            pass  # the group exists; this process may not signal it
        except (OSError, ValueError):
            return []
        return [{"pid": None, "process_group": leader_pid, "command": None}]
    found = []
    me = os.getpid()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in (me, leader_pid):
            continue
        try:
            state, pgrp, session = _stat(pid)
        except (OSError, ValueError, IndexError):
            continue
        if state in {"Z", "X"} or leader_pid not in (pgrp, session):
            continue
        found.append({"pid": pid, "command": _command(pid)})
        if len(found) >= LISTED:
            break
    return sorted(found, key=lambda row: row["pid"])


def _alive(pid):
    try:
        state = _stat(pid)[0]
    except (OSError, ValueError, IndexError):
        try:
            os.kill(pid, 0)
        except PermissionError:
            return True
        except (OSError, ValueError):
            return False
        return True
    return state not in {"Z", "X"}


def still_running(leader_pid, processes):
    """The subset of earlier observed processes that is still alive."""
    if any(row.get("pid") is None for row in processes):
        return leftover_processes(leader_pid)
    return [row for row in processes if _alive(row["pid"])]


def assess(leader_pid, *, pending=(), report_text=None, grace=None):
    """Evidence of unfinished background work, or None when there is none.

    ``actionable`` is False when leftover processes are the only evidence.
    """
    processes = leftover_processes(leader_pid)
    pending = [dict(row) for row in (pending or ()) if isinstance(row, dict)][:LISTED]
    waiting = reports_waiting(report_text)
    actionable = bool(waiting or pending)
    if processes and actionable:
        processes, _ = wait_for(
            leader_pid, processes, seconds=GRACE_SECONDS if grace is None else grace
        )
    if not (processes or actionable):
        return None
    return {
        "processes": processes,
        "pending_steps": pending,
        "report_waiting": waiting,
        "reported_task_ids": reported_task_ids(report_text),
        "observed_running": bool(processes or pending),
        "actionable": actionable,
    }


def wait_for(leader_pid, processes, *, seconds, stop_file=None, poll=None):
    """Wait up to ``seconds`` for the processes to end.

    Returns ``(remaining, stopped)``; ``stopped`` is True when a controller
    stop request arrived while waiting.
    """
    poll = WAIT_POLL_SECONDS if poll is None else poll
    deadline = time.monotonic() + max(0.0, seconds)
    remaining = still_running(leader_pid, processes)
    while remaining:
        if stop_file and os.path.exists(stop_file):
            return remaining, True
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(poll, left))
        remaining = still_running(leader_pid, remaining)
    return remaining, False


def stop_leftovers(leader_pid):
    """SIGTERM what is left of the worker's process group (best effort)."""
    if os.name == "nt":
        return
    try:
        os.killpg(leader_pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def describe(evidence, remaining=None, waited_seconds=None):
    """Plain-text status of the background work for the continuation prompt."""
    lines = []
    processes = evidence.get("processes") or []
    if processes:
        alive = {row.get("pid") for row in (remaining or [])}
        lines.append("Processes you left running when the turn ended:")
        for row in processes:
            state = "still running" if row.get("pid") in alive else "finished"
            label = f"pid {row['pid']}" if row.get("pid") else "process group"
            lines.append(f"- {label} `{row.get('command') or '?'}`: {state}")
        if waited_seconds is not None:
            lines.append(f"(Continuity waited {round(waited_seconds)} s for them.)")
    steps = evidence.get("pending_steps") or []
    if steps:
        lines.append(
            "Tool steps that were still running when the session ended "
            "(the executor may have stopped them when it exited):"
        )
        for row in steps:
            detail = row.get("summary") or ""
            lines.append(f"- {row.get('tool') or 'tool'} {detail}".rstrip())
    ids = evidence.get("reported_task_ids") or []
    if ids:
        lines.append("Task ids your report said you were waiting on: " + ", ".join(ids))
    return "\n".join(lines)


RESUME_HINT = (
    "Check the results of the background work you started and continue the task; "
    "do not end the turn while a build, test or measurement you started is running."
)


def nonterminal(evidence, *, policy, resumes, continuing, resumable, project_id, task_id):
    """The failure fields for an attempt that ended with background work pending."""
    detail = {**evidence, "resumes": resumes, "policy": policy["mode"]}
    value = {"failure_class": FAILURE_CLASS, "retryable": False, "background_work": detail}
    if continuing:
        return value
    if not evidence["observed_running"]:
        why = "report-only"
        guidance = (
            "The final report says it is waiting on background work, but no running "
            "process or unfinished tool step was observed, so nothing was resumed. "
            "Check whether that work ran, then resume or review the worker."
        )
    else:
        why = (
            "policy"
            if policy["mode"] != "resume"
            else "resumes-exhausted"
            if resumes >= policy["max_resumes"]
            else "no-resumable-session"
            if not resumable
            else "job-timeout"
        )
        guidance = (
            "Background work the worker started was still running when it ended its "
            "turn and was not resumed automatically (" + why + "). Resume the same "
            "session once that work has finished, or review the result."
        )
    detail["stopped_resuming"] = why
    value["guidance"] = guidance
    value["next_actions"] = [
        {
            "kind": "resume-after-background",
            "command": [
                "continuity", "worker", "resume", "--project-id", project_id,
                "--task-id", task_id, "--continuation", RESUME_HINT,
            ],
        }
    ]
    return value
