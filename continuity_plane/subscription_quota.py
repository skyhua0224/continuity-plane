"""Explicit subscription quota facts and approved, idle-only session handoffs."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .collaboration_registry import (
    _atomic_write,
    _locked,
    default_data_root,
    project_data_dir,
    _load_ledger,
    _record_change,
    resolve_project,
)
from .runtime_origin import NATIVE_PROVIDERS, PROVIDERS


def _path(data_root, project_id):
    return (
        project_data_dir(Path(data_root or default_data_root()), project_id)
        / "subscription-quota.json"
    )


def _load(path):
    return (
        json.loads(path.read_text())
        if path.exists()
        else {"models": {}, "handoffs": {}}
    )


def record(
    data_root,
    project_id,
    model,
    *,
    used_percent,
    resets_at,
    source,
    official_subscription,
    now=None,
    provider="codex",
    origin=None,
    window_type=None,
    account_id=None,
):
    now = now or datetime.now(UTC)
    if not official_subscription:
        raise ValueError(
            "subscription quota must be explicitly identified; add --official-subscription when this snapshot is the native client's subscription limit. Token/API usage counts are not subscription limits"
        )
    if type(used_percent) not in (int, float) or not 0 <= used_percent <= 100:
        raise ValueError("used-percent must be 0–100")
    until = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
    if (
        not until.tzinfo
        or until <= now
        or not isinstance(source, str)
        or not source.strip()
    ):
        raise ValueError(
            "quota needs a future timezone-bearing reset and an explicit source"
        )
    from .executor_routing import _model_alias
    from .runtime_origin import current, key, require_local

    origin = origin or current(provider)
    require_local(origin, provider)

    if provider != "antigravity":
        model = _model_alias(model)
    item = {
        "model": model,
        "used_percent": used_percent,
        "resets_at": until.isoformat(),
        "observed_at": now.isoformat(),
        "source": source,
        "official_subscription": True,
        "collection_origin": origin,
        **({"account_id": str(account_id)} if account_id else {}),
    }
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        base_identity = key(origin) + ":" + model
        if account_id:
            base_identity += ":account:" + str(account_id)
        identity = base_identity + (":" + str(window_type) if window_type else "")
        previous = doc["models"].get(base_identity, {})
        if window_type:
            item["window_type"] = str(window_type)[:64]
        doc["models"][identity] = item
        if window_type:
            doc["models"][base_identity] = item
        _atomic_write(path, doc)
    status = (
        "exhausted"
        if used_percent >= 100
        else "near-limit"
        if used_percent >= 90
        else "available"
    )
    before = previous.get("used_percent", 0)
    old_status = (
        "exhausted" if before >= 100 else "near-limit" if before >= 90 else "available"
    )
    if status != old_status:
        _record_change(
            Path(data_root or default_data_root()),
            project_id,
            "quota.changed",
            model,
            model=model,
            status=status,
        )
    return item


def observed_windows(text):
    """Normalized quota windows carried in provider stream events."""
    values = []
    for line in str(text).splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        info = event.get("rate_limit_info") or event.get("rateLimitInfo")
        if event.get("type") == "rate_limit_event" and isinstance(info, dict):
            used = info.get("usedPercent", info.get("used_percent", info.get("utilization")))
            reset = info.get("resetsAt") or info.get("resets_at")
            kind = info.get("rateLimitType") or info.get("rate_limit_type")
            if type(used) in (int, float) and reset and kind:
                values.append({"used_percent": float(used), "resets_at": str(reset), "window_type": str(kind)})
        if event.get("type") in {"rate_limits", "rate_limits_updated"}:
            limits = event.get("rate_limits") or event.get("rateLimits") or {}
            for kind in ("primary", "secondary"):
                window = limits.get(kind) if isinstance(limits, dict) else None
                if not isinstance(window, dict):
                    continue
                used = window.get("used_percent", window.get("usedPercent"))
                reset = window.get("resets_at") or window.get("resetsAt")
                if type(used) in (int, float) and reset:
                    values.append({"used_percent": float(used), "resets_at": str(reset), "window_type": kind})
    return values


def _status(item, now):
    observed = datetime.fromisoformat(item["observed_at"])
    reset = datetime.fromisoformat(item["resets_at"])
    if reset <= now:
        return "needs-refresh"
    if item["used_percent"] >= 100:
        return "exhausted"
    if now - observed > timedelta(minutes=15):
        return "needs-refresh"
    return "near-limit" if item["used_percent"] >= 90 else "available"


_ERROR_CLASSES = ("quota-exhausted", "rate-limit", "capacity", "authentication", "billing")
_STATUS_ROWS = 64
_DEFAULT_REPORT_BYTES = 65536


def _one_line(text, limit=160):
    return " ".join(str(text or "").split())[:limit]


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _model_signals(data_root, project_id, now):
    """Running job counts and the newest provider-limit error per model.

    Read-only: dispatch-health files and the bounded job history, plus one
    result file per model for the reset time. Nothing is resumed or reaped.
    """
    from .dispatch_health import _effective_status

    folder = project_data_dir(Path(data_root or default_data_root()), project_id)
    errors, running = {}, {}

    def offer(model, entry):
        old = errors.get(model)
        if model and (old is None or str(entry["at"] or "") > str(old["at"] or "")):
            errors[model] = entry

    health = folder / "dispatch-health"
    for path in sorted(health.glob("*.json")) if health.is_dir() else []:
        item = _read_json(path)
        if not item or item.get("failure_class") not in _ERROR_CLASSES:
            continue
        status, _ = _effective_status(item, now=now)
        entry = {
            "at": item.get("observed_at"),
            "class": item["failure_class"],
            "excerpt": _one_line(
                item.get("provider_message")
                or item.get("reason")
                or item.get("failure_guidance")
            ),
            "available_at": item.get("available_at"),
            "source": "dispatch-health",
            "health_status": status,
            "task_id": item.get("task_id"),
            "job_id": item.get("attempt_id"),
        }
        for model in {item.get("model"), *(item.get("models") or [])}:
            offer(model, entry)
    try:
        from .worker_dispatch import _job_items

        jobs = _job_items(Path(data_root or default_data_root()), project_id)
    except (OSError, ValueError):
        jobs = []
    for item in jobs:
        if not isinstance(item, dict) or not item.get("model"):
            continue
        model = item["model"]
        if (item.get("job_status") or item.get("status")) == "running":
            running[model] = running.get(model, 0) + 1
        if item.get("failure_class") == "stopped" and item.get("job_id"):
            result = _read_json(folder / "worker-jobs" / str(item["job_id"]) / "result.json") or {}
            seen = result.get("observed_limit")
            if isinstance(seen, dict) and seen.get("failure_class") in _ERROR_CLASSES:
                offer(
                    model,
                    {
                        "at": item.get("finished_at") or result.get("finished_at"),
                        "class": seen["failure_class"],
                        "excerpt": _one_line(seen.get("excerpt")),
                        "available_at": seen.get("available_at"),
                        "source": "stopped-job",
                        "task_id": item.get("task_id"),
                        "job_id": item.get("job_id"),
                    },
                )
        if item.get("failure_class") in _ERROR_CLASSES:
            offer(
                model,
                {
                    "at": item.get("finished_at") or item.get("updated_at"),
                    "class": item["failure_class"],
                    "excerpt": _one_line(item.get("reason")),
                    "available_at": None,
                    "source": "job-result",
                    "task_id": item.get("task_id"),
                    "job_id": item.get("job_id"),
                },
            )
    for entry in errors.values():
        if entry["source"] == "job-result" and entry.get("job_id"):
            result = _read_json(folder / "worker-jobs" / str(entry["job_id"]) / "result.json")
            if result:
                entry["available_at"] = result.get("available_at")
                message = result.get("provider_message") or result.get("reason")
                if message:
                    entry["excerpt"] = _one_line(message)
    return running, errors


def _account_readings(data_root, now):
    """Read the owner's configured account quota view without refreshing fresh cache."""
    from . import owner_panel

    root = Path(data_root or default_data_root())
    cached = owner_panel._load(root / owner_panel.CACHE_NAME)
    settings = owner_panel._load(root / owner_panel.SETTINGS_NAME)
    readings = cached.get("quota_readings") or []
    configured_labels = settings.get("quota_labels")
    labels = (
        configured_labels
        if isinstance(configured_labels, dict)
        else cached.get("quota_labels") or {}
    )
    read_at = owner_panel._time(cached.get("quota_read_at"))
    if read_at is None or now - read_at >= timedelta(minutes=30):
        with owner_panel._only_one(root) as mine:
            if mine:
                cached = owner_panel._load(root / owner_panel.CACHE_NAME)
                settings = owner_panel._load(root / owner_panel.SETTINGS_NAME)
                readings = cached.get("quota_readings") or []
                configured_labels = settings.get("quota_labels")
                labels = (
                    configured_labels
                    if isinstance(configured_labels, dict)
                    else cached.get("quota_labels") or {}
                )
                read_at = owner_panel._time(cached.get("quota_read_at"))
                if read_at is None or now - read_at >= timedelta(minutes=30):
                    sources = [
                        item
                        for item in settings.get("quota_sources") or []
                        if isinstance(item, dict) and item.get("label")
                    ]
                    old = {item.get("label"): item for item in readings if isinstance(item, dict)}
                    fresh = []
                    for source in sources:
                        reading = owner_panel._read_source(source, now)
                        previous = old.get(reading.get("label"))
                        fresh.append(
                            previous
                            if not reading.get("windows") and previous and previous.get("windows")
                            else reading
                        )
                    readings = fresh
                    cached.update(quota_readings=readings, quota_read_at=now.isoformat())
                    owner_panel._write(root / owner_panel.CACHE_NAME, cached)
    rows = owner_panel.merge_quota(
        cached.get("quota_recorded") or [], readings, labels, now
    )
    for row in rows:
        for window in row.get("windows") or []:
            observed = owner_panel._time(window.get("observed_at"))
            window["age_seconds"] = max(0, int((now - observed).total_seconds())) if observed else None
    return rows, labels


