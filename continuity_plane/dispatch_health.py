"""Observed origin/model or account cooldown, not native account quota polling."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re

from .collaboration_registry import (
    _atomic_write,
    _load,
    _locked,
    _record_change,
    default_data_root,
    project_data_dir,
)
from .runtime_origin import PROVIDERS, current, key, require_local, validate

_ACCOUNT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_TOKEN_LIKE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[0-9A-Z]{12,})"
)

PROBE_TURN = timedelta(minutes=5)


def _now():
    return datetime.now(UTC)


def validate_account(account):
    from .vocabulary_memory import _SECRET_RE

    if (
        not isinstance(account, str)
        or not _ACCOUNT_RE.fullmatch(account)
        or _SECRET_RE.search(account)
        or _TOKEN_LIKE_RE.fullmatch(account)
    ):
        raise ValueError(
            "account must be an opaque label (1–64 letters, digits, underscores, dots or hyphens), not credentials or an email address"
        )
    return account


def _profiles(data_root):
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _adapter_account(data_root, model, account=None):
    if account is not None:
        return validate_account(account) if account != "" else None
    if not model:
        return None
    profile = _profiles(data_root).get(model) or {}
    if profile.get("account_home"):
        from .account_pool import account_id

        return account_id(model, profile)
    configured = profile.get("account")
    return configured if isinstance(configured, str) and configured else None


def _account_models(data_root, account):
    if not account:
        return []
    return sorted(
        name
        for name, profile in _profiles(data_root).items()
        if isinstance(profile, dict) and (
            profile.get("account") == account
            or (profile.get("account_home") and _adapter_account(data_root, name) == account)
        )
    )


def _path(data_root, project_id, origin, model):
    from .executor_routing import _model_alias
    from .controller_memory import sha

    return (
        project_data_dir(data_root, project_id)
        / "dispatch-health"
        / (sha({"origin": key(origin), "model": _model_alias(model)}) + ".json")
    )


def _account_path(data_root, project_id, origin, account):
    from .controller_memory import sha

    return (
        project_data_dir(data_root, project_id)
        / "dispatch-health"
        / (
            sha(
                {
                    "host_sha256": validate(origin)["host_sha256"],
                    "account": validate_account(account),
                }
            )
            + ".json"
        )
    )


def _parse_reset(until):
    if not until:
        return None, False
    try:
        expires = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
    except ValueError:
        return None, True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires, False


def _auto_resume_if_due(data_root, project_id, path, item, *, now):
    if not item or item.get("status") != "paused":
        return item
    expires, invalid = _parse_reset(item.get("available_at"))
    if invalid or expires is None or expires > now:
        return item
    resumed_event = None
    updated = item
    with _locked(path):
        current_item = _load(path) or item
        if current_item.get("status") != "paused":
            return current_item
        current_expires, current_invalid = _parse_reset(current_item.get("available_at"))
        if current_invalid or current_expires is None or current_expires > now:
            return current_item
        until = str(current_item["available_at"])
        scope_label = (
            f"account {current_item['account']}"
            if current_item.get("account")
            else f"model {current_item.get('model')}"
        )
        original = (
            current_item.get("provider_message")
            or current_item.get("reason")
            or current_item.get("failure_guidance")
            or current_item.get("failure_class")
            or "not-recorded"
        )
        resume_reason = (
            f"automatic resume after reset {until} for {scope_label} "
            f"(previous {current_item.get('failure_class')}: {str(original)[:300]})"
        )
        resumed_at = now.isoformat()
        updated = {
            **current_item,
            "status": "expired",
            "resumed_at": resumed_at,
            "resume_reason": resume_reason,
        }
        _atomic_write(path, updated)
        resumed_event = (current_item, until, resumed_at, resume_reason)
    if resumed_event is not None:
        current_item, until, resumed_at, resume_reason = resumed_event
        fields = {
            "event_id": (
                f"dispatch-health-resumed:{path.stem}:"
                f"{current_item.get('observed_at') or until}"
            ),
            "health_id": path.stem,
            "failure_class": current_item.get("failure_class"),
            "available_at": until,
            "resumed_at": resumed_at,
            "reason": resume_reason,
            "previous_reason": current_item.get("reason"),
            "provider": (current_item.get("origin") or {}).get("provider"),
            "model": current_item.get("model"),
        }
        if current_item.get("account"):
            fields["account"] = current_item["account"]
            models = (
                _account_models(data_root, current_item["account"])
                or current_item.get("models")
                or []
            )
            if models:
                fields["models"] = models
        if current_item.get("attempt_id"):
            fields["attempt_id"] = current_item["attempt_id"]
        try:
            _record_change(
                Path(data_root or default_data_root()),
                project_id,
                "dispatch.health-resumed",
                current_item.get("task_id"),
                **fields,
            )
        except OSError:
            pass
    return updated


def record(
    data_root,
    project_id,
    origin,
    model,
    failure,
    *,
    task_id=None,
    attempt_id=None,
    account=None,
    now=None,
):
    if failure.get("failure_class") not in {
        "quota-exhausted",
        "rate-limit",
        "capacity",
        "billing",
        "gateway",
    }:
        return None
    require_local(origin, origin["provider"])
    resolved_account = (
        (_adapter_account(data_root, model, account) or (model if failure["failure_class"] == "billing" else None))
        if failure["failure_class"] == "billing"
        or (failure["failure_class"] == "quota-exhausted" and failure.get("scope", "account") == "account")
        else None
    )
    path = (
        _account_path(data_root, project_id, origin, resolved_account)
        if resolved_account
        else _path(data_root, project_id, origin, model)
    )
    models = _account_models(data_root, resolved_account) if resolved_account else None
    if resolved_account and model and model not in models:
        models = sorted({*models, model})
    observed_at = (now or _now()).isoformat()
    provider_message = failure.get("provider_message") or failure.get("error_excerpt")
    if not provider_message and failure.get("output_tail"):
        from .retry_policy import provider_error_text

        extracted = provider_error_text(str(failure["output_tail"])).strip()
        if extracted:
            provider_message = extracted[-500:]
    with _locked(path):
        previous = _load(path) or {}
        item = {
            "failure_class": failure["failure_class"],
            "available_at": failure.get("available_at"),
            "origin": origin,
            "model": model,
            **(
                {"account": resolved_account, "models": models}
                if resolved_account
                else {}
            ),
            **(
                {"provider_message": provider_message}
                if provider_message
                else {}
            ),
            "basis": "observed worker error; no subscription query",
            "reason": failure.get("reason")
            or provider_message
            or failure.get("guidance"),
            "failure_guidance": failure.get("guidance"),
            "task_id": task_id,
            "attempt_id": attempt_id,
            "observed_at": observed_at,
            "status": "paused",
        }
        if failure.get("failure_class") in {"rate-limit", "capacity", "gateway"}:
            cutoff = (now or _now()).timestamp() - 600
            history = [
                row for row in previous.get("channel_recent", [])
                if isinstance(row, dict)
                and (_parse_reset(row.get("at"))[0] is not None)
                and _parse_reset(row.get("at"))[0].timestamp() >= cutoff
            ]
            history.append({"at": observed_at, "fault": True})
            history = history[-100:]
            failures = sum(bool(row.get("fault")) for row in history)
            active = len(history) >= 5 and failures / len(history) >= 0.6
            item.update(
                channel_recent=history,
                breaker_active=active,
                breaker_reason=f"provider faults {failures}/{len(history)} in 10m (threshold >=3/5)",
                next_probe_at=((now or _now()) + timedelta(seconds=60)).isoformat() if active else None,
                probe_state="cooldown" if active else None,
            )
        _atomic_write(path, item)
    return item


def record_success(data_root, project_id, origin, model):
    """Append a successful request; it closes an open breaker.

    A channel without a recorded fault stays unlisted.
    """
    path = _path(data_root, project_id, origin, model)
    if not path.exists():
        return None
    now = _now()
    with _locked(path):
        item = _load(path)
        if not item:
            return None
        history = [
            row for row in item.get("channel_recent", [])
            if isinstance(row, dict)
            and (_parse_reset(row.get("at"))[0] is not None)
            and _parse_reset(row.get("at"))[0].timestamp() >= now.timestamp() - 600
        ]
        if item.get("breaker_active"):
            # The channel works again: earlier faults must not keep it closed.
            history = []
            item.update(
                breaker_active=False,
                breaker_reason=None,
                next_probe_at=None,
                probe_state="recovered",
            )
        history.append({"at": now.isoformat(), "fault": False})
        item["channel_recent"] = history[-100:]
        _atomic_write(path, item)
    return item


def _refuse_open_breaker(channel, now) -> None:
    if not channel.get("breaker_active"):
        return
    next_probe, _ = _parse_reset(channel.get("next_probe_at"))
    # An unreadable time must not close a channel for good.
    if next_probe is not None and next_probe > now:
        raise ValueError(
            f"channel breaker open; {channel.get('breaker_reason')}; "
            f"next probe at {channel.get('next_probe_at')}"
        )


def claim_probe(data_root, project_id, origin, model, *, now=None) -> bool:
    """Take the one probe of an open breaker for a dispatch that is starting.

    Availability checks and previews only read. A probe that never reports back
    (killed worker, restarted host) gives up its turn after PROBE_TURN.
    """
    path = _path(data_root, project_id, origin, model)
    if not path.exists():
        return False
    now = now or _now()
    with _locked(path):
        channel = _load(path) or {}
        if not channel.get("breaker_active"):
            return False
        _refuse_open_breaker(channel, now)
        channel.update(
            probe_state="inflight", next_probe_at=(now + PROBE_TURN).isoformat()
        )
        _atomic_write(path, channel)
    return True


def require_available(
    data_root,
    project_id,
    origin,
    model,
    *,
    account=None,
    now=None,
):
    require_local(origin, origin["provider"])
    now = now or _now()
    _refuse_open_breaker(_load(_path(data_root, project_id, origin, model)) or {}, now)
    resolved_account = _adapter_account(data_root, model, account) or model
    paths = []
    if resolved_account:
        paths.append(_account_path(data_root, project_id, origin, resolved_account))
    paths.append(_path(data_root, project_id, origin, model))
    for path in paths:
        item = _load(path)
        if not item:
            continue
        if item.get("account"):
            observed_origin = item.get("origin") or {}
            if validate(observed_origin)["host_sha256"] != validate(origin)["host_sha256"]:
                continue
        item = _auto_resume_if_due(data_root, project_id, path, item, now=now)
        if item.get("status") != "paused":
            continue
        until = item.get("available_at")
        # Unknown rate-limit/capacity resets get no invented indefinite quota claim.
        if not until and item["failure_class"] not in {"quota-exhausted", "billing"}:
            continue
        scope_prefix = (
            f"origin/model dispatch paused (account={item['account']}): "
            if item.get("account")
            else "origin/model dispatch paused: "
        )
        account_detail = f"; account={item['account']}" if item.get("account") else ""
        alternatives = []
        target_profile = (_profiles(data_root).get(model) or {})
        target_provider_model = target_profile.get("provider_model") or model
        for candidate_model, candidate in _profiles(data_root).items():
            if not isinstance(candidate, dict) or candidate_model == model:
                continue
            if (candidate.get("provider_model") or candidate_model) != target_provider_model:
                continue
            candidate_account = candidate.get("account") or candidate_model
            if candidate_account == (item.get("account") or resolved_account):
                continue
            try:
                candidate_origin = candidate.get("execution_origin")
                candidate_health_account = _adapter_account(data_root, candidate_model) or candidate_model
                candidate_paths = [
                    _account_path(data_root, project_id, candidate_origin, candidate_health_account),
                    _path(data_root, project_id, candidate_origin, candidate_model),
                ]
                unavailable = False
                for candidate_path in candidate_paths:
                    candidate_item = _load(candidate_path)
                    if candidate_item and _effective_status(candidate_item, now=now)[1]:
                        unavailable = True
                        break
                if unavailable:
                    continue
                from .account_pool import account_id as resolve_account_id, require_available as require_pool_available

                require_pool_available(data_root, resolve_account_id(candidate_model, candidate))
            except (TypeError, ValueError):
                continue
            alternatives.append(str(candidate.get("account") or candidate_model))
        raise ValueError(
            scope_prefix
            + item["failure_class"]
            + account_detail
            + "; reset="
            + str(until or "unknown")
            + "; reason="
            + str(item.get("reason") or item.get("basis") or "not-recorded")
            + "; free alternatives="
            + (", ".join(sorted(set(alternatives))) if alternatives else "none")
            + "; task="
            + str(item.get("task_id") or "unknown")
            + "; inspect the original attempt; use dispatch-health clear with a recorded reason after reconciliation"
        )


def is_available(
    data_root,
    project_id,
    origin,
    model,
    *,
    account=None,
    now=None,
):
    if not origin or not isinstance(origin, dict) or not origin.get("provider"):
        return False
    try:
        require_available(
            data_root,
            project_id,
            origin,
            model,
            account=account,
            now=now,
        )
    except ValueError:
        return False
    return True


def _effective_status(item, *, now=None):
    if item.get("status") != "paused":
        return item.get("status"), False
    expires, invalid = _parse_reset(item.get("available_at"))
    if invalid:
        return "paused-invalid-reset", True
    if expires is None:
        paused = item.get("failure_class") in {"quota-exhausted", "billing"}
        return ("paused" if paused else "observed-no-reset"), paused
    if expires <= (now or _now()):
        return "expired", False
    return "paused", True


def _is_local_item(item, origin=None):
    observed_origin = item.get("origin") or {}
    if item.get("account"):
        try:
            host = (
                validate(origin)["host_sha256"]
                if origin is not None
                else current(observed_origin.get("provider") or "custom")["host_sha256"]
            )
            return validate(observed_origin)["host_sha256"] == host
        except ValueError:
            return False
    try:
        require_local(observed_origin, observed_origin.get("provider"))
    except ValueError:
        return False
    return True


def clear(
    data_root,
    project_id,
    origin,
    model,
    reason,
    *,
    all_matching=False,
    account=None,
):
    from .project_context import _text
    from .executor_routing import _model_alias

    _text(reason, "availability reconciliation reason", 2048)
    explicit_account = validate_account(account) if account else None
    resolved_account = explicit_account or _adapter_account(data_root, model)
    if not model and not explicit_account:
        raise ValueError("dispatch-health clear requires --model or --account")
    if origin is not None:
        require_local(origin, origin["provider"])
        paths = []
        if resolved_account:
            paths.append(_account_path(data_root, project_id, origin, resolved_account))
        if model:
            paths.append(_path(data_root, project_id, origin, model))
        elif explicit_account and all_matching:
            for member_model in _account_models(data_root, explicit_account):
                paths.append(_path(data_root, project_id, origin, member_model))
    else:
        folder = project_data_dir(data_root, project_id) / "dispatch-health"
        paths = sorted(folder.glob("*.json")) if folder.exists() else []
    account_members = (
        {_model_alias(m) for m in _account_models(data_root, explicit_account)}
        if explicit_account
        else set()
    )
    matches = []
    seen = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        item = _load(path)
        if not item or not _is_local_item(item, origin=origin):
            continue
        item_model = _model_alias(item.get("model") or "") if item.get("model") else None
        if explicit_account and not model:
            matched = item.get("account") == explicit_account or (
                all_matching and not item.get("account") and item_model in account_members
            )
        else:
            matched = (bool(model) and item_model == _model_alias(model)) or (
                bool(resolved_account) and item.get("account") == resolved_account
            )
        if matched:
            matches.append((path, item))
    if not matches:
        raise ValueError("no observed cooldown matches this model/provider scope")
    if len(matches) > 1 and not all_matching:
        per_model_origins = {
            key(item["origin"])
            for _, item in matches
            if not item.get("account") and item.get("origin")
        }
        if origin is None and len(per_model_origins) > 1:
            raise ValueError(
                "multiple origin/provider cooldowns match this model; add --provider to choose one or --all-matching"
            )
    cleared = []
    for path, item in matches:
        with _locked(path):
            current_item = _load(path) or item
            current_item.update(status="manually-reconciled", reason=reason)
            if current_item.get("breaker_active"):
                current_item.update(
                    breaker_active=False,
                    breaker_reason=None,
                    next_probe_at=None,
                    probe_state=None,
                    channel_recent=[],
                )
            _atomic_write(path, current_item)
        cleared.append(
            {
                "health_id": path.stem,
                "model": current_item.get("model"),
                **(
                    {"account": current_item["account"]}
                    if current_item.get("account")
                    else {}
                ),
                "provider": (current_item.get("origin") or {}).get("provider"),
            }
        )
    return {
        "status": "reconciled",
        "cleared": cleared,
        "account_query": False,
        "scope": (
            "exact observed account/origin/model records"
            if any(c.get("account") for c in cleared)
            else "exact observed origin/model records"
        ),
    }


def show(data_root, project_id, *, now=None):
    now = now or _now()
    folder = project_data_dir(data_root, project_id) / "dispatch-health"
    rows = []
    if folder.exists():
        for path in sorted(folder.glob("*.json")):
            value = _load(path)
            if value:
                if _is_local_item(value):
                    value = _auto_resume_if_due(
                        data_root, project_id, path, value, now=now
                    )
                effective, paused = _effective_status(value, now=now)
                account = value.get("account")
                models = (
                    _account_models(data_root, account) or value.get("models")
                    if account
                    else None
                )
                rows.append(
                    {
                        "health_id": path.stem,
                        "model": value.get("model"),
                        **({"account": account, "models": models} if account else {}),
                        "provider": (value.get("origin") or {}).get("provider"),
                        "failure_class": value.get("failure_class"),
                        "breaker_active": bool(value.get("breaker_active")),
                        "breaker_reason": value.get("breaker_reason"),
                        "next_probe_at": value.get("next_probe_at"),
                        "probe_state": value.get("probe_state"),
                        "recent_request_count": len(value.get("channel_recent", [])),
                        "recent_provider_fault_count": sum(
                            bool(row.get("fault"))
                            for row in value.get("channel_recent", [])
                            if isinstance(row, dict)
                        ),
                        "available_at": value.get("available_at"),
                        "status": effective,
                        "recorded_status": value.get("status"),
                        "effective_paused": paused,
                        **(
                            {
                                "resumed_at": value.get("resumed_at"),
                                "resume_reason": value.get("resume_reason"),
                            }
                            if value.get("resumed_at") or value.get("resume_reason")
                            else {}
                        ),
                        "basis": value.get("basis"),
                        "reason": value.get("reason"),
                        "explanation": value.get("resume_reason")
                        or value.get("reason")
                        or value.get("failure_guidance")
                        or "No provider detail was stored with this observed cooldown.",
                        "failure_guidance": value.get("failure_guidance"),
                        "task_id": value.get("task_id"),
                        "attempt_id": value.get("attempt_id"),
                        "observed_at": value.get("observed_at"),
                        "scope": (
                            "project data root + host + account"
                            if account
                            else "project data root + host/profile + model"
                        ),
                        "clear_command": (
                            "continuity dispatch-health clear --project-id "
                            + project_id
                            + (
                                " --account " + str(account)
                                if account
                                else (
                                    " --provider "
                                    + str(
                                        (value.get("origin") or {}).get("provider")
                                        or "custom"
                                    )
                                    + " --model "
                                    + str(value.get("model") or "")
                                )
                            )
                            + " --reason <reason>"
                        ),
                    }
                )
    from .disk_headroom import current as disk_headroom, observe as observe_disk_headroom

    status = disk_headroom(Path(data_root or default_data_root()) / "work", data_root)
    observe_disk_headroom(data_root, project_id, status)
    return {
        "status": "local-observed",
        "items": rows,
        "native_account_query": False,
        "disk_headroom": status,
    }


def register_cli(commands):
    parser = commands.add_parser(
        "dispatch-health",
        help="Observed worker cooldowns; no account quota polling",
    )
    leaves = parser.add_subparsers(dest="health_action", required=True)
    for action in ("show", "clear"):
        leaf = leaves.add_parser(action)
        leaf.add_argument("--project-id", required=True)
        leaf.add_argument("--data-root")
        leaf.add_argument("--format", choices=("brief", "json"), default="brief")
        leaf.add_argument("--max-output-bytes", type=int, default=4096)
        if action == "clear":
            leaf.add_argument("--provider", choices=PROVIDERS)
            leaf.add_argument("--model")
            leaf.add_argument(
                "--account",
                help="Opaque account label declared on adapters with worker configure --account",
            )
            leaf.add_argument("--reason", required=True)
            leaf.add_argument("--all-matching", action="store_true")
        leaf.set_defaults(handler=command, health_action=action)


def command(args):
    from .planning_api import render

    if args.health_action == "show":
        value = show(args.data_root, args.project_id)
    else:
        value = clear(
            args.data_root,
            args.project_id,
            current(args.provider) if args.provider else None,
            args.model,
            args.reason,
            all_matching=args.all_matching,
            account=args.account,
        )
    print(render(value, format=args.format, max_output_bytes=args.max_output_bytes))
    return 0
