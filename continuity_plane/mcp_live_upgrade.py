"""Replace a stdio MCP server with the installed Continuity without ending the session.

A host keeps its MCP server process for the whole session, so an upgrade used
to reach a session only after the host reconnected: the old process answered
one call with an error and exited, and some hosts then showed the server as
failed until a manual reconnect. On POSIX the server now replaces itself in
place (``exec``) with the same interpreter and the installed package. The new
process inherits stdin and stdout, so the host sees one uninterrupted
connection. It receives the session's initialize parameters, its in-memory
session state, the request that triggered the upgrade and any bytes already
read from stdin, then answers that request with the new code and, when the
process was replaced, sends ``notifications/tools/list_changed``.

stdin is read with ``os.read`` into a buffer this module owns, so nothing the
host already sent is lost across the replacement. At most ``MAX_REEXECS``
replacements happen within ``REEXEC_WINDOW_SECONDS``; beyond that, and on
Windows or when the interpreter is gone, the server falls back to answering
with an error and exiting.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from typing import Iterator

RESUME_ENV = "CONTINUITY_MCP_RESUME"
MAX_REEXECS = 3
REEXEC_WINDOW_SECONDS = 60.0


class StdinLines:
    """Newline-delimited messages from a file descriptor, with a visible buffer."""

    def __init__(self, fd: int = 0, buffered: bytes = b"") -> None:
        self.fd = fd
        self.buffer = buffered

    def __iter__(self) -> Iterator[str]:
        while True:
            while b"\n" not in self.buffer:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    if self.buffer:
                        line, self.buffer = self.buffer, b""
                        yield line.decode("utf-8", "replace")
                    return
                self.buffer += chunk
            line, _, self.buffer = self.buffer.partition(b"\n")
            yield line.decode("utf-8", "replace") + "\n"


def stdin_is_fd0() -> bool:
    """True when sys.stdin is the process's real fd 0 (not a test or embedding stand-in)."""
    try:
        return sys.stdin is sys.__stdin__ and sys.stdin.fileno() == 0
    except (AttributeError, ValueError, OSError):
        return False


def lines(resumed: dict | None):
    """The server's input: the owned fd-0 reader, or sys.stdin when it is replaced."""
    if stdin_is_fd0():
        return StdinLines(0, (resumed or {}).get("buffer") or b"")
    return sys.stdin


def resume_state() -> dict | None:
    """The state a replaced process handed over, or None for a fresh start."""
    raw = os.environ.pop(RESUME_ENV, None)
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(state, dict):
        return None
    try:
        state["buffer"] = base64.b64decode(state.get("buffer") or "")
    except (ValueError, TypeError):
        state["buffer"] = b""
    return state


def can_reexec(state: dict | None, reader=None) -> bool:
    if os.name != "posix" or not os.path.exists(sys.executable):
        return False
    if reader is not None and not isinstance(reader, StdinLines):
        return False
    history = [t for t in (state or {}).get("reexecs", []) if time.time() - t < REEXEC_WINDOW_SECONDS]
    return len(history) < MAX_REEXECS


def reexec(
    entry: str,
    *,
    previous: dict | None,
    initialize_params: dict,
    pending: list[str],
    reader: StdinLines,
    session: dict,
) -> None:
    """Replace this process with ``entry`` (``module:function``); returns only on failure."""
    module, _, function = entry.partition(":")
    history = [t for t in (previous or {}).get("reexecs", []) if time.time() - t < REEXEC_WINDOW_SECONDS]
    state = {
        "initialize": initialize_params,
        "pending": pending,
        "buffer": base64.b64encode(reader.buffer).decode("ascii"),
        "session": session,
        "reexecs": history + [time.time()],
    }
    env = {**os.environ, RESUME_ENV: json.dumps(state, ensure_ascii=False)}
    code = f"import sys; from {module} import {function}; sys.exit({function}())"
    try:
        sys.stdout.flush()
        os.execve(sys.executable, [sys.executable, "-P", "-c", code, *sys.argv[1:]], env)
    except OSError:
        return


def list_changed_notification() -> str:
    return json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
