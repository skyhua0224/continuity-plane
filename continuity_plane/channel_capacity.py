"""Channel attribution, limit parsing, and cross-project host channel visibility."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .collaboration_registry import _load, default_data_root
from .runtime_origin import PROVIDERS

_CHANNEL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_MODEL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_CLAUDE_FAMILY_RE = re.compile(r"(?:^|[/_.-])(?:claude|sonnet|opus|haiku)(?:$|[0-9/_.-])")
_GLM_RE = re.compile(r"(?:^|[/_.-])glm(?:$|[0-9/_.-])")
_GPT_FAMILY_RE = re.compile(
    r"(?:^|[/_.-])(?:sol|astra|terra|luna|codex-mini|o1|o3|o4)(?:$|[0-9/_.-])"
)


def validate_channel(channel: str) -> str:
    from .dispatch_health import _TOKEN_LIKE_RE
    from .vocabulary_memory import _SECRET_RE

    if not isinstance(channel, str):
        raise ValueError(
            "channel must be a short label (1–64 letters, digits, underscores, dots or hyphens, e.g. gpt, glm, deepseek, grok, gemini, agclaude, claude), not credentials or an email address"
        )
    normalized = channel.lower()
    if (
        not _CHANNEL_RE.fullmatch(normalized)
        or _SECRET_RE.search(channel)
        or _TOKEN_LIKE_RE.fullmatch(channel)
    ):
        raise ValueError(
            "channel must be a short label (1–64 letters, digits, underscores, dots or hyphens, e.g. gpt, glm, deepseek, grok, gemini, agclaude, claude), not credentials or an email address"
        )
    return normalized


def validate_model_limit_name(model: str) -> str:
    from .dispatch_health import _TOKEN_LIKE_RE
    from .vocabulary_memory import _SECRET_RE

    if (
        not isinstance(model, str)
        or not _MODEL_NAME_RE.fullmatch(model)
        or _SECRET_RE.search(model)
        or _TOKEN_LIKE_RE.fullmatch(model)
    ):
        raise ValueError(
            "model limit name must match an adapter name (1–64 letters, digits, underscores, dots or hyphens, e.g. model:sol=3)"
        )
    return model


def channel_of(profile: dict | None, *, fallback_model: str | None = None) -> str:
    """Resolve an adapter's explicit channel or derive one from provider + provider_model."""
    if isinstance(profile, dict):
        declared = profile.get("channel")
        if isinstance(declared, str) and declared:
            return validate_channel(declared)
        provider = str(profile.get("provider") or "").lower()
        profile_provider = str(profile.get("profile_provider") or provider or "").lower()
        argv = profile.get("argv")
        first_arg = (
            argv[0]
            if isinstance(argv, list) and argv and isinstance(argv[0], str)
            else ""
        )
        exe = Path(str(profile.get("executable") or first_arg)).name.lower()
        pm = str(
            profile.get("provider_model")
            or profile.get("model")
            or fallback_model
            or ""
        ).lower()
    else:
        provider = profile_provider = exe = ""
        pm = str(fallback_model or "").lower()

    if (
        provider == "antigravity"
        or profile_provider == "antigravity"
        or exe == "agy"
    ):
        if pm.startswith("claude") or _CLAUDE_FAMILY_RE.search(pm):
            return "agclaude"
        if pm.startswith("gemini") or "gemini" in pm:
            return "gemini"
        return "antigravity"

    if pm.startswith("zai/") or _GLM_RE.search(pm):
        return "glm"
    if "deepseek" in pm:
        return "deepseek"
    if pm.startswith("xai/") or "grok" in pm:
        return "grok"
    if pm.startswith("gemini") or "gemini" in pm:
        return "gemini"

    if provider == "claude" or profile_provider == "claude":
        return "claude"
    if pm.startswith("claude") or _CLAUDE_FAMILY_RE.search(pm):
        return "claude"
    if "gpt" in pm or pm.startswith("openai/") or _GPT_FAMILY_RE.search(pm):
        return "gpt"
    return "other"


