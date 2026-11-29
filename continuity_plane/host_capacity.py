"""Operator-declared, host-local capacity across registered projects."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .channel_capacity import (
    channel_of,
    load_profiles,
    normalize_limits_dict,
    normalize_remove_limit_key,
    validate_channel,
)
from .collaboration_registry import _atomic_write, _locked, _now, default_data_root


SCHEMA = "context.host-capacity/v1alpha1"
_SAFE_JOB_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def path(data_root=None):
    return Path(data_root or default_data_root()) / "host-capacity.json"


def load(data_root=None):
    target = path(data_root)
    try:
        value = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    except (OSError, ValueError) as exc:
        raise ValueError("host capacity configuration is unreadable") from exc
    if not value:
        return {
            "schema_version": SCHEMA,
            "limits": {},
            "enabled": False,
            "authority": "operator-declared host capacity; not native account quota",
        }
    if value.get("schema_version") != SCHEMA or not isinstance(
        value.get("limits"), dict
    ):
        raise ValueError("host capacity configuration schema is unsupported")
    return value


def set_limits(data_root, limits=None, *, remove=()):
    normalized = normalize_limits_dict(
        {} if limits is None else limits, allow_total=True
    )
    removed = [normalize_remove_limit_key(k) for k in (remove or ())]
    if not normalized and not removed:
        raise ValueError("supply at least one host limit to set or remove")
    target = path(data_root)
    with _locked(target):
        current = load(data_root)
        merged = {**current.get("limits", {}), **normalized}
        for key in removed:
            merged.pop(key, None)
        document = {
            **current,
            "schema_version": SCHEMA,
            "limits": merged,
            "enabled": bool(merged),
            "updated_at": _now(),
            "authority": "operator-declared host capacity; not native account quota",
        }
        _atomic_write(target, document)
    return usage(data_root)


def _resolve_reservation_identity(project_dir: Path, task_id: str, reservation: dict, profiles: dict, jobs_index_cache: dict):
    job_id = reservation.get("job_id")
    model = reservation.get("model")
    raw_channel = reservation.get("channel")
    job_profile = None
    if (not model or not raw_channel) and isinstance(job_id, str) and _SAFE_JOB_ID_RE.fullmatch(job_id):
        try:
            job_doc = json.loads((project_dir / "worker-jobs" / job_id / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            job_doc = {}
        if isinstance(job_doc, dict):
            model = model or job_doc.get("model")
            if isinstance(job_doc.get("profile"), dict):
                job_profile = job_doc["profile"]
    if not model:
        pid = project_dir.name
        if pid not in jobs_index_cache:
            try:
                raw_idx = json.loads((project_dir / "worker-jobs.json").read_text(encoding="utf-8"))
                jobs_index_cache[pid] = raw_idx if isinstance(raw_idx, dict) else {}
            except (OSError, ValueError):
                jobs_index_cache[pid] = {}
        entry = jobs_index_cache[pid].get(task_id)
        if isinstance(entry, dict):
            model = entry.get("model")
            raw_channel = raw_channel or entry.get("channel")
    if isinstance(raw_channel, str) and raw_channel:
        try:
            channel = validate_channel(raw_channel)
        except ValueError:
            channel = "other"
    else:
        prof = (
            job_profile
            or (profiles.get(model) if model and model in profiles else None)
            or {"provider": reservation.get("client"), "model": model}
        )
        channel = channel_of(prof, fallback_model=model)
    return model, channel


def _live_host_reservations(data_root):
    root = Path(data_root or default_data_root())
    from .controller_lease import _boot_fingerprint, _boot_started_at, _host_fingerprint

    current_host = _host_fingerprint()
    current_boot = _boot_fingerprint()
    boot_started_at = _boot_started_at()
    profiles = load_profiles(root)
    jobs_index_cache: dict[str, dict] = {}
    rows = []
    projects = root / "projects"
    if not projects.is_dir():
        return rows
    for context_path in sorted(projects.glob("*/project-context.json")):
        try:
            document = json.loads(context_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        project_id = context_path.parent.name
        for task_id, reservation in document.get("dispatch_reservations", {}).items():
            if not isinstance(reservation, dict):
                continue
            if reservation.get("host_sha256") != current_host:
                continue
            if (
                reservation.get("boot_sha256")
                and current_boot
                and reservation["boot_sha256"] != current_boot
            ):
                continue
            if (
                not reservation.get("boot_sha256")
                and boot_started_at is not None
                and reservation.get("reserved_at", 0) < boot_started_at
            ):
                continue
            job_id = reservation.get("job_id")
            if isinstance(job_id, str) and _SAFE_JOB_ID_RE.fullmatch(job_id):
                try:
                    result = json.loads(
                        (context_path.parent / "worker-jobs" / job_id / "result.json").read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    result = {}
                if isinstance(result, dict) and result.get("status"):
                    continue
            model, channel = _resolve_reservation_identity(
                context_path.parent, task_id, reservation, profiles, jobs_index_cache
            )
            rows.append(
                {
                    "project_id": project_id,
                    "task_id": task_id,
                    "client": reservation.get("client"),
                    "channel": channel,
                    "model": model,
                    "origin": reservation.get("origin"),
                    "job_id": job_id,
                    "state": "unknown"
                    if reservation.get("boot_sha256") != current_boot
                    else "live-or-unknown",
                }
            )
    return rows


def _limit_kind(key: str) -> str:
    if key == "total":
        return "total"
    if key.startswith("channel:"):
        return "channel"
    if key.startswith("model:"):
        return "model"
    return "client"


def usage(data_root=None):
    document = load(data_root)
    rows = _live_host_reservations(data_root)
    counts: dict[str, int] = {}
    channel_counts: dict[str, int] = {}
    model_counts: dict[str, int] = {}
    for row in rows:
        client = row.get("client")
        if client:
            counts[client] = counts.get(client, 0) + 1
        channel = row.get("channel")
        if channel:
            channel_counts[channel] = channel_counts.get(channel, 0) + 1
            counts[f"channel:{channel}"] = channel_counts[channel]
        model = row.get("model")
        if model:
            model_counts[model] = model_counts.get(model, 0) + 1
            counts[f"model:{model}"] = model_counts[model]
    counts["total"] = len(rows)
    capacity = []
    for key, limit in sorted(document.get("limits", {}).items()):
        count = counts.get(key, 0)
        kind = _limit_kind(key)
        entry = {
            "client": key,
            "kind": kind,
            "limit": limit,
            "count": count,
            "remaining": max(0, limit - count),
            "full": count >= limit,
        }
        if kind == "channel":
            entry["channel"] = key.removeprefix("channel:")
        elif kind == "model":
            entry["model"] = key.removeprefix("model:")
        capacity.append(entry)
    return {
        "schema_version": SCHEMA,
        "enabled": bool(document.get("enabled")),
        "limits": document.get("limits", {}),
        "counts": counts,
        "channel_counts": dict(sorted(channel_counts.items())),
        "model_counts": dict(sorted(model_counts.items())),
        "capacity": capacity,
        "scope": "one local data root, current host, all registered projects, client family / channel / model",
        "authority": "operator declaration plus local reservations; not native account authentication or quota",
        "reservations": rows,
    }


def _projects_clause(rows: list[dict]) -> str:
    by_project: dict[str, int] = {}
    for row in rows:
        pid = row.get("project_id")
        if pid:
            by_project[pid] = by_project.get(pid, 0) + 1
    if not by_project:
        return ""
    return "; active_by_project=" + ",".join(
        f"{pid}:{cnt}" for pid, cnt in sorted(by_project.items())
    )


def enforce(
    data_root,
    client,
    *,
    channel=None,
    model=None,
    project_id=None,
    exclude=(None, None),
):
    document = load(data_root)
    limits = document.get("limits", {})
    if not document.get("enabled") or not limits:
        return None
    current = usage(data_root)
    active_rows = [
        row
        for row in current["reservations"]
        if (row.get("project_id"), row.get("task_id")) != exclude
    ]
    pid_flag = f" --project-id {project_id}" if project_id else ""
    for family in ("total", client):
        limit = limits.get(family)
        matching = [
            row
            for row in active_rows
            if family == "total" or row.get("client") == family
        ]
        count = len(matching)
        if limit is not None and count >= limit:
            raise ValueError(
                f"host-wide {family} dispatch capacity is full ({count}/{limit}); "
                "scope=current-host+all-projects"
                + _projects_clause(matching)
                + f". Wait for a live attempt, enqueue with --enqueue, inspect with continuity controller status{pid_flag}, or reconcile stale reservations."
            )
    if channel:
        ch_key = f"channel:{channel}"
        ch_limit = limits.get(ch_key)
        if ch_limit is not None:
            matching = [row for row in active_rows if row.get("channel") == channel]
            count = len(matching)
            if count >= ch_limit:
                raise ValueError(
                    f"host-wide channel:{channel} dispatch capacity is full ({count}/{ch_limit}); "
                    f"model={model or 'unknown'}; scope=current-host+all-projects+channel"
                    + _projects_clause(matching)
                    + f". Next: pass --enqueue to wait in the queue, inspect live runs with continuity controller status{pid_flag}, or adjust with continuity controller host-capacity{pid_flag} --channel-limit {channel}=N."
                )
    if model:
        m_key = f"model:{model}"
        m_limit = limits.get(m_key)
        if m_limit is not None:
            matching = [row for row in active_rows if row.get("model") == model]
            count = len(matching)
            if count >= m_limit:
                raise ValueError(
                    f"host-wide model:{model} dispatch capacity is full ({count}/{m_limit}); "
                    f"channel={channel or 'unknown'}; scope=current-host+all-projects+model"
                    + _projects_clause(matching)
                    + f". Next: pass --enqueue to wait in the queue, choose another model in channel {channel or 'other'}, inspect live runs with continuity controller status{pid_flag}, or adjust with continuity controller host-capacity{pid_flag} --model-limit {model}=N."
                )
    return current
