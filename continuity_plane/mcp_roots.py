"""Client workspace roots (MCP ``roots/list``) as a session's default project.

A stdio MCP server started on another host (``ssh HOST continuity-mcp``) does
not share the client's working directory. When the client declares the
``roots`` capability in ``initialize``, the server asks for the roots after
``notifications/initialized`` and again on ``notifications/roots/list_changed``
(https://modelcontextprotocol.io/specification/2025-06-18/client/roots). The
first ``file://`` root that resolves to a registered project becomes the
default project for tool calls that omit one.

The request is never awaited: the server keeps answering other requests, a
response is matched by id when it arrives, and a client that never answers
only leaves the default unset. A request older than ``RESPONSE_TIMEOUT_SECONDS``
is forgotten, and a response for it is ignored without a reply.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

REQUEST_PREFIX = "continuity-roots-"
RESPONSE_TIMEOUT_SECONDS = 30.0

# The client roots of the running server, read by agent_tools.resolve_scope.
_current: "ClientRoots | None" = None


def default_project_id() -> str | None:
    """The project of the client's first registered root, or None."""
    return _current.project_id() if _current is not None else None


def file_path(uri: object) -> str | None:
    """The absolute local path of a ``file://`` URI, else None."""
    if not isinstance(uri, str):
        return None
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme != "file" or parts.netloc not in {"", "localhost"}:
        return None
    path = unquote(parts.path)
    return path if path.startswith("/") else None


def project_for_uris(uris, data_root=None) -> str | None:
    from .collaboration_registry import resolve_project

    for uri in uris or []:
        path = file_path(uri)
        if path is None:
            continue
        try:
            registration = resolve_project(Path(path), data_root)
        except (OSError, ValueError):
            continue
        if registration:
            return registration["project_id"]
    return None


def is_response(message: dict) -> bool:
    """A JSON-RPC response (to a request this server sent); never answered."""
    return "method" not in message and ("result" in message or "error" in message)


class ClientRoots:
    """Roots state of one MCP session; survives an in-place re-exec."""

    def __init__(self, write, carried: dict | None = None) -> None:
        global _current
        carried = carried if isinstance(carried, dict) else {}
        self.write = write
        self.supported = carried.get("supported") is True
        uris = carried.get("uris")
        self.uris: list[str] | None = (
            [u for u in uris if isinstance(u, str)] if isinstance(uris, list) else None
        )
        counter = carried.get("counter")
        self.counter = counter if isinstance(counter, int) and counter >= 0 else 0
        # Requests sent before a re-exec stay answerable after it.
        self.pending: dict[str, float] = {
            key: time.monotonic()
            for key in carried.get("pending") or []
            if isinstance(key, str) and key.startswith(REQUEST_PREFIX)
        }
        _current = self

    def initialize(self, params: dict) -> None:
        capabilities = params.get("capabilities")
        self.supported = isinstance(capabilities, dict) and isinstance(
            capabilities.get("roots"), dict
        )
        self.uris = None
        self.pending.clear()

    def request(self) -> None:
        """Ask the client for its roots without waiting for the answer."""
        if not self.supported:
            return
        self._expire()
        self.counter += 1
        request_id = f"{REQUEST_PREFIX}{self.counter}"
        self.pending[request_id] = time.monotonic()
        self.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "roots/list"}))

    def notification(self, method: object) -> bool:
        """Handle the notifications that (re)start a roots request."""
        if method in {"notifications/initialized", "notifications/roots/list_changed"}:
            self.request()
            return True
        return False

    def response(self, message: dict) -> None:
        """Consume a response; only the latest live roots request updates state."""
        self._expire()
        request_id = message.get("id")
        if not isinstance(request_id, str) or self.pending.pop(request_id, None) is None:
            return
        if request_id != f"{REQUEST_PREFIX}{self.counter}":
            return  # an older request was superseded by a list_changed
        result = message.get("result")
        roots = result.get("roots") if isinstance(result, dict) else None
        if not isinstance(roots, list):
            self.uris = []  # an error or malformed answer: no client default
            return
        self.uris = [
            r["uri"] for r in roots if isinstance(r, dict) and isinstance(r.get("uri"), str)
        ]

    def project_id(self) -> str | None:
        return project_for_uris(self.uris) if self.uris else None

    def state(self) -> dict:
        return {
            "supported": self.supported,
            "uris": self.uris,
            "counter": self.counter,
            "pending": sorted(self.pending),
        }

    def _expire(self) -> None:
        now = time.monotonic()
        for key, sent in list(self.pending.items()):
            if now - sent > RESPONSE_TIMEOUT_SECONDS:
                del self.pending[key]


__all__ = [
    "ClientRoots",
    "RESPONSE_TIMEOUT_SECONDS",
    "default_project_id",
    "file_path",
    "is_response",
    "project_for_uris",
]