def normalize_limit_entry(
    key: str, value: int, *, allow_total: bool = False
) -> tuple[str, int]:
    """Validate and canonicalize one capacity limit key/value pair."""
    allowed_outer = ("total", *PROVIDERS) if allow_total else PROVIDERS
    flag = "--host-client-limit" if allow_total else "--client-limit"
    if not isinstance(key, str) or type(value) is not int:
        raise ValueError(
            f"capacity limits require integer values for {'/'.join(allowed_outer)}=N (N>=1), channel:NAME=N (N>=0), or model:NAME=N (N>=0)"
        )
    if key in allowed_outer:
        if value < 1:
            raise ValueError(
                f"{key} limit must be >= 1; to pause a channel or model at 0 slots use {flag} channel:NAME=0 or model:NAME=0, or use continuity worker queue pause"
            )
        return key, value
    if key.startswith("channel:"):
        channel = validate_channel(key.removeprefix("channel:"))
        if value < 0:
            raise ValueError(
                f"channel:{channel} limit must be >= 0 (0 pauses new dispatches on channel {channel})"
            )
        return f"channel:{channel}", value
    if key.startswith("model:"):
        model = validate_model_limit_name(key.removeprefix("model:"))
        if value < 0:
            raise ValueError(
                f"model:{model} limit must be >= 0 (0 pauses new dispatches on model {model})"
            )
        return f"model:{model}", value
    if key.startswith("model."):
        rest = key.removeprefix("model.")
        raise ValueError(
            f"invalid limit key {key!r}: use colon syntax 'model:{rest}={value}' (CLI: {flag} model:{rest}={value} or --model-limit {rest}={value})"
        )
    if key.startswith("channel."):
        rest = key.removeprefix("channel.")
        raise ValueError(
            f"invalid limit key {key!r}: use colon syntax 'channel:{rest}={value}' (CLI: {flag} channel:{rest}={value} or --channel-limit {rest}={value})"
        )
    if _CHANNEL_RE.fullmatch(key.lower()):
        ch = key.lower()
        raise ValueError(
            f"invalid limit key {key!r}: native client families are {'/'.join(allowed_outer)}; for a channel limit use 'channel:{ch}={value}' (CLI: {flag} channel:{ch}={value} or --channel-limit {ch}={value})"
        )
    raise ValueError(
        f"invalid limit key {key!r}: expected {'/'.join(allowed_outer)}=N (N>=1), channel:NAME=N (N>=0), or model:NAME=N (N>=0)"
    )


def normalize_limits_dict(
    limits: dict, *, allow_total: bool = False
) -> dict[str, int]:
    if not isinstance(limits, dict):
        raise ValueError("capacity limits must be a mapping")
    normalized: dict[str, int] = {}
    for key, value in limits.items():
        norm_key, norm_val = normalize_limit_entry(
            key, value, allow_total=allow_total
        )
        normalized[norm_key] = norm_val
    return normalized


def parse_cli_limit_spec(
    entry: str, *, prefix: str | None = None, allow_total: bool = False
) -> tuple[str, int]:
    name, separator, raw = str(entry).partition("=")
    name = name.strip()
    raw = raw.strip()
    if not separator or not name or not re.fullmatch(r"-?\d+", raw):
        example = (
            "gpt=5"
            if prefix == "channel"
            else "sol=3"
            if prefix == "model"
            else "channel:gpt=5"
        )
        raise ValueError(
            f"limit {entry!r} must be KEY=INTEGER (e.g. {example})"
        )
    value = int(raw)
    if prefix == "channel":
        if name.startswith("channel:"):
            name = name.removeprefix("channel:")
        elif name.startswith("channel."):
            name = name.removeprefix("channel.")
        key = f"channel:{name}"
    elif prefix == "model":
        if name.startswith("model:"):
            name = name.removeprefix("model:")
        elif name.startswith("model."):
            name = name.removeprefix("model.")
        key = f"model:{name}"
    else:
        key = name
    return normalize_limit_entry(key, value, allow_total=allow_total)