def model_status(
    data_root, project_id, models, *, now=None, quota_labels=None, account_readings=None
):
    """Per configured model: running jobs, last provider-limit error, counters.

    Wrapper adapters have no subscription counter; their only quota signal is
    an observed provider error, so a missing counter is reported as unknown.
    """
    from .executor_routing import _model_alias

    now = now or datetime.now(UTC)
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    adapters = _read_json(path) if path.exists() else None
    adapters = adapters or {}
    if quota_labels is None:
        account_readings, quota_labels = _account_readings(data_root, now)
    current_accounts = {
        account.get("label")
        for account in account_readings or []
        if account.get("label") and account.get("windows")
    }
    running, errors = _model_signals(data_root, project_id, now)

    def counters_for(name):
        return models.get(name) or models.get(_model_alias(name))

    covered = {c["model"] for c in map(counters_for, adapters) if c is not None}
    names = list(adapters) + sorted(
        ({*running, *errors} | (set(models) - covered)) - set(adapters)
    )
    rows = []
    for name in names[:_STATUS_ROWS]:
        counters = counters_for(name)
        profile = adapters.get(name) if isinstance(adapters.get(name), dict) else {}
        account_label = (
            quota_labels.get(name)
            if name in quota_labels
            else quota_labels.get(profile.get("account"))
            if profile.get("account") in quota_labels
            else None
        )
        if counters is not None:
            try:
                reset = datetime.fromisoformat(
                    str(counters["resets_at"]).replace("Z", "+00:00")
                )
            except (KeyError, ValueError):
                reset = None
            if reset is not None and reset <= now:
                remaining = (
                    f"last reading expired at reset {counters['resets_at']}; "
                    "no current reading"
                )
            else:
                remaining = (
                    f"recorded: {max(0, 100 - counters['used_percent']):.0f}% left, "
                    f"resets {counters['resets_at']}, status {counters['status']}"
                )
        else:
            remaining = (
                f"account reading: see {account_label}"
                if account_label in current_accounts
                else f"no current reading for account {account_label}"
                if account_label
                else "unknown: no subscription counter is recorded for this model"
                + (
                    "; the last provider error is the only signal"
                    if name in errors
                    else " and no provider-limit error was observed"
                )
            )
        rows.append(
            {
                "model": name,
                "configured": name in adapters,
                "provider": profile.get("provider"),
                "official_subscription": bool(profile.get("official_subscription")),
                "account_label": account_label,
                "running_jobs": running.get(name, 0),
                "counters": (
                    {
                        key: counters.get(key)
                        for key in ("used_percent", "resets_at", "observed_at", "status", "source")
                    }
                    if counters is not None
                    else None
                ),
                "remaining_quota": remaining,
                "last_error": errors.get(name),
            }
        )
    return rows


