"""Read-only MCP App status panel data adapter and UI resource loader.

Serves the SEP-1865 (MCP Apps) ``ui://continuity/status-panel.html`` resource
and builds a bounded, sanitized snapshot from ``WebBoardStore``,
``subscription_quota``, ``channel_capacity``, and ``web_server_info``.
No writes, no external network calls, and no credentials ever leave this module.
"""

from __future__ import annotations

import importlib.resources
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import channel_capacity, subscription_quota, web_server_info
from .collaboration_registry import default_data_root, resolve_project
from .web_board import WebBoardStore

STATUS_PANEL_URI = "ui://continuity/status-panel.html"
STATUS_PANEL_MIME_TYPE = "text/html;profile=mcp-app"
STATUS_PANEL_SCHEMA = "context.status-panel/v1alpha1"
STALLED_IDLE_SECONDS = 300
POLL_INTERVAL_SECONDS = 15
MAX_EVENTS = 20
MAX_JOBS = 50
MAX_ATTENTION_CARDS = 100
MAX_HTML_BYTES = 150 * 1024

_ACTIVE_JOB_STATUSES = frozenset({"running", "dispatched"})


def resource_descriptor() -> dict[str, Any]:
    """Return the MCP ``resources/list`` entry for the status panel UI."""
    return {
        "uri": STATUS_PANEL_URI,
        "name": "Continuity Status Panel",
        "description": (
            "Live read-only status panel for Continuity running jobs, cards needing "
            "attention, per-model/account quota, and recent events."
        ),
        "mimeType": STATUS_PANEL_MIME_TYPE,
    }


def load_panel_html() -> str:
    """Load the self-contained single-file HTML document packaged under web/."""
    resource = importlib.resources.files(__package__).joinpath(
        "web", "status_panel.html"
    )
    return resource.read_text(encoding="utf-8")


def read_resource(uri: str) -> dict[str, Any] | None:
    """Return the MCP ``resources/read`` payload for ``ui://`` URIs, else None."""
    if uri != STATUS_PANEL_URI:
        return None
    return {
        "contents": [
            {
                "uri": STATUS_PANEL_URI,
                "mimeType": STATUS_PANEL_MIME_TYPE,
                "text": load_panel_html(),
                "_meta": {
                    "ui": {
                        "prefersBorder": False,
                    }
                },
            }
        ]
    }


def _board_project_url(base_url: str | None, project_id: str | None) -> str | None:
    if not base_url or not project_id:
        return None
    return f"{base_url.rstrip('/')}/#/projects/{quote(project_id, safe='')}"


def _board_card_url(
    base_url: str | None, project_id: str | None, task_id: str | None
) -> str | None:
    if not base_url or not project_id or not task_id:
        return None
    return (
        f"{base_url.rstrip('/')}/#/projects/{quote(project_id, safe='')}"
        f"/cards/{quote(str(task_id), safe='')}"
    )


def _board_job_url(
    base_url: str | None, project_id: str | None, job_id: str | None
) -> str | None:
    if not base_url or not project_id or not job_id:
        return None
    return (
        f"{base_url.rstrip('/')}/#/projects/{quote(project_id, safe='')}"
        f"/jobs/{quote(str(job_id), safe='')}"
    )


def _safe_board_url(data_root: Path) -> str | None:
    try:
        return web_server_info.current_url(data_root)
    except (OSError, ValueError):
        return None