def normalize_remove_limit_key(key: str) -> str:
    allowed_outer = ("total", *PROVIDERS)
    if not isinstance(key, str) or not key.strip():
        raise ValueError("remove-limit requires a limit key such as channel:glm or model:sol")
    key = key.strip()
    if key in allowed_outer:
        return key
    if key.startswith("channel:"):
        return "channel:" + validate_channel(key.removeprefix("channel:"))
    if key.startswith("model:"):
        return "model:" + validate_model_limit_name(key.removeprefix("model:"))
    if key.startswith("model."):
        rest = key.removeprefix("model.")
        raise ValueError(f"invalid limit key {key!r}: use 'model:{rest}'")
    if key.startswith("channel."):
        rest = key.removeprefix("channel.")
        raise ValueError(f"invalid limit key {key!r}: use 'channel:{rest}'")
    if _CHANNEL_RE.fullmatch(key.lower()):
        raise ValueError(
            f"invalid limit key {key!r}: native client families are {'/'.join(allowed_outer)}; to remove a channel limit use 'channel:{key.lower()}'"
        )
    raise ValueError(
        f"invalid limit key {key!r}: expected {'/'.join(allowed_outer)}, channel:NAME, or model:NAME"
    )


def load_profiles(data_root=None) -> dict[str, dict]:
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, dict)}


def _collect_pauses(data_root, project_id=None, *, profiles=None, now=None):
    from .dispatch_health import (
        _account_models,
        _effective_status,
        _is_local_item,
        show as show_health,
    )

    root = Path(data_root or default_data_root())
    profiles = profiles if profiles is not None else load_profiles(root)
    account_pauses = []
    model_pauses = []
    seen_accounts: set[str] = set()

    def _channels_for_models(models_list, fallback_model=None, fallback_provider=None):
        items = list(models_list or ())
        if not items and fallback_model:
            items = [fallback_model]
        channels = set()
        for m in items:
            prof = profiles.get(m) or {"model": m, "provider": fallback_provider}
            channels.add(channel_of(prof, fallback_model=m))
        return sorted(channels)

    if project_id:
        shown = show_health(root, project_id, now=now)["items"]
        for item in shown:
            if not item.get("effective_paused"):
                continue
            account = item.get("account")
            if account:
                seen_accounts.add(account)
                models = item.get("models") or _account_models(root, account)
                account_pauses.append(
                    {
                        "account": account,
                        "project_id": project_id,
                        "status": item.get("status"),
                        "failure_class": item.get("failure_class"),
                        "available_at": item.get("available_at"),
                        "models": models,
                        "channels": _channels_for_models(
                            models, item.get("model"), item.get("provider")
                        ),
                        "reason": item.get("reason"),
                        "clear_command": item.get("clear_command"),
                    }
                )
            else:
                model_name = item.get("model")
                prof = (
                    profiles.get(model_name)
                    if model_name and model_name in profiles
                    else {"model": model_name, "provider": item.get("provider")}
                )
                model_pauses.append(
                    {
                        "model": model_name,
                        "channel": channel_of(prof, fallback_model=model_name),
                        "project_id": project_id,
                        "status": item.get("status"),
                        "failure_class": item.get("failure_class"),
                        "available_at": item.get("available_at"),
                        "reason": item.get("reason"),
                        "clear_command": item.get("clear_command"),
                    }
                )

    projects_dir = root / "projects"
    if projects_dir.is_dir():
        for health_file in sorted(projects_dir.glob("*/dispatch-health/*.json")):
            other_project = health_file.parent.parent.name
            if other_project == project_id:
                continue
            raw = _load(health_file)
            if not raw or not raw.get("account") or not _is_local_item(raw):
                continue
            effective, paused = _effective_status(raw, now=now)
            if not paused:
                continue
            account = raw["account"]
            if account in seen_accounts:
                continue
            seen_accounts.add(account)
            models = _account_models(root, account) or raw.get("models") or []
            account_pauses.append(
                {
                    "account": account,
                    "project_id": other_project,
                    "status": effective,
                    "failure_class": raw.get("failure_class"),
                    "available_at": raw.get("available_at"),
                    "models": models,
                    "channels": _channels_for_models(
                        models,
                        raw.get("model"),
                        (raw.get("origin") or {}).get("provider"),
                    ),
                    "reason": raw.get("reason"),
                    "clear_command": (
                        f"continuity dispatch-health clear --project-id {other_project} "
                        f"--account {account} --reason <reason>"
                    ),
                }
            )
    account_pauses.sort(key=lambda r: (r["account"], r["project_id"]))
    model_pauses.sort(key=lambda r: (str(r.get("model") or ""), r["project_id"]))
    return account_pauses, model_pauses