def format_report(value, *, max_output_bytes=_DEFAULT_REPORT_BYTES, now=None):
    now = now or datetime.now(UTC)
    all_models = value.get("model_status", [])
    models = []
    omitted_models = 0
    for row in all_models:
        error = row.get("last_error")
        recent_error = False
        if error and error.get("at"):
            try:
                seen = datetime.fromisoformat(str(error["at"]).replace("Z", "+00:00"))
                recent_error = now - seen <= timedelta(days=7)
            except ValueError:
                recent_error = False
        counters = row.get("counters") or {}
        reset_at = counters.get("resets_at")
        current_counter = False
        if reset_at:
            try:
                current_counter = datetime.fromisoformat(
                    str(reset_at).replace("Z", "+00:00")
                ) > now
            except ValueError:
                current_counter = False
        if row.get("running_jobs") or current_counter or recent_error:
            models.append(row)
        else:
            omitted_models += 1

    row_lines = []
    for row in models:
        error = row.get("last_error")
        last = (
            f"last error {error['at']} {error['class']}"
            + (f" available_at={error['available_at']}" if error.get("available_at") else "")
            + f" ({error['source']}): {error['excerpt'] or 'no provider text stored'}"
            if error
            else "no provider-limit error recorded"
        )
        account = f" account={row['account_label']}" if row.get("account_label") else ""
        row_lines.append(
            f"{row['model']}{account}: running={row['running_jobs']}; quota {row['remaining_quota']}; {last}"
        )
    account_lines = []
    for account in value.get("account_readings", []):
        windows = account.get("windows") or []
        detail = "; ".join(
            f"{window['name']} used={window['used_percent']:g}%"
            + (f" reset={window['resets_at']}" if window.get("resets_at") else "")
            + (
                f" age={window['age_seconds']}s"
                if window.get("age_seconds") is not None
                else " age=unknown"
            )
            for window in windows
        )
        account_lines.append(
            f"account {account['label']}: {detail or account.get('reason') or 'quota unknown'}",
        )
    row_lines = account_lines + row_lines
    lines = []
    omitted_rows = omitted_models
    for item in value.get("handoffs", []):
        row_lines.append(
            f"handoff {item.get('id')}: {item.get('primary_model')} -> {item.get('target_model')} status={item.get('status')}"
        )
    for account in value.get("account_pacing", []):
        row_lines.append(
            f"pace {account['account']}: slack={account['rule']['slack_percent']}%; "
            + ", ".join(
                f"{model['model']} eligible={model['eligible']} headroom={model['headroom']}"
                for model in account["models"]
            )
        )
    coverage = value["coverage"]
    for index, line in enumerate(row_lines):
        candidate = lines + [line]
        remaining = len(row_lines) - index - 1
        reserved_rows = omitted_rows + remaining
        tail = f"\n... {reserved_rows} more rows; use --format json"
        size = len(("\n".join(candidate) + "\n" + coverage + tail + "\n").encode())
        if size > max_output_bytes:
            omitted_rows += 1
        else:
            lines.append(line)
    lines.append(coverage)
    if omitted_rows:
        lines.append(f"... {omitted_rows} more rows; use --format json")
    return "\n".join(lines) + "\n"


