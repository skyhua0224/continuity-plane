"""Read-only live web board for Continuity (stdlib-only HTTP + SSE server).

Serves static assets packaged under ``continuity_plane/web/`` and bounded,
field-whitelisted JSON + Server-Sent Events endpoints backed by ``BoardModel``,
``worker_dispatch.list_jobs``, ``goals``, and the change journal readers.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import hmac
import importlib.resources
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import UTC, datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

from .controller_token import add_controller_token
from .board import BoardModel, FILTERS
from .collaboration_registry import (
    _load,
    _changes_path,
    _ledger_path,
    default_data_root,
    iter_changes,
    latest_change_cursor,
    list_projects,
    project_data_dir,
)
from .controller_lease import _path as controller_lease_path
from . import job_timeline, job_trace
from . import web_server_info
from . import web_service
from .web_action_gateway import (
    ActionGateway,
    ActionGatewayError,
    CSRF_HEADER,
    OWNER_SESSION_COOKIE_NAME,
    consume_pairing_code,
    issue_pairing_code,
    refresh_session,
    revoke_session,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
SESSION_COOKIE_NAME = "continuity_web_token"

MAX_BODY_CHARS = 32_768
MAX_REPORT_CHARS = 65_536
MAX_EXCERPT_CHARS = 1_000
MAX_EVENT_TEXT_CHARS = 2_000
MAX_CARDS_LIMIT = 500
MAX_EVENTS_LIMIT = 500
MAX_JOBS_LIMIT = 200
MAX_TAIL_READ_BYTES = 2 * 1024 * 1024
MAX_TIMELINE_STRING = 600
MAX_TIMELINE_ITEMS = 400
TIMELINE_CACHE_ENTRIES = 32
TIMELINE_RUNNING_TTL_SECONDS = 2.0
DEFAULT_SSE_POLL_SECONDS = 0.4
DEFAULT_SSE_KEEPALIVE_SECONDS = 15.0
DEFAULT_JOBS_CACHE_TTL_SECONDS = 1.0
# How old a job list may be when it is shown while a newer one is built.
JOBS_STALE_SECONDS = 60.0
# Wait at least this many build times between two rebuilds of running jobs.
JOBS_BUILD_DUTY = 5.0
DISPATCH_DAYS = 7
# Smaller answers gain nothing from compression.
GZIP_MIN_BYTES = 4096
CONSOLE_SNAPSHOT_SCHEMA = "context.console-snapshot/v1alpha1"

_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/board/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/console/": ("console/index.html", "text/html; charset=utf-8"),
    "/console/index.html": ("console/index.html", "text/html; charset=utf-8"),
    "/console/static/app.css": ("console/static/app.css", "text/css; charset=utf-8"),
    "/console/static/app.js": ("console/static/app.js", "application/javascript; charset=utf-8"),
}

# The console is the front page. Browsers keep the fragment across a redirect, so
# `/#/projects/...` links from older messages still open the same project or card.
_REDIRECTS = {
    "/": "/console/",
    "/index.html": "/console/",
    "/console": "/console/",
    "/board": "/board/",
}

_CONSOLE_ROOT = Path(__file__).resolve().parent.parent / "web-console" / "dist" / "web"
_DEFAULT_CONSOLE_ROOT = _CONSOLE_ROOT

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "frame-ancestors 'none'; base-uri 'self'",
    ),
)

_EVENT_STRING_FIELDS: frozenset[str] = frozenset(
    {
        "observed_at",
        "event",
        "task_id",
        "actor",
        "assignee",
        "author",
        "sender",
        "recipient",
        "status",
        "previous_status",
        "reason",
        "failure_class",
        "job_id",
        "attempt_id",
        "model",
        "channel",
        "summary",
        "note",
        "text",
        "body",
        "title",
        "topic",
        "kind",
        "post_id",
        "reply_to",
        "message",
        "error_excerpt",
        "pending_job",
        "milestone_id",
        "branch",
        "commit",
    }
)
_EVENT_INT_FIELDS: frozenset[str] = frozenset({"cursor", "exit_code", "amendment"})

_AUTO_RESUME_KEYS: tuple[str, ...] = (
    "reason",
    "resume_at",
    "attempt",
    "wait_seconds",
    "failure_class",
    "started_at",
)

# Keys that never leave the server, whatever a record carries.
_NEVER_SERVED: frozenset[str] = frozenset(
    {"controller_token", "token", "secret", "password", "prompt", "prompt_text"}
)
_ABSOLUTE_PATH = re.compile(r"(?<![\w])(?:/[A-Za-z0-9._-]+)+(?:/[A-Za-z0-9._-]*)?|\b[A-Za-z]:\\(?:[^\\\s]+\\?)+")

_LIVENESS_KEYS: tuple[str, ...] = (
    "runner_pid",
    "runner",
    "worker_pid",
    "worker",
    "last_output_at",
    "idle_seconds",
    "waiting",
)


# ---------------------------------------------------------------------------
# Helpers: bounding, whitelisting, network & token security
# ---------------------------------------------------------------------------


def _bound_str(value: Any, limit: int) -> tuple[str, bool]:
    if value is None:
        return "", False
    text = str(value)
    if len(text) <= limit:
        return text, False
    return text[: max(0, limit - 1)] + "…", True


def _opt_str(value: Any, limit: int = 512) -> str | None:
    if value is None:
        return None
    text, _ = _bound_str(value, limit)
    return text


def _opt_int(value: Any) -> int | None:
    return value if type(value) is int else None


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def is_loopback_host(host: str) -> bool:
    raw = (host or "").strip()
    if not raw:
        return False
    if raw.casefold() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return ip.is_loopback


def parse_allow_cidrs(
    cidrs: Iterable[str] | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in cidrs or ():
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise ValueError(f"invalid --allow-cidr network {text!r}: {exc}") from None
    return tuple(networks)


def _parse_client_ip(
    client_ip: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    raw = (client_ip or "").strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_trusted_client(
    client_ip: str,
    allow_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    ip = _parse_client_ip(client_ip)
    if ip is None:
        return False
    if ip.is_loopback:
        return True
    return any(ip.version == net.version and ip in net for net in allow_networks)


def load_or_create_token(
    data_root: Path | str | None, token_file: Path | str | None = None
) -> tuple[str, Path]:
    """Load an existing token or generate a 0600 token file under data_root."""
    root = Path(data_root) if data_root is not None else default_data_root()
    path = Path(token_file) if token_file is not None else (root / "web" / "token")
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            if os.name != "nt":
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            return existing, path
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        if os.name != "nt":
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        else:
            with tmp.open("w", encoding="utf-8") as stream:
                stream.write(token + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(tmp, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return token, path


def session_cookie_value(token: str) -> str:
    return hmac.new(
        token.encode("utf-8"), b"continuity-web-session-v1", hashlib.sha256
    ).hexdigest()


def format_default_public_url(host: str, port: int) -> str:
    clean = host.strip()
    if ":" in clean and not clean.startswith("["):
        return f"http://[{clean}]:{port}"
    return f"http://{clean}:{port}"


def _sanitize_goal(goal: Any) -> dict[str, Any] | None:
    if not isinstance(goal, dict):
        return None
    criteria = goal.get("success_criteria")
    safe_criteria = (
        [_bound_str(item, 512)[0] for item in criteria[:32]]
        if isinstance(criteria, list)
        else []
    )
    return {
        "title": _opt_str(goal.get("title"), 512) or "",
        "description": _opt_str(goal.get("description"), 4096) or "",
        "success_criteria": safe_criteria,
        "status": _opt_str(goal.get("status"), 64) or "active",
        "updated_at": _opt_str(goal.get("updated_at"), 64),
        "updated_by": _opt_str(goal.get("updated_by"), 128),
    }


def _dependency_ids(task: dict[str, Any]) -> list[str]:
    raw = task.get("dependencies")
    return [_bound_str(item, 128)[0] for item in raw[:64]] if isinstance(raw, list) else []


def _sanitize_milestone(item: dict[str, Any]) -> dict[str, Any]:
    raw_counts = item.get("counts") if isinstance(item.get("counts"), dict) else {}
    counts = {
        "done": _opt_int(raw_counts.get("done")) or 0,
        "in_progress": _opt_int(raw_counts.get("in_progress")) or 0,
        "queued": _opt_int(raw_counts.get("queued")) or 0,
        "closed": _opt_int(raw_counts.get("closed")) or 0,
    }
    total = _opt_int(item.get("total"))
    if total is None:
        total = counts["done"] + counts["in_progress"] + counts["queued"]
    return {
        "milestone_id": _opt_str(item.get("milestone_id"), 128) or "",
        "title": _opt_str(item.get("title"), 512) or "",
        "description": _opt_str(item.get("description"), 2048) or "",
        "order": _opt_int(item.get("order")) or 0,
        "status": _opt_str(item.get("status"), 64) or "planned",
        "target_date": _opt_str(item.get("target_date"), 64),
        "counts": counts,
        "total": total,
    }


def _sanitize_liveness(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in _LIVENESS_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key in {"runner_pid", "worker_pid", "idle_seconds"}:
            out[key] = _opt_int(val)
        else:
            out[key] = _opt_str(val, 128)
    return out


def _sanitize_auto_resume(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in _AUTO_RESUME_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key == "attempt":
            out[key] = _opt_int(val)
        elif key == "wait_seconds":
            out[key] = (
                round(float(val), 1)
                if isinstance(val, (int, float)) and not isinstance(val, bool)
                else None
            )
        else:
            out[key] = _opt_str(val, 256)
    return out or None


def _bound_tree(value: Any, depth: int = 0) -> Any:
    """A JSON value with strings and lists bounded and secret-named keys dropped."""
    if depth > 8:
        return None
    if isinstance(value, str):
        bounded = _bound_str(value, MAX_TIMELINE_STRING)[0]
        return _ABSOLUTE_PATH.sub("[local-path]", bounded)
    if isinstance(value, list):
        return [_bound_tree(item, depth + 1) for item in value[:MAX_TIMELINE_ITEMS]]
    if isinstance(value, dict):
        return {
            str(key)[:96]: _bound_tree(item, depth + 1)
            for key, item in value.items()
            if str(key).casefold() not in {name.casefold() for name in _NEVER_SERVED}
        }
    return value


def _sanitize_job(
    item: dict[str, Any],
    *,
    card_title: str | None = None,
    live_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    usage = job_timeline.compact_usage(item.get("usage")) or live_usage
    return {
        "job_id": _opt_str(item.get("job_id"), 128),
        "task_id": _opt_str(item.get("task_id"), 128),
        "title": _opt_str(card_title, 512) if card_title else None,
        "status": _opt_str(item.get("status"), 64) or "unknown",
        "model": _opt_str(item.get("model"), 128),
        "channel": _opt_str(item.get("channel"), 128),
        "assignee": _opt_str(item.get("assignee"), 128),
        "exit_code": _opt_int(item.get("exit_code")),
        "reason": _opt_str(item.get("reason"), 256),
        "failure_class": _opt_str(item.get("failure_class"), 128),
        "error_excerpt": _opt_str(item.get("error_excerpt"), MAX_EXCERPT_CHARS),
        "auto_resume_waiting": _sanitize_auto_resume(item.get("auto_resume_waiting")),
        "liveness": _sanitize_liveness(item.get("liveness")),
        "dispatched_at": _opt_str(item.get("dispatched_at"), 64),
        "finished_at": _opt_str(item.get("finished_at"), 64),
        "usage": _bound_tree(usage),
        "behaviour": _bound_tree(job_timeline.compact_behaviour(item.get("behaviour"))),
    }


def _usage_signature(usage: Any) -> tuple[Any, ...] | None:
    if not isinstance(usage, dict):
        return None
    return (
        usage.get("total_tokens"),
        usage.get("turns"),
        usage.get("tool_calls"),
        usage.get("tool_calls_failed"),
    )


def _sanitize_event(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _EVENT_INT_FIELDS:
        if key in row and type(row[key]) is int:
            out[key] = row[key]
    for key in _EVENT_STRING_FIELDS:
        if key not in row or row[key] is None:
            continue
        limit = (
            MAX_EVENT_TEXT_CHARS
            if key in {"summary", "note", "text", "body", "message", "error_excerpt"}
            else 256
        )
        out[key] = _opt_str(row[key], limit)
    out.setdefault("cursor", 0)
    out.setdefault("event", "unknown")
    return out


def _sanitize_amendment(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "n": _opt_int(item.get("n")),
        "text": _opt_str(item.get("text"), 2000) or "",
        "actor": _opt_str(item.get("actor"), 128),
        "at": _opt_str(item.get("at"), 64),
        "delivered_to_job": _opt_str(item.get("delivered_to_job"), 128),
        "delivered_at": _opt_str(item.get("delivered_at"), 64),
    }


_MAX_FINDINGS_RENDERED = 64
_MAX_FINDING_SUMMARY_CHARS = 512
_MAX_FINDING_PATH_CHARS = 256


def _sanitize_review(review: Any) -> dict[str, Any] | None:
    if not isinstance(review, dict):
        return None
    out: dict[str, Any] = {}
    for key in (
        "status",
        "state",
        "verdict",
        "reviewer",
        "commit",
        "current_commit",
        "reviewed_commit",
        "subject_commit",
        "subject_task",
        "review_task_id",
        "stale",
        "summary",
        "updated_at",
        "at",
    ):
        if key not in review:
            continue
        val = review[key]
        if isinstance(val, bool):
            out[key] = val
        elif val is not None:
            out[key] = _opt_str(val, 512)
    findings_raw = review.get("findings")
    if isinstance(findings_raw, list):
        findings: list[dict[str, Any]] = []
        for entry in findings_raw[:_MAX_FINDINGS_RENDERED]:
            if not isinstance(entry, dict):
                continue
            item: dict[str, Any] = {
                "severity": _opt_str(entry.get("severity"), 64) or "",
                "file": _opt_str(entry.get("file"), _MAX_FINDING_PATH_CHARS) or "",
                "summary": _opt_str(entry.get("summary"), _MAX_FINDING_SUMMARY_CHARS) or "",
            }
            if type(entry.get("line")) is int and entry["line"] >= 1:
                item["line"] = entry["line"]
            findings.append(item)
        out["findings"] = findings
    not_verified_raw = review.get("not_verified")
    if isinstance(not_verified_raw, list):
        out["not_verified"] = [
            _opt_str(entry, _MAX_FINDING_PATH_CHARS) or ""
            for entry in not_verified_raw[:_MAX_FINDINGS_RENDERED]
            if isinstance(entry, str) and entry.strip()
        ]
    return out or None


MAX_WRITING_WARNING_TEXT = 512
MAX_WRITING_MATCH_TEXT = 128


def _sanitize_writing_warnings(details: Any) -> list[dict[str, Any]]:
    if not isinstance(details, dict):
        return []
    raw = details.get("writing_warnings")
    if not isinstance(raw, list):
        report = details.get("report")
        raw = report.get("writing_warnings") if isinstance(report, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:32]:
        if not isinstance(item, dict):
            continue
        code = _opt_str(item.get("code"), 64)
        suggestion = _opt_str(item.get("suggestion"), MAX_WRITING_WARNING_TEXT)
        if not code or not suggestion:
            continue
        entry: dict[str, Any] = {
            "code": code,
            "location": _opt_str(item.get("location"), 64) or "document",
            "suggestion": suggestion,
        }
        match = _opt_str(item.get("match"), MAX_WRITING_MATCH_TEXT)
        if match:
            entry["match"] = match
        out.append(entry)
    return out


def _sanitize_close(close: Any) -> dict[str, Any] | None:
    if not isinstance(close, dict):
        return None
    return {
        "kind": _opt_str(close.get("kind"), 64),
        "reason": _opt_str(close.get("reason"), 1024),
        "actor": _opt_str(close.get("actor"), 128),
        "at": _opt_str(close.get("at"), 64),
    }


def _event_matches(
    event: dict[str, Any],
    *,
    kind: str | None = None,
    task_id: str | None = None,
    model: str | None = None,
) -> bool:
    if kind:
        needle = kind.strip().casefold()
        ev_name = str(event.get("event") or "").casefold()
        if needle.endswith("*"):
            if not ev_name.startswith(needle[:-1]):
                return False
        elif ev_name != needle and needle not in ev_name:
            return False
    if task_id:
        needle = task_id.strip().casefold()
        if needle not in str(event.get("task_id") or "").casefold():
            return False
    if model:
        needle = model.strip().casefold()
        hay = f"{event.get('model') or ''} {event.get('actor') or ''} {event.get('assignee') or ''} {event.get('author') or ''}".casefold()
        if needle not in hay:
            return False
    return True


# ---------------------------------------------------------------------------
# Mtime-cached read-only data store
# ---------------------------------------------------------------------------


class WebBoardStore:
    """Thread-safe mtime-cached read-only view over a Continuity data root."""

    def __init__(
        self,
        data_root: Path | str | None = None,
        *,
        jobs_cache_ttl: float = DEFAULT_JOBS_CACHE_TTL_SECONDS,
    ) -> None:
        self.data_root = Path(data_root) if data_root is not None else default_data_root()
        self.jobs_cache_ttl = max(0.0, float(jobs_cache_ttl))
        self._lock = threading.Lock()
        self._projects_cache: tuple[Any, list[str]] | None = None
        self._project_summaries_cache: tuple[Any, dict[str, Any]] | None = None
        self._project_cache: dict[str, tuple[Any, dict[str, Any]]] = {}
        self._jobs_cache: dict[str, tuple[Any, float, list[dict[str, Any]]]] = {}
        self._events_tail_cache: dict[
            str, tuple[Any, list[dict[str, Any]], int]
        ] = {}
        self._timeline_cache: dict[tuple[str, str], tuple[Any, float, dict[str, Any]]] = {}
        self._live_usage = job_timeline.LiveUsage()
        self._jobs_refreshing: set[str] = set()
        self._dispatch_times_cache: dict[str, tuple[Any, list[tuple[float, str]]]] = {}
        self._jobs_build_seconds: dict[str, float] = {}

    def _registered_project_ids(self) -> list[str]:
        projects_dir = self.data_root / "projects"
        dir_sig = _file_sig(projects_dir)
        entries_sig: list[tuple[str, tuple[int, int] | None]] = []
        if projects_dir.is_dir():
            for path in sorted(projects_dir.glob("*/project.json")):
                entries_sig.append((path.parent.name, _file_sig(path)))
        sig = (dir_sig, tuple(entries_sig))
        with self._lock:
            if self._projects_cache is not None and self._projects_cache[0] == sig:
                return list(self._projects_cache[1])
        try:
            projects = list_projects(self.data_root)
            ids = sorted(
                str(p["project_id"]) for p in projects if isinstance(p.get("project_id"), str)
            )
        except Exception:
            ids = [name for name, _ in entries_sig]
        with self._lock:
            self._projects_cache = (sig, ids)
        return list(ids)

    def has_project(self, project_id: str) -> bool:
        return project_id in self._registered_project_ids()

    def _project_snapshot(self, project_id: str) -> dict[str, Any]:
        ledger_path = _ledger_path(self.data_root, project_id)
        goals_path = project_data_dir(self.data_root, project_id) / "goals.json"
        project_path = project_data_dir(self.data_root, project_id) / "project.json"
        registration = json.loads(project_path.read_text(encoding="utf-8")) if project_path.is_file() else {}
        control_root_value = registration.get("control_root")
        control_root = Path(str(control_root_value)) if control_root_value else None
        todo_path = None
        if control_root is not None:
            from .intent_todo import queue_path

            todo_path = queue_path(control_root, self.data_root)
        questions_path = project_data_dir(self.data_root, project_id) / "owner-questions.json"
        sig = (_file_sig(ledger_path), _file_sig(goals_path), _file_sig(todo_path) if todo_path else None, _file_sig(questions_path))
        with self._lock:
            cached = self._project_cache.get(project_id)
            if cached is not None and cached[0] == sig:
                return cached[1]

        model = BoardModel(self.data_root)
        model.load(project_id)
        tasks = list(model.ledger.get("tasks") or [])
        task_details = model.ledger.get("task_details") or {}
        archived = model.ledger.get("archived_tasks") or {}
        counts = model.counts()
        by_status: dict[str, int] = {}
        tasks_by_id: dict[str, dict[str, Any]] = {}
        card_rows: list[dict[str, Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            tid = str(task.get("task_id") or "")
            if not tid:
                continue
            status = str(task.get("status") or "unknown")
            by_status[status] = by_status.get(status, 0) + 1
            tasks_by_id[tid] = task
            details = task_details.get(tid) or {}
            writing_warnings = _sanitize_writing_warnings(details)
            verdict_val = None
            verdict_obj = details.get("verdict")
            if isinstance(verdict_obj, dict) and verdict_obj.get("verdict"):
                verdict_val = _opt_str(verdict_obj.get("verdict"), 32)
            elif details.get("reviews"):
                latest = details["reviews"][-1]
                if isinstance(latest, dict) and latest.get("verdict"):
                    verdict_val = _opt_str(latest.get("verdict"), 32)
            card_rows.append(
                {
                    "task_id": tid,
                    "title": _opt_str(task.get("title"), 512) or "",
                    "status": status,
                    "assignee": _opt_str(task.get("assignee"), 128) or "",
                    "priority": _opt_str(task.get("priority"), 32) or "",
                    "mode": _opt_str(task.get("mode"), 32) or "",
                    "milestone_id": _opt_str(details.get("milestone_id"), 128) or "",
                    "verdict": verdict_val,
                    "branch": _opt_str(task.get("branch"), 256),
                    "writing_warning_count": len(writing_warnings),
                    "blocked_reason": _opt_str(task.get("blocked_reason"), 512),
                    "created_at": _opt_str(task.get("created_at"), 64),
                    "updated_at": _opt_str(task.get("updated_at"), 64) or "",
                    "dependencies": _dependency_ids(task),
                }
            )
        card_rows.sort(key=lambda r: (r["updated_at"], r["task_id"]), reverse=True)
        milestones = [_sanitize_milestone(m) for m in model.milestone_progress()]
        goal = _sanitize_goal(model.goals.get("goal"))
        from .intent_todo import load_queue
        from .owner_questions import list_questions

        todo = load_queue(control_root, self.data_root) if control_root is not None else None
        todo_items = [
            {key: item.get(key) for key in ("item_id", "title", "status", "task_id", "order", "result")}
            | {"read_only": bool((todo or {}).get("card_projection"))}
            for item in ((todo or {}).get("items") or [])
            if isinstance(item, dict)
        ]
        try:
            questions = list_questions(self.data_root, project_id=project_id, status="open")
        except Exception:
            questions = []
        snapshot = {
            "ledger": model.ledger,
            "tasks_by_id": tasks_by_id,
            "task_details": task_details,
            "archived_tasks": archived if isinstance(archived, dict) else {},
            "card_rows": card_rows,
            "counts": {**counts, "by_status": by_status},
            "goal": goal,
            "milestones": milestones,
            "todo": {"items": todo_items, "count": len(todo_items)},
            "questions": questions,
            "open_question_count": len(questions),
            "updated_at": _opt_str(model.ledger.get("updated_at"), 64),
        }
        with self._lock:
            self._project_cache[project_id] = (sig, snapshot)
        return snapshot

    def _jobs_sig(self, project_id: str) -> tuple[Any, Any]:
        proj_dir = project_data_dir(self.data_root, project_id)
        return (
            _file_sig(proj_dir / "worker-jobs.json"),
            _file_sig(proj_dir / "worker-job-history.json"),
        )

    def _jobs_for_project_cached(self, project_id: str) -> list[dict[str, Any]]:
        """Jobs for a project, answered from the last build while a newer one runs.

        Reading the output of many running jobs takes seconds on a busy project.
        A page must not wait for it: a recent build is returned at once and
        refreshed in the background, and the event stream announces the change.
        """
        jobs_sig = self._jobs_sig(project_id)
        if self.jobs_cache_ttl == 0:
            return self._build_jobs(project_id)[1]
        with self._lock:
            cached = self._jobs_cache.get(project_id)
            cost = self._jobs_build_seconds.get(project_id, 0.0)
        if cached is None or time.monotonic() - cached[1] > JOBS_STALE_SECONDS:
            items = self._build_jobs(project_id, live_usage=False)[1]
            if any(item.get("status") in {"running", "dispatched"} for item in items):
                self._refresh_jobs_in_background(project_id)
            return items
        age = time.monotonic() - cached[1]
        if cached[0] == jobs_sig:
            running = any(
                item.get("status") in {"running", "dispatched"} for item in cached[2]
            )
            # Keep one open page from spending a whole core on rebuilds.
            if not running or age < max(self.jobs_cache_ttl, JOBS_BUILD_DUTY * cost):
                return cached[2]
        self._refresh_jobs_in_background(project_id)
        return cached[2]

    def _refresh_jobs_in_background(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._jobs_refreshing:
                return
            self._jobs_refreshing.add(project_id)

        def run() -> None:
            try:
                self._build_jobs(project_id)
            finally:
                with self._lock:
                    self._jobs_refreshing.discard(project_id)

        threading.Thread(target=run, name="web-jobs-refresh", daemon=True).start()

    def _build_jobs(
        self, project_id: str, *, live_usage: bool = True
    ) -> tuple[Any, list[dict[str, Any]]]:
        from .worker_dispatch import list_jobs as _list_jobs

        started = time.monotonic()
        snapshot = self._project_snapshot(project_id)
        tasks_by_id = snapshot["tasks_by_id"]
        try:
            raw = _list_jobs(
                self.data_root, project_id=project_id, max_results=MAX_JOBS_LIMIT
            )
            raw_items = raw.get("items") or []
        except Exception:
            raw_items = []
        sanitized = [
            _sanitize_job(
                item,
                card_title=(tasks_by_id.get(item.get("task_id") or "") or {}).get(
                    "title"
                ),
                live_usage=(
                    self._live_usage_for(project_id, item) if live_usage else None
                ),
            )
            for item in raw_items
            if isinstance(item, dict)
        ]
        # Re-stat after list_jobs in case reap updated files.
        jobs_sig = self._jobs_sig(project_id)
        finished = time.monotonic()
        with self._lock:
            self._jobs_cache[project_id] = (jobs_sig, finished, sanitized)
            if live_usage:
                self._jobs_build_seconds[project_id] = finished - started
        return jobs_sig, sanitized

    def warm(self) -> None:
        """Fill the caches once so the first visitor does not pay for it."""
        try:
            self.list_projects_summary()
        except Exception:
            return
        # Reading every project leaves a lot of freed memory with the process.
        from .json_stream import trim_process_memory

        trim_process_memory()

    def _job_dir(self, project_id: str, job_id: str) -> Path | None:
        if not isinstance(job_id, str) or not job_timeline.JOB_ID.fullmatch(job_id):
            return None
        return project_data_dir(self.data_root, project_id) / "worker-jobs" / job_id

    def _live_usage_for(
        self, project_id: str, item: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Usage read so far from a running job's output; None for any other job."""
        if item.get("status") not in {"running", "dispatched"} or isinstance(
            item.get("usage"), dict
        ):
            return None
        job_dir = self._job_dir(project_id, str(item.get("job_id") or ""))
        if job_dir is None:
            return None
        try:
            return self._live_usage.usage(job_dir)
        except Exception:
            return None

    def get_job_timeline(self, project_id: str, job_id: str) -> dict[str, Any] | None:
        """One job's bounded step timeline (job_timeline), cached while unchanged."""
        if not self.has_project(project_id):
            return None
        job_dir = self._job_dir(project_id, job_id)
        if job_dir is None or not job_dir.is_dir():
            return None
        key = (project_id, job_id)
        sig = (
            _file_sig(job_dir / "job.json"),
            _file_sig(job_dir / "result.json"),
            tuple(_file_sig(path) for path in job_trace.output_files(job_dir)),
            _file_sig(_changes_path(self.data_root, project_id)),
        )
        now = time.monotonic()
        with self._lock:
            cached = self._timeline_cache.get(key)
        if cached is not None and cached[0] == sig:
            payload = cached[2]
            if not payload["job"]["running"] or now - cached[1] < TIMELINE_RUNNING_TTL_SECONDS:
                return payload
        try:
            built = job_timeline.timeline(self.data_root, project_id, job_id)
        except Exception:
            return None
        if built is None:
            return None
        payload = _bound_tree(built)
        with self._lock:
            self._timeline_cache[key] = (sig, time.monotonic(), payload)
            while len(self._timeline_cache) > TIMELINE_CACHE_ENTRIES:
                self._timeline_cache.pop(next(iter(self._timeline_cache)))
        return payload

    def list_projects_summary(self) -> dict[str, Any]:
        project_ids = self._registered_project_ids()
        def signature() -> tuple[Any, ...]:
            return tuple(
                (
                    pid,
                    _file_sig(_ledger_path(self.data_root, pid)),
                    _file_sig(project_data_dir(self.data_root, pid) / "goals.json"),
                    _file_sig(project_data_dir(self.data_root, pid) / "worker-jobs.json"),
                    _file_sig(project_data_dir(self.data_root, pid) / "worker-job-history.json"),
                )
                for pid in project_ids
            )

        sig = signature()
        with self._lock:
            cached = self._project_summaries_cache
            if cached is not None and cached[0] == sig:
                return {"projects": [dict(item) for item in cached[1]["projects"]]}
        items: list[dict[str, Any]] = []
        for pid in project_ids:
            try:
                snap = self._project_snapshot(pid)
            except Exception:
                continue
            jobs = self._jobs_for_project_cached(pid)
            running_jobs = sum(
                1 for j in jobs if j.get("status") in {"running", "dispatched"}
            )
            counts = snap["counts"]
            items.append(
                {
                    "project_id": pid,
                    "open_count": counts.get("open", 0),
                    "running_count": running_jobs,
                    "review_count": counts.get("review", 0),
                    "queued_count": counts.get("queued", 0),
                    "blocked_count": counts.get("blocked", 0),
                    "total_count": counts.get("all", 0),
                    "archived_count": counts.get("archived", 0),
                    "goal_title": (snap["goal"] or {}).get("title"),
                    "updated_at": snap.get("updated_at"),
                }
            )
        result = {"projects": items}
        with self._lock:
            self._project_summaries_cache = (signature(), result)
        return result

    def get_project_overview(self, project_id: str) -> dict[str, Any] | None:
        if not self.has_project(project_id):
            return None
        snap = self._project_snapshot(project_id)
        jobs = self._jobs_for_project_cached(project_id)
        running_jobs = sum(
            1 for j in jobs if j.get("status") in {"running", "dispatched"}
        )
        return {
            "project_id": project_id,
            "goal": snap["goal"],
            "milestones": snap["milestones"],
            "counts": snap["counts"],
            "lane_counts": self._lane_counts(snap["counts"].get("by_status") or {}),
            "completion": self._completion_counts(snap["counts"].get("by_status") or {}),
            "running_jobs": running_jobs,
            "todo": snap["todo"],
            "questions": snap["questions"],
            "open_question_count": snap["open_question_count"],
            "dispatch_daily": self._dispatch_daily(project_id),
            "high_water_cursor": latest_change_cursor(
                self.data_root, project_id=project_id
            ),
            "updated_at": snap.get("updated_at"),
        }

    def _dispatch_daily(
        self, project_id: str, *, now: float | None = None
    ) -> dict[str, list[int]]:
        """Dispatches per 24-hour window, oldest first, over the whole job history.

        The job page is capped, so a count made from it is wrong on a busy
        project. Keys are ``all`` and each model.
        """
        sig = self._jobs_sig(project_id)
        with self._lock:
            cached = self._dispatch_times_cache.get(project_id)
        if cached is None or cached[0] != sig:
            from .worker_dispatch import _job_items

            rows: list[tuple[float, str]] = []
            try:
                items = _job_items(self.data_root, project_id)
            except ValueError:
                items = []
            for item in items:
                try:
                    at = datetime.fromisoformat(
                        str(item.get("dispatched_at") or item.get("started_at"))
                    )
                except ValueError:
                    continue
                if at.tzinfo is None:
                    at = at.replace(tzinfo=UTC)
                rows.append((at.timestamp(), str(item.get("model") or "")[:128]))
            cached = (sig, rows)
            with self._lock:
                self._dispatch_times_cache[project_id] = cached
        current = time.time() if now is None else now
        daily: dict[str, list[int]] = {"all": [0] * DISPATCH_DAYS}
        for at, model in cached[1]:
            age = int((current - at) // 86_400)
            if not 0 <= age < DISPATCH_DAYS:
                continue
            for key in ("all", model):
                if key:
                    daily.setdefault(key, [0] * DISPATCH_DAYS)[-1 - age] += 1
        return daily

    @staticmethod
    def _lane_counts(by_status: dict[str, int]) -> dict[str, int]:
        return {
            "queued": int(by_status.get("queued", 0)),
            "working": int(by_status.get("active", 0)) + int(by_status.get("dispatched", 0)),
            "blocked": int(by_status.get("blocked", 0)),
            "review": int(by_status.get("ready-for-review", 0)),
            "done": int(by_status.get("completed", 0)) + int(by_status.get("merged", 0)),
        }

    @staticmethod
    def _completion_counts(by_status: dict[str, int]) -> dict[str, int | None]:
        done = int(by_status.get("completed", 0)) + int(by_status.get("merged", 0))
        total = sum(
            int(count)
            for status, count in by_status.items()
            if status not in {"archived", "rejected", "superseded"}
        )
        return {"done": done, "total": total, "percent": round(done * 100 / total) if total else None}

    def get_project_jobs(
        self,
        project_id: str,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        if not self.has_project(project_id):
            return None
        bounded_limit = max(1, min(int(limit), MAX_JOBS_LIMIT))
        bounded_offset = max(0, int(offset))
        jobs = self._jobs_for_project_cached(project_id)
        if status:
            want = status.strip().casefold()
            if want == "active":
                filtered = [
                    j for j in jobs if j.get("status") in {"running", "dispatched"}
                ]
            else:
                filtered = [
                    j for j in jobs if str(j.get("status") or "").casefold() == want
                ]
        else:
            filtered = list(jobs)
        # Running/dispatched first, then newest.
        filtered.sort(
            key=lambda j: (
                1 if j.get("status") in {"running", "dispatched"} else 0,
                j.get("finished_at") or j.get("dispatched_at") or "",
                j.get("job_id") or "",
            ),
            reverse=True,
        )
        return {
            "project_id": project_id,
            "items": filtered[bounded_offset : bounded_offset + bounded_limit],
            "total": len(filtered),
            "limit": bounded_limit,
            "offset": bounded_offset,
            "truncated": (bounded_offset + bounded_limit) < len(filtered),
        }

    def get_project_cards(
        self,
        project_id: str,
        *,
        status: str = "",
        query: str = "",
        milestone: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        if not self.has_project(project_id):
            return None
        snap = self._project_snapshot(project_id)
        bounded_limit = max(1, min(int(limit), MAX_CARDS_LIMIT))
        bounded_offset = max(0, int(offset))
        status_clean = (status or "").strip().casefold()
        statuses: frozenset[str] | set[str] | None
        if not status_clean or status_clean == "all":
            statuses = None
        elif status_clean in FILTERS:
            statuses = FILTERS[status_clean]
        else:
            statuses = {status_clean}
        needle = (query or "").strip().casefold()
        ms = (milestone or "").strip()

        matched: list[dict[str, Any]] = []
        for row in snap["card_rows"]:
            if statuses is not None and row["status"].casefold() not in statuses:
                continue
            if ms and row["milestone_id"] != ms:
                continue
            if needle:
                hay = f"{row['task_id']} {row['title']} {row['assignee']}".casefold()
                if needle not in hay:
                    continue
            matched.append(row)

        total = len(matched)
        matched.sort(key=lambda row: row["updated_at"], reverse=True)
        matched.sort(
            key=lambda row: 1 if row["status"] in {"completed", "merged"} else 2 if row["status"] in {"rejected", "superseded"} else 0
        )
        page = matched[bounded_offset : bounded_offset + bounded_limit]
        return {
            "project_id": project_id,
            "items": page,
            "total": total,
            "limit": bounded_limit,
            "offset": bounded_offset,
            "truncated": (bounded_offset + len(page)) < total,
        }

    def get_card_detail(
        self, project_id: str, task_id: str
    ) -> dict[str, Any] | None:
        if not self.has_project(project_id):
            return None
        snap = self._project_snapshot(project_id)
        task = snap["tasks_by_id"].get(task_id)
        archived = False
        if task is None:
            archived_entry = snap["archived_tasks"].get(task_id)
            if isinstance(archived_entry, dict):
                task = archived_entry
                archived = True
            else:
                return None
        details = snap["task_details"].get(task_id) or {}
        if not isinstance(details, dict):
            details = {}

        from .review_binding import review_state
        from .verification_gate import completion_gaps, stamp

        body_raw = details.get("body") or ""
        body_text, body_truncated = _bound_str(body_raw, MAX_BODY_CHARS)

        report_obj = details.get("report")
        report_raw = (
            report_obj.get("text")
            if isinstance(report_obj, dict)
            else (report_obj if isinstance(report_obj, str) else "")
        ) or ""
        report_text, report_truncated = _bound_str(report_raw, MAX_REPORT_CHARS)
        report_headings = [
            _bound_str(line, 200)[0]
            for line in str(report_raw).splitlines()
            if line.lstrip().startswith("#")
        ][:24]

        try:
            ver_stamp = _opt_str((stamp(task, details) or {}).get("summary"), 512)
        except Exception:
            ver_stamp = None
        try:
            raw_gaps = completion_gaps(task, details) or []
            gaps = [_bound_str(g, 512)[0] for g in raw_gaps[:32]]
        except Exception:
            gaps = []
        try:
            review = _sanitize_review(
                review_state(self.data_root, project_id, task, details)
            )
        except Exception:
            review = None

        raw_amendments = details.get("amendments") or []
        amendments = [
            item
            for item in (
                _sanitize_amendment(a)
                for a in (raw_amendments if isinstance(raw_amendments, list) else [])[:32]
            )
            if item is not None
        ]

        deps = _dependency_ids(task)

        # Worktree from task or execution binding (read-only metadata).
        worktree = _opt_str(task.get("worktree"), 512)
        if not worktree:
            binding = (snap["ledger"].get("execution_bindings") or {}).get(task_id) or {}
            if isinstance(binding, dict):
                worktree = _opt_str(binding.get("worktree"), 512)

        card_jobs = [
            j
            for j in self._jobs_for_project_cached(project_id)
            if j.get("task_id") == task_id
        ][:10]

        check_changes_raw = details.get("check_changes") or []
        changed_checks: list[str] = []
        if isinstance(check_changes_raw, list) and check_changes_raw:
            last_cc = check_changes_raw[-1]
            if isinstance(last_cc, dict) and isinstance(last_cc.get("files"), list):
                for entry in last_cc["files"][:20]:
                    if isinstance(entry, dict) and entry.get("path"):
                        changed_checks.append(_bound_str(entry["path"], 256)[0])
                    elif isinstance(entry, str):
                        changed_checks.append(_bound_str(entry, 256)[0])

        return {
            "project_id": project_id,
            "task_id": task_id,
            "archived": archived,
            "title": _opt_str(task.get("title"), 512) or "",
            "body": body_text,
            "body_truncated": body_truncated,
            "status": _opt_str(task.get("status"), 64) or "unknown",
            "assignee": _opt_str(task.get("assignee"), 128),
            "priority": _opt_str(task.get("priority"), 32),
            "mode": _opt_str(task.get("mode"), 32),
            "milestone_id": _opt_str(details.get("milestone_id"), 128),
            "dependencies": deps,
            "branch": _opt_str(task.get("branch"), 256),
            # Worktree paths are host-local and can disclose private checkout
            # locations; the API deliberately does not expose them.
            "commit": _opt_str(task.get("commit"), 128),
            "landed_commit": _opt_str(task.get("landed_commit"), 128),
            "released_in": _opt_str(task.get("released_in"), 128),
            "created_at": _opt_str(task.get("created_at"), 64),
            "updated_at": _opt_str(task.get("updated_at"), 64),
            "verification": {
                "stamp": ver_stamp,
                "gaps": gaps,
                "changed_checks": changed_checks,
            },
            "review": review,
            "amendments": amendments,
            "writing_warnings": _sanitize_writing_warnings(details),
            "report_text": report_text,
            "report_truncated": report_truncated,
            "report_headings": report_headings,
            "close": _sanitize_close(details.get("close")),
            "jobs": card_jobs,
        }

    def _read_tail_events(
        self, project_id: str
    ) -> tuple[list[dict[str, Any]], int]:
        path = _changes_path(self.data_root, project_id)
        sig = _file_sig(path)
        with self._lock:
            cached = self._events_tail_cache.get(project_id)
            if cached is not None and cached[0] == sig:
                return cached[1], cached[2]
        if sig is None:
            with self._lock:
                self._events_tail_cache[project_id] = (None, [], 0)
            return [], 0
        rows: list[dict[str, Any]] = []
        high_water = 0
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                start = max(0, size - MAX_TAIL_READ_BYTES)
                stream.seek(start)
                if start > 0:
                    stream.readline()  # discard partial first line
                for raw_line in stream:
                    try:
                        parsed = json.loads(raw_line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(parsed, dict) and type(parsed.get("cursor")) is int:
                        sanitized = _sanitize_event(parsed)
                        rows.append(sanitized)
                        if sanitized["cursor"] > high_water:
                            high_water = sanitized["cursor"]
        except OSError:
            return [], 0
        rows.sort(key=lambda r: r["cursor"])
        with self._lock:
            self._events_tail_cache[project_id] = (sig, rows, high_water)
        return rows, high_water

    def get_project_events(
        self,
        project_id: str,
        *,
        since: int | None = None,
        limit: int = 100,
        kind: str | None = None,
        task_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.has_project(project_id):
            return None
        bounded_limit = max(1, min(int(limit), MAX_EVENTS_LIMIT))
        if since is None:
            tail_rows, high_water = self._read_tail_events(project_id)
            if kind or task_id or model:
                filtered = [
                    r
                    for r in tail_rows
                    if _event_matches(r, kind=kind, task_id=task_id, model=model)
                ]
            else:
                filtered = tail_rows
            selected = filtered[-bounded_limit:]
            return {
                "project_id": project_id,
                "since": None,
                "next_cursor": high_water,
                "high_water_cursor": high_water,
                "events": selected,
                "truncated": len(filtered) > len(selected),
            }

        since_int = max(0, int(since))
        selected = []
        truncated = False
        last_scanned_cursor = since_int
        # An open page asks for the newest events several times a second. Serve
        # those from the cached tail instead of scanning the whole journal.
        tail_rows, tail_high = self._read_tail_events(project_id)
        if tail_rows and tail_rows[0]["cursor"] <= since_int + 1 <= tail_high + 1:
            source = (row for row in tail_rows if row["cursor"] > since_int)
        else:
            source = (
                _sanitize_event(row)
                for row in iter_changes(
                    self.data_root, project_id=project_id, since=since_int
                )
            )
        for sanitized in source:
            cursor = sanitized["cursor"]
            if not _event_matches(sanitized, kind=kind, task_id=task_id, model=model):
                last_scanned_cursor = max(last_scanned_cursor, cursor)
                continue
            if len(selected) >= bounded_limit:
                truncated = True
                break
            selected.append(sanitized)
            last_scanned_cursor = max(last_scanned_cursor, cursor)

        high_water = latest_change_cursor(self.data_root, project_id=project_id)
        next_cursor = (
            selected[-1]["cursor"]
            if truncated and selected
            else max(last_scanned_cursor, since_int)
        )
        return {
            "project_id": project_id,
            "since": since_int,
            "next_cursor": next_cursor,
            "high_water_cursor": high_water,
            "events": selected,
            "truncated": truncated,
        }

    def get_project_snapshot(
        self,
        project_id: str,
        *,
        card_limit: int = MAX_CARDS_LIMIT,
        card_offset: int = 0,
        job_limit: int = MAX_JOBS_LIMIT,
        job_offset: int = 0,
        event_since: int | None = None,
        event_limit: int = MAX_EVENTS_LIMIT,
    ) -> dict[str, Any] | None:
        """Return the versioned read model shared by board and status adapters."""
        overview = self.get_project_overview(project_id)
        if overview is None:
            return None
        cards = self.get_project_cards(
            project_id, limit=card_limit, offset=card_offset
        )
        jobs = self.get_project_jobs(
            project_id, limit=job_limit, offset=job_offset
        )
        events = self.get_project_events(
            project_id, since=event_since, limit=event_limit
        )
        assert cards is not None and jobs is not None and events is not None
        progress = overview["completion"]
        cursor = max(
            int(overview.get("high_water_cursor") or 0),
            int(events.get("next_cursor") or 0),
        )
        return {
            "schema_version": CONSOLE_SNAPSHOT_SCHEMA,
            "project_id": project_id,
            "cursor": cursor,
            "overview": {**overview, "completion": progress},
            "cards": cards,
            "jobs": jobs,
            "events": events,
            "todo": overview.get("todo", {}),
            "questions": overview.get("questions", []),
            "open_question_count": overview.get("open_question_count", 0),
        }


# ---------------------------------------------------------------------------
# HTTP server & request handler
# ---------------------------------------------------------------------------


def _load_static_asset(filename: str) -> bytes:
    if filename.startswith("console/"):
        path = _CONSOLE_ROOT / filename.removeprefix("console/")
        if path.is_file():
            return path.read_bytes()
        if _CONSOLE_ROOT != _DEFAULT_CONSOLE_ROOT:
            raise FileNotFoundError(path)
        resource = importlib.resources.files(__package__).joinpath(
            "web", "console", filename.removeprefix("console/")
        )
        return resource.read_bytes()
    resource = importlib.resources.files(__package__).joinpath("web", filename)
    return resource.read_bytes()


class WebBoardServer(ThreadingHTTPServer):
    """Multi-threaded read-only HTTP server with shared cache and clean SSE stop."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        data_root: Path | str | None = None,
        auth_token: str | None = None,
        allow_networks: tuple[
            ipaddress.IPv4Network | ipaddress.IPv6Network, ...
        ] = (),
        public_url: str | None = None,
        sse_poll_interval: float = DEFAULT_SSE_POLL_SECONDS,
        sse_keepalive_interval: float = DEFAULT_SSE_KEEPALIVE_SECONDS,
        jobs_cache_ttl: float = DEFAULT_JOBS_CACHE_TTL_SECONDS,
    ) -> None:
        self.data_root = (
            Path(data_root) if data_root is not None else default_data_root()
        )
        self.store = WebBoardStore(self.data_root, jobs_cache_ttl=jobs_cache_ttl)
        self.action_gateway = ActionGateway(self.data_root)
        self.owner_panel_log_lock = threading.Lock()
        self.owner_panel_minute = 0
        self.owner_panel_requests_this_minute = 0
        self.auth_token = auth_token
        self.session_cookie = (
            session_cookie_value(auth_token) if auth_token else None
        )
        self.allow_networks = tuple(allow_networks)
        self.stop_event = threading.Event()
        self.sse_poll_interval = max(0.05, float(sse_poll_interval))
        self.sse_keepalive_interval = max(1.0, float(sse_keepalive_interval))
        try:
            if ipaddress.ip_address(server_address[0]).version == 6:
                self.address_family = socket.AF_INET6
        except ValueError:
            pass
        super().__init__(server_address, WebBoardHandler)
        bound_host, bound_port = self.server_address[:2]
        self.public_url = (
            public_url.strip().rstrip("/")
            if public_url
            else format_default_public_url(str(bound_host), int(bound_port))
        )

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class WebBoardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: WebBoardServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout/stderr clean and never log query tokens.
        return

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Opt-in access log for diagnosing clients; the query string is dropped.
        if os.environ.get("CONTINUITY_WEB_ACCESS_LOG") != "1":
            return
        path = urllib.parse.urlsplit(self.path or "").path
        agent = (self.headers.get("User-Agent") or "-")[:160] if self.headers else "-"
        sys.stderr.write(
            f"web access {self._client_ip()} {self.command} {path} {code} {agent}\n"
        )

    def _client_ip(self) -> str:
        return str(self.client_address[0]) if self.client_address else ""

    def _log_owner_panel_request(self, status: int) -> None:
        parsed = urllib.parse.urlsplit(self.path or "")
        if parsed.path != "/api/owner-panel":
            return
        minute = int(time.time() // 60)
        with self.server.owner_panel_log_lock:
            if minute != self.server.owner_panel_minute:
                self.server.owner_panel_minute = minute
                self.server.owner_panel_requests_this_minute = 0
            self.server.owner_panel_requests_this_minute += 1
            count = self.server.owner_panel_requests_this_minute
        origin = (self.headers.get("Origin") or "-").replace("\r", " ").replace("\n", " ")[:512]
        token_valid = bool(getattr(self, "_owner_panel_token_valid", False))
        sys.stderr.write(
            f"owner panel method={self.command} origin={origin} status={status} "
            f"token_valid={str(token_valid).lower()} requests_per_minute={count}\n"
        )

    def _reset_owner_panel_request(self) -> None:
        self._owner_panel_token_valid = False

    def _send_security_headers(self) -> None:
        for header, value in _SECURITY_HEADERS:
            self.send_header(header, value)

    def _accepts_gzip(self) -> bool:
        for part in (self.headers.get("Accept-Encoding") or "").lower().split(","):
            name, _, weight = part.partition(";")
            if name.strip() == "gzip":
                return weight.replace(" ", "") not in {"q=0", "q=0.0", "q=0.00", "q=0.000"}
        return False

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        head_only: bool = False,
        extra_headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        compressible = len(body) >= GZIP_MIN_BYTES and content_type.startswith(
            ("text/", "application/json", "application/javascript", "image/svg")
        )
        encoded = compressible and self._accepts_gzip()
        if encoded:
            body = gzip.compress(body, compresslevel=5, mtime=0)
        self.send_response(status)
        self._log_owner_panel_request(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, val in extra_headers:
            self.send_header(key, val)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        head_only: bool = False,
        extra_headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            head_only=head_only,
            extra_headers=extra_headers,
        )

    def _send_method_not_allowed(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "read-only board: only GET and HEAD are allowed"},
            extra_headers=(("Allow", "GET, HEAD"),),
        )

    def _read_body(self) -> bytes:
        try:
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                raise ValueError
            length = int(raw_length)
        except ValueError:
            raise ActionGatewayError("body_invalid", "request body is invalid", status=400) from None
        if length < 0:
            raise ActionGatewayError("body_invalid", "request body is invalid", status=400)
        if length > MAX_BODY_CHARS:
            raise ActionGatewayError("body_too_large", "request body is too large", status=413)
        body = self.rfile.read(length)
        if len(body) != length:
            raise ActionGatewayError("body_invalid", "request body is invalid", status=400)
        return body

    def _read_json_body(self) -> dict[str, Any]:
        try:
            value = json.loads(self._read_body().decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise ActionGatewayError("body_invalid", "request body is invalid", status=400) from exc
        if not isinstance(value, dict):
            raise ActionGatewayError("body_invalid", "request body is invalid", status=400)
        return value

    def _owner_cookie(self) -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except Exception:
            return ""
        morsel = jar.get(OWNER_SESSION_COOKIE_NAME)
        return morsel.value if morsel is not None else ""

    def _send_gateway_error(self, error: ActionGatewayError) -> None:
        self._send_json(error.status, {"error": error.code, "message": str(error)})

    def _secure_request(self) -> bool:
        forwarded = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        if forwarded:
            return forwarded == "https"
        return self.server.public_url.lower().startswith("https://")

    def _pair_page(self, error: str | None = None) -> bytes:
        language = (self.headers.get("Accept-Language") or "").lower()
        chinese = language.startswith("zh")
        title = "Continuity 配对" if chinese else "Continuity pairing"
        heading = "配对 Continuity Web" if chinese else "Pair Continuity web"
        label = "配对码" if chinese else "Pairing code"
        submit = "配对" if chinese else "Pair"
        message = f"<p class='error'>{html.escape(error)}</p>" if error else ""
        page = (
            "<!doctype html><html lang='zh-CN'" if chinese else "<!doctype html><html lang='en'"
        ) + (
            "><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{title}</title><style>body{{font:16px system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem}}"
            "label,input,button{display:block;width:100%;box-sizing:border-box;margin:.6rem 0;padding:.7rem;font-size:1rem}"
            ".error{color:#a00}</style></head><body>"
            f"<h1>{heading}</h1>{message}<form method='post' action='/api/pair'>"
            f"<label>{label}<input name='code' autocomplete='one-time-code' required></label>"
            f"<button type='submit'>{submit}</button></form></body></html>"
        )
        return page.encode("utf-8")

    def _handle_pair(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type == "application/x-www-form-urlencoded":
            try:
                values = urllib.parse.parse_qs(self._read_body().decode("utf-8"))
            except UnicodeError as exc:
                raise ActionGatewayError("body_invalid", "request body is invalid", status=400) from exc
            body = {"code": (values.get("code") or [""])[0]}
        else:
            body = self._read_json_body()
        result = consume_pairing_code(self.server.data_root, str(body.get("code") or ""))
        secure = "; Secure" if self._secure_request() else ""
        cookie = (
            f"{OWNER_SESSION_COOKIE_NAME}={result['cookie']}; HttpOnly; SameSite=Strict; "
            f"Path=/; Max-Age={result['expires_in']}{secure}"
        )
        response = {key: value for key, value in result.items() if key != "cookie"}
        if content_type == "application/x-www-form-urlencoded":
            self._send_bytes(HTTPStatus.SEE_OTHER, b"", "text/plain; charset=utf-8", extra_headers=(("Set-Cookie", cookie), ("Location", "/console/")))
        else:
            self._send_json(HTTPStatus.OK, response, extra_headers=(("Set-Cookie", cookie),))

    def _handle_action(self, path: str) -> None:
        parts = [urllib.parse.unquote(part) for part in path.split("/") if part]
        if len(parts) < 4 or parts[0:2] != ["api", "projects"]:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        project_id = parts[2]
        csrf = self.headers.get(CSRF_HEADER)
        cookie = self._owner_cookie()
        try:
            body = self._read_json_body()
            if parts[3:] == ["actions", "prepare"]:
                result = self.server.action_gateway.prepare(
                    cookie=cookie,
                    csrf=csrf,
                    project_id=project_id,
                    payload=body.get("payload"),
                    scope=body.get("scope"),
                )
            elif parts[3:] == ["actions", "commit"]:
                result = self.server.action_gateway.commit(
                    cookie=cookie,
                    csrf=csrf,
                    project_id=project_id,
                    payload=body.get("payload"),
                    scope=str(body.get("scope") or ""),
                    confirmation_token=str(body.get("confirmation_token") or ""),
                    idempotency_key=self.headers.get("Idempotency-Key") or str(body.get("idempotency_key") or ""),
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
        except ActionGatewayError as exc:
            self._send_gateway_error(exc)
            return
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "message": "action could not be processed"})
            return
        self._send_json(HTTPStatus.OK, result)

    def do_POST(self) -> None:
        self._reset_owner_panel_request()
        # A refusal may leave the body unread; never parse it as the next request.
        self.close_connection = True
        parsed = urllib.parse.urlsplit(self.path)
        if not self._check_auth(parsed, head_only=False):
            return
        origin = self.headers.get("Origin")
        if origin:
            origin_host = urllib.parse.urlsplit(origin).netloc.lower()
            request_host = (self.headers.get("Host") or "").lower()
            if not origin_host or origin_host != request_host:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "origin_invalid", "message": "same-origin request required"})
                return
        path = parsed.path
        form_pair = path == "/api/pair" and (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() == "application/x-www-form-urlencoded"
        if path == "/api/pair":
            try:
                self._handle_pair()
            except ActionGatewayError as exc:
                if form_pair:
                    self._send_bytes(exc.status, self._pair_page(str(exc)), "text/html; charset=utf-8")
                else:
                    self._send_gateway_error(exc)
            return
        if path == "/api/session/refresh":
            try:
                result = refresh_session(self.server.data_root, self._owner_cookie(), self.headers.get(CSRF_HEADER))
                cookie = f"{OWNER_SESSION_COOKIE_NAME}={result['cookie']}; HttpOnly; SameSite=Strict; Path=/; Max-Age={result['expires_in']}"
                if self._secure_request():
                    cookie += "; Secure"
                self._send_json(HTTPStatus.OK, {key: value for key, value in result.items() if key != "cookie"}, extra_headers=(("Set-Cookie", cookie),))
            except ActionGatewayError as exc:
                self._send_gateway_error(exc)
            return
        if path == "/api/session/revoke":
            try:
                csrf = self.headers.get(CSRF_HEADER)
                cookie = self._owner_cookie()
                self.server.action_gateway._session(cookie, csrf)
                removed = revoke_session(self.server.data_root, cookie)
                self._send_json(HTTPStatus.OK, {"revoked": removed})
            except ActionGatewayError as exc:
                self._send_gateway_error(exc)
            return
        if "/actions/" in path:
            self._handle_action(path)
            return
        self._send_method_not_allowed()

    # Reject all non-action methods explicitly.
    def do_PUT(self) -> None:
        self._reset_owner_panel_request()
        self._send_method_not_allowed()

    def do_PATCH(self) -> None:
        self._reset_owner_panel_request()
        self._send_method_not_allowed()

    def do_DELETE(self) -> None:
        self._reset_owner_panel_request()
        self._send_method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._reset_owner_panel_request()
        if urllib.parse.urlsplit(self.path).path == "/api/owner-panel":
            from .owner_panel_live import allowed_origin

            origin = self.headers.get("Origin")
            allowed = allowed_origin()
            if allowed and origin == allowed and (self.headers.get("Access-Control-Request-Method") or "").upper() == "GET":
                self._send_bytes(
                    HTTPStatus.NO_CONTENT,
                    b"",
                    "text/plain; charset=utf-8",
                    extra_headers=(
                        ("Access-Control-Allow-Origin", allowed),
                        ("Access-Control-Allow-Methods", "GET"),
                        ("Access-Control-Allow-Headers", "Authorization"),
                        ("Access-Control-Max-Age", "300"),
                        ("Vary", "Origin"),
                    ),
                )
            else:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "origin_invalid"})
            return
        self._send_method_not_allowed()

    def _check_auth(
        self, parsed: urllib.parse.ParseResult, *, head_only: bool
    ) -> bool:
        """Return True if authorized to proceed; otherwise writes response and returns False."""
        token = self.server.auth_token
        if not token:
            return True
        if is_trusted_client(self._client_ip(), self.server.allow_networks):
            return True

        # 1. Check Authorization: Bearer <token> or X-Continuity-Token header.
        auth_header = (self.headers.get("Authorization") or "").strip()
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
            if candidate and hmac.compare_digest(candidate, token):
                return True
        x_token = (self.headers.get("X-Continuity-Token") or "").strip()
        if x_token and hmac.compare_digest(x_token, token):
            return True

        # 2. Check HttpOnly session cookie.
        expected_cookie = self.server.session_cookie or ""
        cookie_header = self.headers.get("Cookie") or ""
        if cookie_header and expected_cookie:
            jar = SimpleCookie()
            try:
                jar.load(cookie_header)
            except Exception:
                jar = SimpleCookie()
            morsel = jar.get(SESSION_COOKIE_NAME)
            if morsel is not None and hmac.compare_digest(
                morsel.value, expected_cookie
            ):
                return True

        # 3. One-time `?token=` bootstrap on landing page sets cookie and 302-redirects.
        if parsed.path in {"/", "/index.html"} and not head_only:
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            provided_list = params.get("token")
            if provided_list:
                provided = provided_list[0].strip()
                if provided and hmac.compare_digest(provided, token):
                    remaining = [
                        (k, v)
                        for k, vals in params.items()
                        if k != "token"
                        for v in vals
                    ]
                    location = parsed.path or "/"
                    if remaining:
                        location += "?" + urllib.parse.urlencode(remaining)
                    cookie_val = (
                        f"{SESSION_COOKIE_NAME}={expected_cookie}; "
                        "HttpOnly; SameSite=Lax; Path=/"
                    )
                    self.send_response(HTTPStatus.FOUND)
                    self._send_security_headers()
                    self.send_header("Set-Cookie", cookie_val)
                    self.send_header("Location", location)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return False

        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "authentication required"},
            head_only=head_only,
            extra_headers=(("WWW-Authenticate", 'Bearer realm="continuity-web"'),),
        )
        return False

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def _dispatch(self, *, head_only: bool) -> None:
        self._reset_owner_panel_request()
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/owner-panel":
            if head_only:
                # A HEAD reply carries no body; a body here breaks keep-alive framing.
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "method_not_allowed"},
                    head_only=True,
                    extra_headers=(("Allow", "GET, OPTIONS"),),
                )
                return
            from .owner_panel_live import allowed_origin, authorize

            origin = self.headers.get("Origin")
            allowed = allowed_origin()
            if not allowed or origin != allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "origin_invalid"})
                return
            auth = (self.headers.get("Authorization") or "").strip()
            token = auth[7:].strip() if auth.startswith("Bearer ") else ""
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            projects = query.get("project") or []
            project_id = projects[0] if len(projects) == 1 else ""
            self._owner_panel_token_valid = bool(
                project_id and authorize(self.server.data_root, token, project_id)
            )
            if not self._owner_panel_token_valid:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "panel_token_invalid"})
                return
            try:
                from .owner_panel import home

                payload = home(self.server.data_root, project_id=project_id)
            except (OSError, ValueError):
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "panel_unavailable"})
                return
            self._send_json(
                HTTPStatus.OK,
                payload,
                extra_headers=(
                    ("Access-Control-Allow-Origin", allowed),
                    ("Vary", "Origin"),
                ),
            )
            return
        if parsed.path == "/pair":
            if not self._check_auth(parsed, head_only=head_only):
                return
            if head_only:
                self._send_bytes(HTTPStatus.OK, b"", "text/html; charset=utf-8", head_only=True)
            else:
                self._send_bytes(HTTPStatus.OK, self._pair_page(), "text/html; charset=utf-8")
            return
        if not self._check_auth(parsed, head_only=head_only):
            return

        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if path in _REDIRECTS:
            self._send_bytes(
                HTTPStatus.FOUND,
                b"",
                "text/plain; charset=utf-8",
                head_only=head_only,
                extra_headers=(("Location", _REDIRECTS[path]),),
            )
            return

        if path in _STATIC_FILES:
            filename, content_type = _STATIC_FILES[path]
            try:
                data = _load_static_asset(filename)
            except OSError:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "static asset missing"},
                    head_only=head_only,
                )
                return
            self._send_bytes(
                HTTPStatus.OK, data, content_type, head_only=head_only
            )
            return

        if path == "/api/projects":
            self._send_json(
                HTTPStatus.OK,
                self.server.store.list_projects_summary(),
                head_only=head_only,
            )
            return

        if path == "/api/session":
            info = self.server.action_gateway.session_info(self._owner_cookie())
            if info is None:
                self._send_json(HTTPStatus.OK, {"paired": False}, head_only=head_only)
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "paired": True,
                        **{
                            key: info[key]
                            for key in ("projects", "principal", "session_id", "expires_at", "expires_in", "csrf")
                        },
                    },
                    head_only=head_only,
                )
            return

        if path in {"/api/quota", "/api/quota/t3"}:
            from .account_pool import list_accounts, quota_export

            payload = (
                quota_export(self.server.data_root)
                if path.endswith("/t3")
                else {
                    "accounts": [
                        {key: value for key, value in account.items() if key != "home"}
                        for account in list_accounts(self.server.data_root)
                    ]
                }
            )
            self._send_json(HTTPStatus.OK, payload, head_only=head_only)
            return

        if path == "/api/stream":
            if head_only:
                self._send_bytes(
                    HTTPStatus.OK,
                    b"",
                    "text/event-stream; charset=utf-8",
                    head_only=True,
                )
                return
            self._handle_sse(query)
            return

        if path.startswith("/api/projects/"):
            self._handle_project_api(path, query, head_only=head_only)
            return

        self._send_json(
            HTTPStatus.NOT_FOUND, {"error": "not found"}, head_only=head_only
        )

    def _parse_int_param(
        self,
        query: dict[str, list[str]],
        name: str,
        *,
        default: int | None = None,
        minimum: int = 0,
    ) -> int | None:
        raw_list = query.get(name)
        if not raw_list or not raw_list[0].strip():
            return default
        try:
            value = int(raw_list[0].strip())
        except ValueError:
            raise ValueError(f"invalid integer parameter: {name}") from None
        if value < minimum:
            raise ValueError(f"parameter {name} must be >= {minimum}")
        return value

    def _handle_project_api(
        self,
        path: str,
        query: dict[str, list[str]],
        *,
        head_only: bool,
    ) -> None:
        tail = path[len("/api/projects/") :]
        parts = [urllib.parse.unquote(p) for p in tail.split("/") if p]
        if not parts:
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": "not found"}, head_only=head_only
            )
            return
        project_id = parts[0]

        try:
            if len(parts) == 1:
                payload = self.server.store.get_project_overview(project_id)
            elif len(parts) == 2 and parts[1] == "jobs":
                status = (query.get("status") or [""])[0] or None
                limit = (
                    self._parse_int_param(query, "limit", default=100, minimum=1)
                    or 100
                )
                offset = (
                    self._parse_int_param(query, "offset", default=0, minimum=0)
                    or 0
                )
                payload = self.server.store.get_project_jobs(
                    project_id, status=status, limit=limit, offset=offset
                )
            elif len(parts) == 2 and parts[1] == "snapshot":
                card_limit = self._parse_int_param(query, "card_limit", default=MAX_CARDS_LIMIT, minimum=1) or MAX_CARDS_LIMIT
                card_offset = self._parse_int_param(query, "card_offset", default=0, minimum=0) or 0
                job_limit = self._parse_int_param(query, "job_limit", default=MAX_JOBS_LIMIT, minimum=1) or MAX_JOBS_LIMIT
                job_offset = self._parse_int_param(query, "job_offset", default=0, minimum=0) or 0
                event_since = self._parse_int_param(query, "since", default=None, minimum=0)
                event_limit = self._parse_int_param(query, "event_limit", default=MAX_EVENTS_LIMIT, minimum=1) or MAX_EVENTS_LIMIT
                payload = self.server.store.get_project_snapshot(
                    project_id,
                    card_limit=card_limit,
                    card_offset=card_offset,
                    job_limit=job_limit,
                    job_offset=job_offset,
                    event_since=event_since,
                    event_limit=event_limit,
                )
            elif len(parts) == 4 and parts[1] == "jobs" and parts[3] == "timeline":
                payload = self.server.store.get_job_timeline(project_id, parts[2])
            elif len(parts) == 2 and parts[1] == "cards":
                status = (query.get("status") or [""])[0]
                q = (query.get("q") or [""])[0]
                milestone = (query.get("milestone") or [""])[0]
                limit = (
                    self._parse_int_param(query, "limit", default=200, minimum=1)
                    or 200
                )
                offset = (
                    self._parse_int_param(query, "offset", default=0, minimum=0)
                    or 0
                )
                payload = self.server.store.get_project_cards(
                    project_id,
                    status=status,
                    query=q,
                    milestone=milestone,
                    limit=limit,
                    offset=offset,
                )
            elif len(parts) == 3 and parts[1] == "cards":
                task_id = parts[2]
                payload = self.server.store.get_card_detail(project_id, task_id)
            elif len(parts) == 2 and parts[1] == "events":
                since = self._parse_int_param(query, "since", default=None, minimum=0)
                limit = (
                    self._parse_int_param(query, "limit", default=100, minimum=1)
                    or 100
                )
                kind = (query.get("kind") or query.get("event") or [""])[0] or None
                card = (query.get("task_id") or query.get("card") or [""])[0] or None
                model = (query.get("model") or [""])[0] or None
                payload = self.server.store.get_project_events(
                    project_id,
                    since=since,
                    limit=limit,
                    kind=kind,
                    task_id=card,
                    model=model,
                )
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "not found"}, head_only=head_only
                )
                return
        except ValueError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"error": str(exc)}, head_only=head_only
            )
            return

        if payload is None:
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": "not found"}, head_only=head_only
            )
            return
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _write_sse(
        self,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        event_id: int | str | None = None,
        comment: str | None = None,
    ) -> bool:
        lines: list[str] = []
        if comment is not None:
            lines.append(f": {comment}")
        if event_id is not None:
            lines.append(f"id: {event_id}")
        if event is not None:
            lines.append(f"event: {event}")
        if data is not None:
            lines.append("data: " + json.dumps(data, ensure_ascii=False))
        payload = ("\n".join(lines) + "\n\n").encode("utf-8")
        try:
            self.wfile.write(payload)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _jobs_fingerprint(self, items: list[dict[str, Any]]) -> str:
        reduced = [
            (
                j.get("job_id"),
                j.get("task_id"),
                j.get("status"),
                j.get("model"),
                j.get("error_excerpt"),
                j.get("auto_resume_waiting"),
                (j.get("liveness") or {}).get("runner"),
                (j.get("liveness") or {}).get("worker"),
                (j.get("liveness") or {}).get("waiting"),
                _usage_signature(j.get("usage")),
                (j.get("behaviour") or {}).get("total"),
            )
            for j in items
        ]
        return json.dumps(reduced, sort_keys=True)

    def _handle_sse(self, query: dict[str, list[str]]) -> None:
        project_id = (query.get("project") or [""])[0].strip()
        if not project_id or not self.server.store.has_project(project_id):
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": "unknown project for stream"}
            )
            return
        try:
            since = self._parse_int_param(query, "since", default=None, minimum=0)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if since is None:
            last_id = (self.headers.get("Last-Event-ID") or "").strip()
            if last_id.isdigit():
                since = int(last_id)
            else:
                since = latest_change_cursor(
                    self.server.data_root, project_id=project_id
                )

        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        cursor = since
        if not self._write_sse(
            event="ready",
            data={"project_id": project_id, "cursor": cursor},
        ):
            return

        initial_jobs = self.server.store.get_project_jobs(project_id)
        last_jobs_fp = (
            self._jobs_fingerprint(initial_jobs["items"])
            if initial_jobs is not None
            else ""
        )
        last_keepalive = time.monotonic()

        while not self.server.stop_event.is_set():
            events_resp = self.server.store.get_project_events(
                project_id, since=cursor, limit=100
            )
            if events_resp is not None and events_resp["events"]:
                for row in events_resp["events"]:
                    cursor = max(cursor, int(row.get("cursor") or 0))
                    if not self._write_sse(
                        event="journal", data=row, event_id=cursor
                    ):
                        return
                last_keepalive = time.monotonic()

            jobs_resp = self.server.store.get_project_jobs(project_id)
            if jobs_resp is not None:
                fp = self._jobs_fingerprint(jobs_resp["items"])
                if fp != last_jobs_fp:
                    last_jobs_fp = fp
                    if not self._write_sse(event="jobs", data=jobs_resp):
                        return
                    last_keepalive = time.monotonic()

            now = time.monotonic()
            if now - last_keepalive >= self.server.sse_keepalive_interval:
                if not self._write_sse(comment="ping"):
                    return
                last_keepalive = now

            self.server.stop_event.wait(self.server.sse_poll_interval)


# ---------------------------------------------------------------------------
# Server lifecycle & CLI wiring
# ---------------------------------------------------------------------------


def create_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_root: Path | str | None = None,
    token_file: Path | str | None = None,
    public_url: str | None = None,
    allow_cidrs: Iterable[str] | None = None,
    sse_poll_interval: float = DEFAULT_SSE_POLL_SECONDS,
    jobs_cache_ttl: float = DEFAULT_JOBS_CACHE_TTL_SECONDS,
) -> tuple[WebBoardServer, Path | None]:
    """Create and configure a ``WebBoardServer`` (without starting serve_forever)."""
    root = Path(data_root) if data_root is not None else default_data_root()
    networks = parse_allow_cidrs(allow_cidrs)
    loopback_bind = is_loopback_host(host)
    token: str | None = None
    resolved_token_path: Path | None = None
    if not loopback_bind or token_file is not None:
        token, resolved_token_path = load_or_create_token(root, token_file)
    server = WebBoardServer(
        (host, int(port)),
        data_root=root,
        auth_token=token,
        allow_networks=networks,
        public_url=public_url,
        sse_poll_interval=sse_poll_interval,
        jobs_cache_ttl=jobs_cache_ttl,
    )
    return server, resolved_token_path


def serve(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_root: Path | str | None = None,
    token_file: Path | str | None = None,
    public_url: str | None = None,
    allow_cidrs: Iterable[str] | None = None,
    open_browser: bool = False,
) -> int:
    """Run the read-only web board until interrupted, maintaining server.json."""
    server, token_path = create_server(
        host=host,
        port=port,
        data_root=data_root,
        token_file=token_file,
        public_url=public_url,
        allow_cidrs=allow_cidrs,
    )
    threading.Thread(target=server.store.warm, name="web-warm", daemon=True).start()
    pid = os.getpid()
    web_server_info.write_server_info(server.data_root, server.public_url, pid=pid)

    launch_url = server.public_url
    if server.auth_token and not is_loopback_host(host):
        token_url = f"{server.public_url}/?token={server.auth_token}"
        if server.allow_networks:
            print(f"Continuity web board (read-only): {server.public_url}", flush=True)
            print(
                f"Token login URL (outside allowed networks): {token_url}",
                flush=True,
            )
        else:
            print(f"Continuity web board (read-only): {token_url}", flush=True)
        if token_path is not None:
            print(f"Token file: {token_path}", file=sys.stderr, flush=True)
        launch_url = token_url
    else:
        print(f"Continuity web board (read-only): {server.public_url}", flush=True)

    if open_browser:
        try:
            webbrowser.open(launch_url)
        except Exception:
            pass

    previous_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_term(_signum: int, _frame: Any) -> None:
            server.stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        try:
            previous_sigterm = signal.signal(signal.SIGTERM, _handle_term)
        except (OSError, ValueError):
            previous_sigterm = None

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_event.set()
        server.server_close()
        web_server_info.remove_server_info(server.data_root, pid=pid)
        if previous_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except (OSError, ValueError):
                pass
    return 0


def _add_web_server_args(parser: Any, *, include_open: bool = False) -> None:
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="bind address (default: 127.0.0.1; non-loopback binds require a token)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"listen port (default: {DEFAULT_PORT})",
    )
    parser.add_argument("--data-root", default=None, metavar="DIR")
    parser.add_argument(
        "--token-file",
        default=None,
        metavar="PATH",
        help="file storing the access token (generated with 0600 mode if absent)",
    )
    parser.add_argument(
        "--public-url",
        default=None,
        metavar="URL",
        help="public URL written to server.json for deep links (default: http://<host>:<port>)",
    )
    parser.add_argument(
        "--allow-cidr",
        action="append",
        default=[],
        dest="allow_cidrs",
        metavar="CIDR",
        help="repeatable CIDR network exempt from token auth (loopback is always exempt)",
    )
    if include_open:
        parser.add_argument(
            "--open",
            action="store_true",
            dest="open_browser",
            help="open the board URL in the default browser",
        )


def register_cli(commands: Any) -> None:
    """Register ``continuity web`` and ``continuity web service`` on the CLI parser."""
    web = commands.add_parser(
        "web",
        help="live, read-only web board (stdlib HTTP + SSE; no external dependencies)",
    )
    _add_web_server_args(web, include_open=True)
    web.set_defaults(handler=command, web_action=None)

    web_actions = web.add_subparsers(dest="web_action", metavar="{service}")
    pair = web_actions.add_parser(
        "pair",
        help="issue a one-time browser pairing code or revoke owner sessions",
    )
    pair.add_argument("--data-root", default=None, metavar="DIR")
    pair.add_argument(
        "--owner",
        default=os.environ.get("CONTINUITY_CONTROLLER"),
        help="controller owner bound to the resulting browser session (defaults to project lease holder)",
    )
    pair.add_argument("--project-id", action="append", default=None, metavar="PROJECT")
    add_controller_token(pair, "--token")
    pair_actions = pair.add_subparsers(dest="pair_command", metavar="{revoke}")
    revoke = pair_actions.add_parser("revoke", help="revoke matching owner sessions")
    revoke.add_argument("--data-root", default=None, metavar="DIR")
    revoke.add_argument("--owner", default=os.environ.get("CONTINUITY_CONTROLLER"))
    revoke.add_argument("--project-id", action="append", required=True, metavar="PROJECT")
    add_controller_token(revoke, "--token")
    service = web_actions.add_parser(
        "service",
        help="install or inspect the web board login service (systemd user / launchd / Windows Run)",
    )
    service_commands = service.add_subparsers(dest="service_command", required=True)

    svc_install = service_commands.add_parser(
        "install", help="write the login service unit and restart it"
    )
    _add_web_server_args(svc_install, include_open=False)
    svc_install.add_argument(
        "--no-start",
        action="store_true",
        help="write the unit without starting/restarting it",
    )
    svc_install.set_defaults(
        handler=command, web_action="service", service_command="install"
    )

    svc_uninstall = service_commands.add_parser(
        "uninstall", help="stop and remove the web board login service"
    )
    svc_uninstall.add_argument("--data-root", default=None, metavar="DIR")
    svc_uninstall.set_defaults(
        handler=command, web_action="service", service_command="uninstall"
    )

    svc_status = service_commands.add_parser(
        "status", help="show web board service installation and live URL state"
    )
    svc_status.add_argument("--data-root", default=None, metavar="DIR")
    svc_status.set_defaults(
        handler=command, web_action="service", service_command="status"
    )


def _lease_holder(data_root: Path | str | None, project_ids: list[str]) -> str:
    """The one controller that holds the live lease of every named project."""
    holders = set()
    for project_id in project_ids:
        lease = (_load(controller_lease_path(data_root, project_id)) or {}).get(
            "controller_lease"
        ) or {}
        if not lease.get("owner") or float(lease.get("expires_at", 0)) <= time.time():
            raise ActionGatewayError(
                "lease_invalid",
                f"no controller holds project {project_id} right now; ask it to renew its lease, then retry",
                status=2,
            )
        holders.add(str(lease["owner"]))
    if len(holders) != 1:
        raise ActionGatewayError(
            "lease_invalid",
            "the projects have different controllers; pair them one at a time",
            status=2,
        )
    return holders.pop()


# Set by agent hosts and by dispatched workers for the commands they run.
_AGENT_ENV = ("CONTINUITY_JOB_ID", "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")


def _local_operator() -> bool:
    """True for a person at a terminal on this host, false inside an agent or a pipe."""
    if any(os.environ.get(name) for name in _AGENT_ENV):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def command(args: Any) -> int:
    if getattr(args, "web_action", None) == "pair":
        from .web_action_gateway import revoke_owner_sessions

        if getattr(args, "pair_command", None) == "revoke":
            owner = args.owner or _lease_holder(args.data_root, args.project_id)
            result = {
                "revoked": revoke_owner_sessions(
                    args.data_root, owner=owner, project_ids=args.project_id, token=args.token
                ),
                "owner": owner,
                "projects": args.project_id,
            }
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        if not args.project_id:
            raise ActionGatewayError("invalid_project", "at least one --project-id is required", status=2)
        owner = args.owner or _lease_holder(args.data_root, args.project_id)
        result = issue_pairing_code(
            args.data_root,
            owner=owner,
            project_ids=args.project_id,
            token=args.token,
            local_operator=_local_operator(),
        )
        print("Continuity web pairing code: " + result["code"])
        print("Expires in 5 minutes; enter it in the console under Pair this browser, or at /pair")
        return 0
    if getattr(args, "web_action", None) == "service":
        action = args.service_command
        if action == "install":
            # Validate CIDR arguments early before installing the unit.
            parse_allow_cidrs(getattr(args, "allow_cidrs", ()))
            result = web_service.install(
                args.data_root,
                host=args.host,
                port=args.port,
                token_file=args.token_file,
                public_url=args.public_url,
                allow_cidrs=args.allow_cidrs,
                start=not args.no_start,
            )
        elif action == "uninstall":
            result = web_service.uninstall()
        else:
            result = web_service.status(args.data_root)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    return serve(
        host=args.host,
        port=args.port,
        data_root=args.data_root,
        token_file=args.token_file,
        public_url=args.public_url,
        allow_cidrs=args.allow_cidrs,
        open_browser=bool(getattr(args, "open_browser", False)),
    )


__all__ = [
    "CONSOLE_SNAPSHOT_SCHEMA",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "SESSION_COOKIE_NAME",
    "WebBoardHandler",
    "WebBoardServer",
    "WebBoardStore",
    "command",
    "create_server",
    "format_default_public_url",
    "is_loopback_host",
    "is_trusted_client",
    "load_or_create_token",
    "parse_allow_cidrs",
    "register_cli",
    "serve",
    "session_cookie_value",
]