def channel_summary(
    data_root=None,
    project_id: str | None = None,
    *,
    lease: dict | None = None,
    host_usage: dict | None = None,
    now=None,
) -> dict:
    """Build cross-project host channel/model live+limit view and paused account view."""
    from .host_capacity import usage as get_host_usage

    root = Path(data_root or default_data_root())
    profiles = load_profiles(root)
    if lease is None and project_id:
        from .project_context import _load as load_ctx, _path as ctx_path

        try:
            lease = load_ctx(ctx_path(root, project_id)).get("controller_lease") or {}
        except (OSError, ValueError):
            lease = {}
    lease_limits = (lease or {}).get("client_limits", {}) if isinstance(lease, dict) else {}
    host_usage = host_usage if host_usage is not None else get_host_usage(root)
    host_rows = host_usage.get("reservations", [])
    host_limits = host_usage.get("limits", {}) if host_usage.get("enabled") else {}
    account_pauses, model_pauses = _collect_pauses(
        root, project_id, profiles=profiles, now=now
    )

    candidate_channels = (
        {channel_of(p, fallback_model=m) for m, p in profiles.items()}
        | {r["channel"] for r in host_rows if r.get("channel")}
        | {k.removeprefix("channel:") for k in lease_limits if k.startswith("channel:")}
        | {k.removeprefix("channel:") for k in host_limits if k.startswith("channel:")}
        | {ch for ap in account_pauses for ch in ap.get("channels", ())}
        | {mp["channel"] for mp in model_pauses if mp.get("channel")}
    )

    channel_capacity = []
    for ch in sorted(candidate_channels):
        ch_rows = [r for r in host_rows if r.get("channel") == ch]
        live = len(ch_rows)
        lease_limit = lease_limits.get(f"channel:{ch}")
        host_limit = host_limits.get(f"channel:{ch}")
        configured_limits = [x for x in (lease_limit, host_limit) if x is not None]
        limit = min(configured_limits) if configured_limits else None
        projects_breakdown: dict[str, int] = {}
        for r in ch_rows:
            pid = r.get("project_id")
            if pid:
                projects_breakdown[pid] = projects_breakdown.get(pid, 0) + 1
        paused_accts = sorted(
            {ap["account"] for ap in account_pauses if ch in ap.get("channels", ())}
        )
        paused_mdls = sorted(
            {
                mp["model"]
                for mp in model_pauses
                if mp.get("channel") == ch and mp.get("model")
            }
            | {
                m
                for ap in account_pauses
                if ch in ap.get("channels", ())
                for m in (ap.get("models") or ())
                if channel_of(profiles.get(m) or {"model": m}, fallback_model=m) == ch
            }
        )
        entry = {
            "channel": ch,
            "live": live,
            **({"project_live": projects_breakdown.get(project_id, 0)} if project_id else {}),
            "limit": limit,
            "lease_limit": lease_limit,
            "host_limit": host_limit,
            "remaining": max(0, limit - live) if limit is not None else None,
            "full": (live >= limit) if limit is not None else False,
            "paused_accounts": paused_accts,
            "paused_models": paused_mdls,
            "projects": dict(sorted(projects_breakdown.items())),
            "scope": "current-host+all-projects+channel",
        }
        channel_capacity.append(entry)

    candidate_models = (
        {r["model"] for r in host_rows if r.get("model")}
        | {k.removeprefix("model:") for k in lease_limits if k.startswith("model:")}
        | {k.removeprefix("model:") for k in host_limits if k.startswith("model:")}
    )
    model_capacity = []
    for m in sorted(candidate_models):
        m_rows = [r for r in host_rows if r.get("model") == m]
        live = len(m_rows)
        prof = profiles.get(m) or {}
        ch = channel_of(prof or {"model": m}, fallback_model=m)
        acct = prof.get("account")
        lease_limit = lease_limits.get(f"model:{m}")
        host_limit = host_limits.get(f"model:{m}")
        configured_limits = [x for x in (lease_limit, host_limit) if x is not None]
        limit = min(configured_limits) if configured_limits else None
        is_paused = any(mp.get("model") == m for mp in model_pauses) or any(
            m in (ap.get("models") or ()) or (acct and ap["account"] == acct)
            for ap in account_pauses
        )
        entry = {
            "model": m,
            "channel": ch,
            "live": live,
            **(
                {"project_live": sum(r.get("project_id") == project_id for r in m_rows)}
                if project_id
                else {}
            ),
            "limit": limit,
            "lease_limit": lease_limit,
            "host_limit": host_limit,
            "remaining": max(0, limit - live) if limit is not None else None,
            "full": (live >= limit) if limit is not None else False,
            "paused": is_paused,
            **({"account": acct} if acct else {}),
            "scope": "current-host+all-projects+model",
        }
        model_capacity.append(entry)

    return {
        "channel_capacity": channel_capacity,
        "model_capacity": model_capacity,
        "account_pauses": account_pauses,
        "model_pauses": model_pauses,
    }


