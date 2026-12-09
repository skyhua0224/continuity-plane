"""Give an MCP server the worker environment its host did not pass on.

Codex starts stdio MCP servers with a filtered environment, so the server for
a dispatched Codex worker had no CONTINUITY_JOB_ID or CONTINUITY_ROLE: it could
not tell it served a worker, controller amendments and board posts were never
delivered, and the worker was treated like a controller. When the server has no
job id, it reads its ancestors' environment (same user, Linux /proc) and adopts
the worker variables of the nearest one that is a dispatched worker, unless the
server was started for another data root (a test, a second installation).
Tokens and anything outside the list below are never copied.
"""

from __future__ import annotations

import os
from pathlib import Path

INHERITED = (
    "CONTINUITY_ROLE",
    "CONTINUITY_RULES_AUDIENCE",
    "CONTINUITY_JOB_ID",
    "CONTINUITY_TASK_ID",
    "CONTINUITY_ASSIGNEE",
    "CONTINUITY_PROJECT_ID",
    "CONTINUITY_DATA_ROOT",
    "CONTINUITY_WORK_ROOT",
    "CONTINUITY_CONTROLLER",
)
MAX_DEPTH = 4


def _environ(pid: int) -> dict[str, str]:
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    found = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep and key.startswith(b"CONTINUITY_"):
            found[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return found


def _parent(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def inherit(environ=None, *, start: int | None = None, max_depth: int = MAX_DEPTH) -> dict[str, str]:
    """Adopt worker variables from the nearest worker ancestor; returns what was set."""
    environ = os.environ if environ is None else environ
    if environ.get("CONTINUITY_JOB_ID") or not Path("/proc").is_dir():
        return {}
    pid = start if start is not None else os.getppid()
    for _ in range(max_depth):
        if not pid or pid <= 1:
            return {}
        try:
            found = _environ(pid)
        except OSError:
            return {}
        if found.get("CONTINUITY_JOB_ID") and found.get("CONTINUITY_ROLE"):
            own_root = environ.get("CONTINUITY_DATA_ROOT")
            if own_root and own_root != found.get("CONTINUITY_DATA_ROOT"):
                # Started for another data root (a test, a second installation):
                # not this worker's server.
                return {}
            adopted = {key: found[key] for key in INHERITED if key in found and key not in environ}
            environ.update(adopted)
            return adopted
        pid = _parent(pid)
    return {}