def report(data_root, project_id, *, now=None, details=False):
    now = now or datetime.now(UTC)
    doc = _load(_path(data_root, project_id))
    models = {}
    foreign = 0
    from .runtime_origin import current, validate

    for item in doc["models"].values():
        origin = item.get("collection_origin")
        if origin is None or validate(origin) != current(origin["provider"]):
            foreign += 1
            continue
        models[item["model"]] = {**item, "status": _status(item, now)}
    value = {
        "models": models,
        "handoffs": list(doc["handoffs"].values()),
        "coverage": "explicit subscription snapshots only; unknown is not zero usage",
        "other_or_unscoped_origins_ignored": foreign,
    }
    if details:
        value["account_readings"], labels = _account_readings(data_root, now)
        value["model_status"] = model_status(
            data_root,
            project_id,
            models,
            now=now,
            quota_labels=labels,
            account_readings=value["account_readings"],
        )
        from .account_pool import pacing_report

        value["account_pacing"] = pacing_report(data_root, project_id)
        value["coverage"] = (
            "counters are explicit subscription snapshots; last_error is the newest "
            "observed quota/rate-limit/capacity/authentication error per model; "
            "unknown is not zero usage"
        )
    return value


def automatic_available(data_root, project_id, model, *, profile=None, now=None):
    """Native subscription snapshots never govern an unrelated gateway route."""
    if profile is None:
        path = Path(data_root or default_data_root()) / "executor-adapters.json"
        profiles = json.loads(path.read_text()) if path.exists() else {}
        profile = profiles.get(model, {})
    if not profile.get("official_subscription"):
        return True
    from .executor_routing import _model_alias
    from .runtime_origin import current, key

    origin = profile.get("execution_origin")
    if not origin or origin != current(origin["provider"]):
        return False
    quota_model = model if origin["provider"] == "antigravity" else _model_alias(model)
    identity = key(origin) + ":" + quota_model
    from .account_pool import account_id as resolve_account_id

    identity += ":account:" + resolve_account_id(model, profile)
    quota_models = _load(_path(data_root, project_id))["models"]
    item = quota_models.get(identity) or quota_models.get(key(origin) + ":" + quota_model)
    if origin["provider"] == "antigravity" and (
        not item or _status(item, now or datetime.now(UTC)) == "needs-refresh"
    ):
        # agy reads its own windows locally without a model call, so a missing or
        # stale snapshot is refreshed here instead of excluding the adapter.
        try:
            item = refresh(data_root, project_id, model, provider="antigravity")
        except (OSError, ValueError):
            return False
    return bool(
        item
        and item.get("collection_origin") == origin
        and _status(item, now or datetime.now(UTC)) == "available"
    )