def has_capacity(
    data_root,
    project_id: str,
    profile: dict | None,
    *,
    exclude: tuple[str | None, str | None] = (None, None),
) -> bool:
    """Return True when client, channel, model, and host limits allow starting profile."""
    if not isinstance(profile, dict) or not profile.get("provider"):
        return False
    from .controller_lease import _reservation_diagnostic
    from .host_capacity import load as load_host, _live_host_reservations
    from .project_context import _load as load_ctx, _path as ctx_path

    root = Path(data_root or default_data_root())
    client = profile.get("profile_provider", profile["provider"])
    origin = profile.get("execution_origin")
    model = profile.get("model")
    channel = channel_of(profile, fallback_model=model)

    host_rows = [
        r
        for r in _live_host_reservations(root)
        if (r.get("project_id"), r.get("task_id")) != exclude
    ]
    host_doc = load_host(root)
    if host_doc.get("enabled") and host_doc.get("limits"):
        hlimits = host_doc["limits"]
        if hlimits.get("total") is not None and len(host_rows) >= hlimits["total"]:
            return False
        if (
            hlimits.get(client) is not None
            and sum(r.get("client") == client for r in host_rows) >= hlimits[client]
        ):
            return False
        ch_limit = hlimits.get(f"channel:{channel}")
        if (
            ch_limit is not None
            and sum(r.get("channel") == channel for r in host_rows) >= ch_limit
        ):
            return False
        if model:
            m_limit = hlimits.get(f"model:{model}")
            if (
                m_limit is not None
                and sum(r.get("model") == model for r in host_rows) >= m_limit
            ):
                return False

    try:
        doc = load_ctx(ctx_path(root, project_id))
    except (OSError, ValueError):
        return True
    lease = doc.get("controller_lease") or {}
    llimits = lease.get("client_limits") or {}
    if not llimits:
        return True

    outer = llimits.get(client)
    if outer is not None:
        from .collaboration_registry import _load_ledger

        ledger = _load_ledger(root, project_id)
        active_client = 0
        for active_task_id, res in (doc.get("dispatch_reservations") or {}).items():
            if (project_id, active_task_id) == exclude:
                continue
            if res.get("client") != client or res.get("origin") != origin:
                continue
            if (
                _reservation_diagnostic(
                    root, project_id, active_task_id, res, ledger=ledger
                )["state"]
                != "stale"
            ):
                active_client += 1
        if active_client >= outer:
            return False

    ch_limit = llimits.get(f"channel:{channel}")
    if (
        ch_limit is not None
        and sum(r.get("channel") == channel for r in host_rows) >= ch_limit
    ):
        return False

    if model:
        m_limit = llimits.get(f"model:{model}")
        if (
            m_limit is not None
            and sum(r.get("model") == model for r in host_rows) >= m_limit
        ):
            return False
    return True