def resolve_panel_project(
    store: WebBoardStore,
    *,
    project_id: str | None = None,
    root: str | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Resolve the target project without failing on empty ``{}`` entrypoint calls."""
    projects = list(store.list_projects_summary().get("projects") or [])
    known = {p["project_id"] for p in projects if isinstance(p.get("project_id"), str)}

    if project_id:
        if project_id in known:
            return project_id, projects
        registered = ", ".join(sorted(known)[:20])
        raise ValueError(
            f"unknown project_id {project_id!r}"
            + (f"; registered projects: {registered}" if registered else "")
        )

    if root:
        registration = resolve_project(root, store.data_root)
        if registration and registration.get("project_id") in known:
            return registration["project_id"], projects

    env_project = os.environ.get("CONTINUITY_PROJECT_ID")
    if env_project and env_project in known:
        return env_project, projects

    try:
        from .mcp_roots import default_project_id

        client_project = default_project_id()
    except Exception:
        client_project = None
    if client_project and client_project in known:
        return client_project, projects

    for candidate in (os.environ.get("PWD"), os.getcwd()):
        if not candidate:
            continue
        registration = resolve_project(candidate, store.data_root)
        if registration and registration.get("project_id") in known:
            return registration["project_id"], projects

    if not projects:
        return None, []

    if len(projects) == 1:
        return projects[0]["project_id"], projects

    # Entrypoints (aux_pane/global) call with {}. Pick the most active/recent project.
    ranked = sorted(
        projects,
        key=lambda item: (
            int(item.get("running_count") or 0),
            int(item.get("review_count") or 0) + int(item.get("blocked_count") or 0),
            str(item.get("updated_at") or ""),
            str(item.get("project_id") or ""),
        ),
        reverse=True,
    )
    return ranked[0]["project_id"], projects


def _adapt_job(
    job: dict[str, Any],
    *,
    base_url: str | None,
    project_id: str,
) -> dict[str, Any]:
    status = str(job.get("status") or "unknown")
    active = status in _ACTIVE_JOB_STATUSES
    live = job.get("liveness") if isinstance(job.get("liveness"), dict) else {}
    waiting = (
        job.get("auto_resume_waiting")
        if isinstance(job.get("auto_resume_waiting"), dict)
        else None
    )
    silent_seconds = live.get("idle_seconds") if type(live.get("idle_seconds")) is int else None
    runner = live.get("runner")
    worker = live.get("worker")

    stalled = False
    stall_reason: str | None = None
    if not active:
        liveness_state = status
    elif waiting is not None:
        liveness_state = "waiting"
    elif runner == "gone" or worker == "gone":
        liveness_state = "gone"
        stalled = True
        stall_reason = "process-gone"
    elif runner == "remote" or worker == "remote":
        liveness_state = "remote"
    elif silent_seconds is not None and silent_seconds >= STALLED_IDLE_SECONDS:
        liveness_state = "stalled"
        stalled = True
        stall_reason = "silent"
    elif runner == "alive" or worker == "alive":
        liveness_state = "alive"
    else:
        liveness_state = "running"

    task_id = job.get("task_id")
    job_id = job.get("job_id")
    return {
        "job_id": job_id,
        "task_id": task_id,
        "title": job.get("title") or "",
        "assignee": job.get("assignee") or "",
        "model": job.get("model") or "",
        "channel": job.get("channel") or "",
        "status": status,
        "active": active,
        "liveness": liveness_state,
        "silent_seconds": silent_seconds,
        "stalled": stalled,
        "stall_reason": stall_reason,
        "waiting": waiting,
        "dispatched_at": job.get("dispatched_at"),
        "finished_at": job.get("finished_at"),
        "reason": job.get("reason"),
        "failure_class": job.get("failure_class"),
        "card_url": _board_card_url(base_url, project_id, task_id),
        "job_url": _board_job_url(base_url, project_id, job_id),
    }


def _adapt_card(
    card: dict[str, Any],
    *,
    base_url: str | None,
    project_id: str,
) -> dict[str, Any]:
    task_id = card.get("task_id") or ""
    return {
        "task_id": task_id,
        "title": card.get("title") or "",
        "status": card.get("status") or "unknown",
        "assignee": card.get("assignee") or "",
        "priority": card.get("priority") or "",
        "updated_at": card.get("updated_at") or "",
        "blocked_reason": card.get("blocked_reason") or None,
        "card_url": _board_card_url(base_url, project_id, task_id),
    }


def _adapt_event(
    event: dict[str, Any],
    *,
    base_url: str | None,
    project_id: str,
) -> dict[str, Any]:
    task_id = event.get("task_id") or None
    actor = (
        event.get("actor")
        or event.get("assignee")
        or event.get("author")
        or event.get("sender")
        or ""
    )
    detail = (
        event.get("summary")
        or event.get("note")
        or event.get("message")
        or event.get("reason")
        or event.get("text")
        or event.get("title")
        or event.get("body")
        or event.get("error_excerpt")
        or ""
    )
    return {
        "cursor": event.get("cursor", 0),
        "observed_at": event.get("observed_at") or "",
        "event": event.get("event") or "unknown",
        "task_id": task_id,
        "actor": actor,
        "model": event.get("model") or "",
        "status": event.get("status") or "",
        "detail": str(detail)[:240],
        "card_url": _board_card_url(base_url, project_id, task_id),
    }


def _adapt_quota(
    data_root: Path,
    project_id: str,
    *,
    now: datetime,
) -> tuple[dict[str, Any], int]:
    """Read-only per-model and per-account quota and cooldown view."""
    try:
        quota_doc = subscription_quota.report(
            data_root, project_id, now=now, details=True
        )
    except (OSError, ValueError):
        quota_doc = {}
    try:
        summary = channel_capacity.channel_summary(data_root, project_id, now=now)
    except (OSError, ValueError):
        summary = {}
    try:
        profiles = channel_capacity.load_profiles(data_root)
    except (OSError, ValueError):
        profiles = {}

    account_pauses = list(summary.get("account_pauses") or [])
    model_pauses = list(summary.get("model_pauses") or [])
    pause_by_model = {
        str(item.get("model")): item for item in model_pauses if item.get("model")
    }
    pause_by_account = {
        str(item.get("account")): item for item in account_pauses if item.get("account")
    }

    rows: list[dict[str, Any]] = []
    warned_accounts: set[str] = set()
    for item in quota_doc.get("model_status") or []:
        if not isinstance(item, dict) or not item.get("model"):
            continue
        model = str(item["model"])
        profile = profiles.get(model) if isinstance(profiles.get(model), dict) else {}
        account = profile.get("account") or None
        provider = item.get("provider") or profile.get("provider") or None
        channel = channel_capacity.channel_of(profile or {"model": model}, fallback_model=model)
        counters = item.get("counters") if isinstance(item.get("counters"), dict) else None
        last_error = item.get("last_error") if isinstance(item.get("last_error"), dict) else None
        pause = pause_by_model.get(model) or (
            pause_by_account.get(account) if account else None
        )

        used_percent = (
            counters.get("used_percent")
            if counters and isinstance(counters.get("used_percent"), (int, float))
            and not isinstance(counters.get("used_percent"), bool)
            else None
        )
        remaining_percent = (
            max(0.0, round(100.0 - float(used_percent), 1))
            if used_percent is not None
            else None
        )
        resets_at = (
            (counters or {}).get("resets_at")
            or (pause or {}).get("available_at")
            or (last_error or {}).get("available_at")
        )

        if pause is not None:
            status = "paused"
        elif counters and counters.get("status"):
            status = str(counters["status"])
        elif last_error and last_error.get("health_status") == "paused":
            status = "paused"
        else:
            status = "unknown"

        warning = status in {"exhausted", "near-limit", "paused"}
        if warning and account:
            warned_accounts.add(str(account))

        if remaining_percent is not None:
            pct = int(remaining_percent) if remaining_percent.is_integer() else remaining_percent
            remaining_label = f"{pct}% left"
        elif status == "paused":
            remaining_label = "paused"
        else:
            remaining_label = "unknown"

        warning_detail: str | None = None
        if pause is not None:
            fc = pause.get("failure_class") or "paused"
            reason = pause.get("reason") or pause.get("provider_message") or ""
            warning_detail = f"{fc}: {reason}"[:200] if reason else str(fc)
        elif last_error is not None:
            fc = last_error.get("class") or "limit"
            excerpt = last_error.get("excerpt") or ""
            warning_detail = f"{fc}: {excerpt}"[:200] if excerpt else str(fc)
        elif status == "exhausted":
            warning_detail = "subscription quota exhausted"
        elif status == "near-limit":
            warning_detail = "subscription quota near limit"

        rows.append(
            {
                "model": model,
                "account": account,
                "provider": provider,
                "channel": channel,
                "running_jobs": int(item.get("running_jobs") or 0),
                "used_percent": used_percent,
                "remaining_percent": remaining_percent,
                "remaining_label": remaining_label,
                "resets_at": resets_at,
                "status": status,
                "warning": warning,
                "warning_detail": warning_detail,
            }
        )

    # Warnings first, then running models, then alphabetically.
    rows.sort(
        key=lambda row: (
            0 if row["warning"] else 1,
            -row["running_jobs"],
            row["model"],
        )
    )

    accounts: list[dict[str, Any]] = []
    extra_account_warnings = 0
    for pause in account_pauses:
        if not isinstance(pause, dict) or not pause.get("account"):
            continue
        acct = str(pause["account"])
        if acct not in warned_accounts:
            extra_account_warnings += 1
        accounts.append(
            {
                "account": acct,
                "status": "paused",
                "failure_class": pause.get("failure_class") or "quota-exhausted",
                "resets_at": pause.get("available_at"),
                "models": list(pause.get("models") or []),
                "reason": str(pause.get("reason") or "")[:200] or None,
            }
        )

    warning_count = sum(1 for row in rows if row["warning"]) + extra_account_warnings
    return (
        {
            "models": rows,
            "accounts": accounts,
            "coverage": quota_doc.get(
                "coverage",
                "explicit subscription snapshots and observed cooldowns; unknown is not zero usage",
            ),
        },
        warning_count,
    )


def build_snapshot(
    data_root: Path | str | None = None,
    *,
    project_id: str | None = None,
    root: str | None = None,
    now: datetime | None = None,
    store: WebBoardStore | None = None,
) -> dict[str, Any]:
    """Build the complete read-only status panel payload for one project."""
    moment = now or datetime.now(UTC)
    resolved_root = Path(data_root) if data_root is not None else default_data_root()
    board_store = store or WebBoardStore(resolved_root)
    selected_project, projects = resolve_panel_project(
        board_store, project_id=project_id, root=root
    )
    base_url = _safe_board_url(board_store.data_root)

    project_choices = [
        {
            "project_id": item["project_id"],
            "running_count": int(item.get("running_count") or 0),
            "review_count": int(item.get("review_count") or 0),
            "blocked_count": int(item.get("blocked_count") or 0),
            "queued_count": int(item.get("queued_count") or 0),
        }
        for item in projects
        if isinstance(item, dict) and isinstance(item.get("project_id"), str)
    ]

    if selected_project is None:
        return {
            "schema_version": STATUS_PANEL_SCHEMA,
            "generated_at": moment.isoformat(),
            "poll_interval_seconds": POLL_INTERVAL_SECONDS,
            "stalled_threshold_seconds": STALLED_IDLE_SECONDS,
            "project_id": None,
            "projects": project_choices,
            "board_url": base_url,
            "summary": {
                "project_id": None,
                "running": 0,
                "queued": 0,
                "stalled": 0,
                "needs_review": 0,
                "blocked": 0,
                "quota_warnings": 0,
                "open": 0,
            },
            "jobs": [],
            "attention": {"ready_for_review": [], "blocked": [], "total": 0},
            "quota": {
                "models": [],
                "accounts": [],
                "coverage": "no registered projects",
            },
            "events": [],
        }

    overview = board_store.get_project_overview(selected_project) or {}
    # Both the web board and this adapter consume the same versioned query
    # model. Keep the panel's presentation-specific fields below, but expose
    # its cursor and completion rule from that model.
    query_snapshot = board_store.get_project_snapshot(selected_project)
    counts = overview.get("counts") if isinstance(overview.get("counts"), dict) else {}
    jobs_payload = board_store.get_project_jobs(selected_project, limit=MAX_JOBS) or {}
    review_payload = (
        board_store.get_project_cards(
            selected_project, status="review", limit=MAX_ATTENTION_CARDS
        )
        or {}
    )
    blocked_payload = (
        board_store.get_project_cards(
            selected_project, status="blocked", limit=MAX_ATTENTION_CARDS
        )
        or {}
    )
    events_payload = (
        board_store.get_project_events(selected_project, limit=MAX_EVENTS) or {}
    )

    jobs = [
        _adapt_job(item, base_url=base_url, project_id=selected_project)
        for item in (jobs_payload.get("items") or [])
        if isinstance(item, dict)
    ]
    running_count = sum(1 for item in jobs if item["active"])
    stalled_count = sum(1 for item in jobs if item["stalled"])

    ready_for_review = [
        _adapt_card(item, base_url=base_url, project_id=selected_project)
        for item in (review_payload.get("items") or [])
        if isinstance(item, dict)
    ]
    blocked = [
        _adapt_card(item, base_url=base_url, project_id=selected_project)
        for item in (blocked_payload.get("items") or [])
        if isinstance(item, dict)
    ]

    quota, quota_warnings = _adapt_quota(
        board_store.data_root, selected_project, now=moment
    )

    # Newest events first for the panel timeline.
    raw_events = list(events_payload.get("events") or [])
    raw_events.reverse()
    events = [
        _adapt_event(item, base_url=base_url, project_id=selected_project)
        for item in raw_events[:MAX_EVENTS]
        if isinstance(item, dict)
    ]

    return {
        "schema_version": STATUS_PANEL_SCHEMA,
        "generated_at": moment.isoformat(),
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "stalled_threshold_seconds": STALLED_IDLE_SECONDS,
        "project_id": selected_project,
        "projects": project_choices,
        "board_url": _board_project_url(base_url, selected_project),
        "summary": {
            "project_id": selected_project,
            "running": running_count,
            "queued": int(counts.get("queued") or 0),
            "stalled": stalled_count,
            "needs_review": len(ready_for_review),
            "blocked": len(blocked),
            "quota_warnings": quota_warnings,
            "open": int(counts.get("open") or 0),
        },
        "cursor": int((query_snapshot or {}).get("cursor") or 0),
        "completion": (query_snapshot or {}).get("overview", {}).get("completion"),
        "jobs": jobs,
        "attention": {
            "ready_for_review": ready_for_review,
            "blocked": blocked,
            "total": len(ready_for_review) + len(blocked),
        },
        "quota": quota,
        "events": events,
    }


def render_summary_text(snapshot: dict[str, Any]) -> str:
    """Short plain-text summary for the model and text-only MCP hosts."""
    summary = snapshot.get("summary") or {}
    project_id = summary.get("project_id")
    if not project_id:
        return "Continuity status panel: no registered projects."

    lines = [
        (
            f"[{project_id}] running={summary.get('running', 0)} "
            f"queued={summary.get('queued', 0)} "
            f"stalled={summary.get('stalled', 0)} "
            f"needs-review={summary.get('needs_review', 0)} "
            f"blocked={summary.get('blocked', 0)} "
            f"quota-warnings={summary.get('quota_warnings', 0)}"
        )
    ]

    active_jobs = [item for item in (snapshot.get("jobs") or []) if item.get("active")]
    if active_jobs:
        parts = []
        for item in active_jobs[:3]:
            silent = item.get("silent_seconds")
            silent_txt = f" silent={silent}s" if silent is not None else ""
            parts.append(
                f"{item.get('task_id')} ({item.get('assignee') or '-'}, "
                f"{item.get('model') or '-'}, {item.get('liveness')}{silent_txt})"
            )
        extra = f" +{len(active_jobs) - 3} more" if len(active_jobs) > 3 else ""
        lines.append("Jobs: " + "; ".join(parts) + extra)

    attention = snapshot.get("attention") or {}
    review = attention.get("ready_for_review") or []
    blocked = attention.get("blocked") or []
    if review:
        ids = ", ".join(item["task_id"] for item in review[:4])
        extra = f" +{len(review) - 4}" if len(review) > 4 else ""
        lines.append(f"Needs review: {ids}{extra}")
    if blocked:
        parts = [
            f"{item['task_id']}"
            + (f" ({item['blocked_reason'][:80]})" if item.get("blocked_reason") else "")
            for item in blocked[:3]
        ]
        extra = f" +{len(blocked) - 3}" if len(blocked) > 3 else ""
        lines.append("Blocked: " + "; ".join(parts) + extra)

    warn_models = [
        item for item in ((snapshot.get("quota") or {}).get("models") or [])
        if item.get("warning")
    ]
    if warn_models:
        parts = [
            f"{item['model']} ({item.get('status')}, {item.get('remaining_label')})"
            for item in warn_models[:3]
        ]
        lines.append("Quota warnings: " + "; ".join(parts))

    if snapshot.get("board_url"):
        lines.append(f"Board: {snapshot['board_url']}")

    return "\n".join(lines)


__all__ = [
    "MAX_ATTENTION_CARDS",
    "MAX_EVENTS",
    "MAX_HTML_BYTES",
    "MAX_JOBS",
    "POLL_INTERVAL_SECONDS",
    "STALLED_IDLE_SECONDS",
    "STATUS_PANEL_MIME_TYPE",
    "STATUS_PANEL_SCHEMA",
    "STATUS_PANEL_URI",
    "build_snapshot",
    "load_panel_html",
    "read_resource",
    "render_summary_text",
    "resolve_panel_project",
    "resource_descriptor",
]