def propose(
    data_root, project_id, task_id, primary_model, target_model, *, approval_source=None
):
    ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
    task = next((t for t in ledger["tasks"] if t["task_id"] == task_id), None)
    if not task:
        raise ValueError("task_id does not exist")
    from .delivery_records import scope_hash

    scope = scope_hash(
        task, ledger.get("task_details", {}).get(task_id, {}).get("body", "")
    )
    path = _path(data_root, project_id)
    jobs_path = path.parent / "worker-jobs.json"
    jobs = json.loads(jobs_path.read_text()) if jobs_path.exists() else {}
    previous_job = jobs.get(task_id, {})
    if previous_job.get("model") != primary_model:
        raise ValueError("primary model must match the recorded task session")
    adapters = Path(data_root or default_data_root()) / "executor-adapters.json"
    configured = json.loads(adapters.read_text()) if adapters.exists() else {}
    if target_model not in configured or primary_model == target_model:
        raise ValueError("handoff target must be another configured adapter")
    identity = hashlib.sha256(
        (task_id + scope + previous_job["job_id"] + target_model).encode()
    ).hexdigest()[:20]
    with _locked(path):
        doc = _load(path)
        old = doc["handoffs"].get(identity, {})
        value = {
            **old,
            "id": identity,
            "task_id": task_id,
            "scope_sha256": scope,
            "primary_model": primary_model,
            "target_model": target_model,
            "primary_job": previous_job["job_id"],
            "approved": bool(approval_source),
            "approval_source": approval_source,
            "status": old.get("status", "waiting"),
        }
        if old.get("approved") and not approval_source:
            value["approved"], value["approval_source"] = True, old["approval_source"]
        doc["handoffs"][identity] = value
        _atomic_write(path, doc)
    return value


def return_ready(root, data_root, project_id, handoff_id, *, execute=False):
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        value = doc["handoffs"].get(handoff_id)
        if not value:
            raise ValueError("handoff does not exist")
        if value["status"] == "returned":
            return {**value, "executed": False}
        if not value["approved"]:
            return {**value, "next_action": "request-user-approval", "executed": False}
        ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
        task = next(t for t in ledger["tasks"] if t["task_id"] == value["task_id"])
        from .delivery_records import scope_hash

        if value["scope_sha256"] != scope_hash(
            task,
            ledger.get("task_details", {}).get(task["task_id"], {}).get("body", ""),
        ):
            return {
                **value,
                "next_action": "scope-changed-review-required",
                "executed": False,
            }
        from .worker_dispatch import require_policy_clear

        require_policy_clear(
            data_root, project_id, task["task_id"], value["scope_sha256"]
        )
        if (
            ledger.get("execution_bindings", {}).get(task["task_id"], {}).get("status")
            == "running"
        ):
            return {**value, "next_action": "wait-for-idle", "executed": False}
        from .executor_routing import _model_alias

        quota = report(data_root, project_id)["models"].get(
            _model_alias(value["primary_model"]), {}
        )
        if quota.get("status") != "available":
            return {**value, "next_action": "refresh-primary-quota", "executed": False}
        primary_file = path.parent / "worker-jobs" / value["primary_job"] / "job.json"
        primary = json.loads(primary_file.read_text())
        if quota.get("collection_origin") != primary.get("execution_origin"):
            return {
                **value,
                "next_action": "quota-origin-does-not-match-primary",
                "executed": False,
            }
        if not primary.get("profile", {}).get("official_subscription"):
            return {
                **value,
                "next_action": "adapter-subscription-binding-not-declared",
                "executed": False,
            }
        if not execute:
            return {
                **value,
                "next_action": "resume-approved-primary-session",
                "executed": False,
            }
        from .worker_dispatch import dispatch

        result = dispatch(
            root,
            data_root=data_root,
            project_id=project_id,
            task_id=task["task_id"],
            model=value["primary_model"],
            resume=True,
            resume_job=value["primary_job"],
            background=True,
            handoff={"approval_id": value["id"], "preserve_progress": True},
        )
        value["status"] = "returned"
        value["return_job"] = result["job_id"]
        _atomic_write(path, doc)
        return {**value, "executed": True}


def _adapter_provider(data_root, model):
    """The native client that owns a configured adapter; Codex for unconfigured names."""
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    adapter = (json.loads(path.read_text()) if path.exists() else {}).get(model) or {}
    return adapter.get("profile_provider") or adapter.get("provider") or "codex"


def command(args):
    from .planning_api import render

    render({}, max_output_bytes=args.max_output_bytes)
    if args.quota_action == "export":
        from .account_pool import quota_export

        print(render(quota_export(args.data_root), format="json", max_output_bytes=args.max_output_bytes))
        return 0
    project = resolve_project(args.root, args.data_root)
    project_id = args.project_id or (project or {}).get("project_id")
    if not project_id:
        raise ValueError("registered root or project-id required")
    if args.quota_action == "refresh":
        result = refresh(
            args.data_root,
            project_id,
            args.model,
            executable=args.executable,
            provider=args.provider,
        )
    elif args.quota_action == "tick":
        for model in args.refresh_model:
            provider = _adapter_provider(args.data_root, model)
            refresh(
                args.data_root,
                project_id,
                model,
                executable=args.executable if provider == "codex" else None,
                provider=provider,
            )
        result = {
            "items": [
                advance(
                    args.root,
                    args.data_root,
                    project_id,
                    value["id"],
                    execute=args.execute_approved,
                )
                for value in report(args.data_root, project_id)["handoffs"]
                if value["approved"] and value["status"] != "returned"
            ]
        }
    elif args.quota_action == "record":
        result = record(
            args.data_root,
            project_id,
            args.model,
            used_percent=args.used_percent,
            resets_at=args.resets_at,
            source=args.source,
            official_subscription=args.official_subscription,
            provider=args.provider,
        )
    elif args.quota_action == "handoff":
        result = propose(
            args.data_root,
            project_id,
            args.task_id,
            args.model,
            args.target_model,
            approval_source=args.approval_source,
        )
    elif args.quota_action == "return":
        result = return_ready(
            args.root, args.data_root, project_id, args.handoff_id, execute=args.execute
        )
    else:
        result = report(args.data_root, project_id, details=True)
        if getattr(args, "format", "json") == "text":
            text = format_report(result, max_output_bytes=args.max_output_bytes)
            print(text, end="")
            return 0
    print(render(result, format="json", max_output_bytes=args.max_output_bytes))
    return 0


def register_cli(commands):
    parser = commands.add_parser(
        "quota",
        help="Subscription quota facts; explicit approved handoffs, never infer limits from token counts",
    )
    group = parser.add_subparsers(dest="quota_action", required=True)
    for action in ("record", "report", "handoff", "return", "refresh", "tick", "export"):
        leaf = group.add_parser(action)
        leaf.set_defaults(handler=command)
        leaf.add_argument("--root", default=".")
        leaf.add_argument("--project-id")
        leaf.add_argument("--data-root")
        leaf.add_argument("--max-output-bytes", type=int, default=_DEFAULT_REPORT_BYTES)
        if action in {"record", "handoff", "refresh"}:
            leaf.add_argument("--model", required=True)
        if action == "report":
            leaf.add_argument(
                "--format",
                choices=("json", "text"),
                default="json",
                help="text: bounded account readings, running models, counters and recent provider-limit errors",
            )
        if action == "export":
            leaf.add_argument("--format", choices=("t3",), default="t3")
        if action == "record":
            leaf.add_argument(
                "--provider",
                choices=PROVIDERS,
                required=True,
                help="Querying profile namespace, not a model-name guess",
            )
            leaf.add_argument("--used-percent", required=True, type=float)
            leaf.add_argument("--resets-at", required=True)
            leaf.add_argument("--source", required=True)
            leaf.add_argument("--official-subscription", action="store_true")
        if action == "handoff":
            leaf.add_argument("--task-id", required=True)
            leaf.add_argument("--target-model", required=True)
            leaf.add_argument("--approval-source")
        if action == "return":
            leaf.add_argument("--handoff-id", required=True)
            leaf.add_argument(
                "--execute",
                action="store_true",
                help="Explicitly run an approved return, only when idle and quota is freshly available",
            )
        if action == "refresh":
            leaf.add_argument(
                "--provider",
                choices=NATIVE_PROVIDERS,
                required=True,
                help="Explicit native client; unsupported pollers never fall back to another account",
            )
            leaf.add_argument(
                "--executable",
                help="Override the existing native CLI executable for this read-only quota query",
            )
        if action == "tick":
            leaf.add_argument(
                "--refresh-model",
                action="append",
                default=[],
                help="Native subscription models (Codex or Antigravity adapters) to refresh before evaluating handoffs",
            )
            leaf.add_argument("--executable", help="Codex CLI override; Antigravity adapters use their own executable")
            leaf.add_argument(
                "--execute-approved",
                action="store_true",
                help="Opt in to approved idle-only returns; suitable for a caller-owned timer",
            )


def advance(root, data_root, project_id, handoff_id, *, execute=False):
    path = _path(data_root, project_id)
    with _locked(path):
        doc = _load(path)
        value = doc["handoffs"].get(handoff_id)
        if not value or not value["approved"]:
            return {"executed": False, "next_action": "request-user-approval"}
        if value["status"] == "waiting":
            ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
            if (
                ledger.get("execution_bindings", {})
                .get(value["task_id"], {})
                .get("status")
                == "running"
            ):
                return {**value, "executed": False, "next_action": "wait-for-idle"}
            primary = path.parent / "worker-jobs" / value["primary_job"] / "result.json"
            result = json.loads(primary.read_text()) if primary.exists() else {}
            if not result.get("retryable"):
                return {
                    **value,
                    "executed": False,
                    "next_action": "no-transient-primary-failure",
                }
            task = next(t for t in ledger["tasks"] if t["task_id"] == value["task_id"])
            from .delivery_records import scope_hash

            if value["scope_sha256"] != scope_hash(
                task,
                ledger.get("task_details", {}).get(task["task_id"], {}).get("body", ""),
            ):
                return {
                    **value,
                    "executed": False,
                    "next_action": "scope-changed-review-required",
                }
            if not execute:
                return {
                    **value,
                    "executed": False,
                    "next_action": "dispatch-approved-standby",
                }
            if not automatic_available(data_root, project_id, value["target_model"]):
                return {
                    **value,
                    "executed": False,
                    "next_action": "refresh-standby-quota",
                }
            from .worker_dispatch import dispatch

            launched = dispatch(
                root,
                data_root=data_root,
                project_id=project_id,
                task_id=value["task_id"],
                model=value["target_model"],
                background=True,
                handoff={
                    "previous_job": value["primary_job"],
                    "reason": result.get("failure_class"),
                    "preserve_progress": True,
                },
            )
            value["status"] = "secondary-running"
            value["secondary_job"] = launched["job_id"]
            _atomic_write(path, doc)
            return {**value, "executed": True}
    return return_ready(root, data_root, project_id, handoff_id, execute=execute)


def refresh(
    data_root,
    project_id,
    model,
    *,
    executable=None,
    limits=None,
    limit_id="codex",
    provider="codex",
):
    if provider not in ("codex", "antigravity"):
        raise ValueError(
            "native Claude quota polling is not configured; query usage on the owning machine/profile and record only the observed counters with --provider claude; never substitute a Codex account or transplant private state"
        )
    adapters_file = Path(data_root or default_data_root()) / "executor-adapters.json"
    configured = json.loads(adapters_file.read_text()) if adapters_file.exists() else {}
    adapter = configured.get(model)
    if adapter:
        namespace = adapter.get("profile_provider", adapter["provider"])
        if namespace != provider:
            raise ValueError(
                "adapter belongs to another native profile family; query its owning client rather than a different account"
            )
        from .runtime_origin import require_local

        if not adapter.get("execution_origin"):
            raise ValueError(
                "adapter has no host/profile binding; reconfigure on its owning host"
            )
        require_local(adapter["execution_origin"], provider)
    if provider == "antigravity":
        from .agy_probe import EXECUTABLE, cached_models, model_entry, tightest_window

        # agy-usage, Model quotas (/usage): model labels identify quota groups.
        if not adapter or adapter["provider"] != provider:
            raise ValueError("agy quota refresh requires a configured native antigravity adapter")
        executable = executable or adapter.get("executable") or EXECUTABLE
        label = model_entry(adapter["provider_model"], cached_models(executable))["label"]
        remaining, reset = tightest_window(label, executable)
        return record(
            data_root,
            project_id,
            model,
            used_percent=(1 - remaining) * 100,
            resets_at=reset.isoformat(),
            source="agy-native:/usage",
            official_subscription=True,
            provider=provider,
            origin=adapter["execution_origin"],
        )
    if limits is None:
        from .codex_account_probe import read_limits

        limits = read_limits(executable or "codex")
    bucket = (limits.get("rateLimitsByLimitId") or {}).get(limit_id)
    if bucket is None:
        single = limits.get("rateLimits", {})
        bucket = single if single.get("limitId", "codex") == limit_id else {}
    windows = [
        value
        for value in (bucket.get("primary"), bucket.get("secondary"))
        if isinstance(value, dict)
    ]
    windows = [
        w
        for w in windows
        if type(w.get("usedPercent")) in (int, float)
        and type(w.get("resetsAt")) in (int, float)
        and w["resetsAt"] > datetime.now(UTC).timestamp()
    ]
    if not windows:
        raise ValueError(
            "native account did not return a usable subscription quota window"
        )
    window = max(windows, key=lambda w: w["usedPercent"])
    return record(
        data_root,
        project_id,
        model,
        used_percent=window["usedPercent"],
        resets_at=datetime.fromtimestamp(window["resetsAt"], UTC).isoformat(),
        source="codex-native:account/rateLimits/read",
        official_subscription=True,
        origin=limits.get("collection_origin"),
    )
