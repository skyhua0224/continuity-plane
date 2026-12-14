"""Local account registry projected from configured execution adapters."""

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path

from .collaboration_registry import _atomic_write, _locked, default_data_root


def _profiles(data_root=None):
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _id(model, profile):
    origin = profile.get("execution_origin") or {}
    home = profile.get("account_home")
    components = [
        profile.get("profile_provider") or profile.get("provider"),
        origin.get("host_sha256"),
        home,
        "" if home else profile.get("account") or model,
    ]
    digest = hashlib.sha256(json.dumps(components, separators=(",", ":")).encode()).hexdigest()[:20]
    return "acct-" + digest


def account_id(model, profile):
    return _id(model, profile)


def _ledger_path(data_root=None):
    return Path(data_root or default_data_root()) / "account-pool-ledger.json"


def _ledger(data_root=None):
    path = _ledger_path(data_root)
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def list_accounts(data_root=None):
    profiles = _profiles(data_root)
    states = _ledger(data_root)
    accounts = {}
    for model, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        account_id = _id(model, profile)
        row = accounts.setdefault(account_id, {
            "id": account_id,
            "label": str(profile.get("account") or (Path(profile.get("account_home")).name if profile.get("account_home") else model)),
            "provider": profile.get("profile_provider") or profile.get("provider"),
            "execution_origin": profile.get("execution_origin"),
            "models": [],
            "home": profile.get("account_home"),
        })
        row["models"].append(model)
    for account_id, row in accounts.items():
        row["models"].sort()
        state = states.get(account_id, {})
        row["status"] = state.get("status", "available")
        row["resets_at"] = state.get("resets_at")
        row["pause_reason"] = state.get("reason")
        row["pace"] = state.get("pace")
        if row["status"] == "paused" and row["resets_at"]:
            try:
                if datetime.fromisoformat(row["resets_at"].replace("Z", "+00:00")) <= datetime.now(UTC):
                    row["status"] = "available"
            except ValueError:
                pass
    return sorted(accounts.values(), key=lambda item: item["id"])


def show_account(data_root, account_id):
    row = next((item for item in list_accounts(data_root) if item["id"] == account_id), None)
    if row is None:
        matches = [item for item in list_accounts(data_root) if item["label"] == account_id]
        row = matches[0] if len(matches) == 1 else None
    if row is None:
        raise ValueError(f"unknown account: {account_id}")
    return row


def pause(data_root, account_id, *, reason, resets_at=None):
    from .dispatch_health import validate_account

    account_id = validate_account(account_id)
    account_id = show_account(data_root, account_id)["id"]
    if resets_at:
        reset = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00"))
        if reset.tzinfo is None:
            raise ValueError("resets-at must include a timezone")
        resets_at = reset.astimezone(UTC).isoformat()
    path = _ledger_path(data_root)
    with _locked(path):
        doc = _ledger(data_root)
        previous = doc.get(account_id, {})
        doc[account_id] = {
            **({"pace": previous["pace"]} if previous.get("pace") else {}),
            "status": "paused",
            "resets_at": resets_at,
            "reason": str(reason)[:500],
            "observed_at": datetime.now(UTC).isoformat(),
        }
        _atomic_write(path, doc)
    return show_account(data_root, account_id)


def resume(data_root, account_id):
    from .dispatch_health import validate_account

    account_id = validate_account(account_id)
    account = show_account(data_root, account_id)
    account_id = account["id"]
    path = _ledger_path(data_root)
    with _locked(path):
        doc = _ledger(data_root)
        state = doc.get(account_id, {})
        if state.get("pace"):
            doc[account_id] = {"pace": state["pace"]}
        else:
            doc.pop(account_id, None)
        _atomic_write(path, doc)
    from .collaboration_registry import list_projects
    from .dispatch_health import _adapter_account

    health_accounts = {
        str(_adapter_account(data_root, model) or model)
        for model in account["models"]
    }

    for project in list_projects(data_root):
        try:
            from .dispatch_health import clear

            for health_account in health_accounts:
                clear(
                    data_root,
                    project["project_id"],
                    None,
                    None,
                    "operator resumed account",
                    account=health_account,
                    all_matching=True,
                )
        except ValueError:
            pass
    return show_account(data_root, account_id)


def set_pace(data_root, account_id, slack_percent):
    from .dispatch_health import validate_account

    account_id = validate_account(account_id)
    account_id = show_account(data_root, account_id)["id"]
    if type(slack_percent) not in (int, float) or not 0 <= slack_percent <= 100:
        raise ValueError("slack-percent must be 0–100")
    path = _ledger_path(data_root)
    with _locked(path):
        doc = _ledger(data_root)
        state = doc.setdefault(account_id, {})
        state["pace"] = {"slack_percent": float(slack_percent)}
        _atomic_write(path, doc)
    return show_account(data_root, account_id)


_WINDOW_SECONDS = {
    "five_hour": 5 * 3600,
    "seven_day": 7 * 86400,
    "seven_day_opus": 7 * 86400,
    "seven_day_sonnet": 7 * 86400,
    "primary": 5 * 3600,
    "secondary": 7 * 86400,
}


def pacing(data_root, project_id, model, profile, *, now=None):
    account_id = _id(model, profile)
    state = _ledger(data_root).get(account_id, {})
    pace = state.get("pace")
    if not isinstance(pace, dict):
        return {"eligible": True, "headroom": None}
    try:
        from .executor_routing import _model_alias
        from .runtime_origin import key

        from .subscription_quota import _path as quota_path

        doc = json.loads(quota_path(data_root, project_id).read_text(encoding="utf-8"))
        origin_key = key(profile["execution_origin"])
        matches = [
            item for item in doc.get("models", {}).values()
            if item.get("model") in {model, _model_alias(model)}
            and key(item.get("collection_origin") or {}) == origin_key
            and item.get("account_id", account_id) == account_id
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return {"eligible": False, "headroom": None}
    if not matches:
        return {"eligible": False, "headroom": None}
    now = now or datetime.now(UTC)
    headrooms = []
    for item in matches:
        duration = _WINDOW_SECONDS.get(item.get("window_type"))
        try:
            reset = datetime.fromisoformat(str(item["resets_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if not duration:
            continue
        elapsed = min(100.0, max(0.0, (duration - (reset - now).total_seconds()) / duration * 100))
        headroom = elapsed + float(pace.get("slack_percent", 0)) - float(item["used_percent"])
        headrooms.append(headroom)
    if not headrooms:
        return {"eligible": False, "headroom": None}
    tightest = min(headrooms)
    return {"eligible": tightest >= 0, "headroom": tightest}


def pacing_report(data_root, project_id):
    profiles = _profiles(data_root)
    rows = []
    for account in list_accounts(data_root):
        if not account.get("pace"):
            continue
        models = []
        for model in account["models"]:
            decision = pacing(data_root, project_id, model, profiles[model])
            models.append({"model": model, **decision})
        rows.append({"account": account["id"], "rule": account["pace"], "models": models})
    return rows


def require_available(data_root, account_id, *, now=None):
    item = _ledger(data_root).get(account_id)
    if not item or item.get("status") != "paused":
        return
    until = item.get("resets_at")
    if until:
        try:
            reset = datetime.fromisoformat(until.replace("Z", "+00:00"))
            if reset <= (now or datetime.now(UTC)):
                return
        except ValueError:
            pass
    raise ValueError(
        f"account {account_id} is paused until {until or 'operator resume'}; "
        f"reason={item.get('reason') or 'not recorded'}"
    )


def quota_export(data_root=None):
    from .collaboration_registry import list_projects, project_data_dir

    snapshots = {}
    for project in list_projects(data_root):
        path = project_data_dir(data_root or default_data_root(), project["project_id"]) / "subscription-quota.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            continue
        for fact in (doc.get("models") or {}).values():
            if isinstance(fact, dict):
                key = (
                    fact.get("model"),
                    (fact.get("collection_origin") or {}).get("provider"),
                    fact.get("window_type") or "subscription",
                    fact.get("account_id"),
                )
                previous = snapshots.get(key)
                if previous is None or str(fact.get("observed_at") or "") > str(previous.get("observed_at") or ""):
                    snapshots[key] = fact
    accounts = []
    for account in list_accounts(data_root):
        windows = []
        for model in account["models"]:
            for (fact_model, provider, kind, fact_account_id), fact in snapshots.items():
                if fact_model != model or provider != account["provider"] or fact_account_id not in (None, account["id"]):
                    continue
                windows.append({
                    "id": f"{model}:{kind}",
                    "kind": kind,
                    "usedPercent": fact.get("used_percent"),
                    "resetsAt": fact.get("resets_at"),
                })
        accounts.append({
            "id": account["id"],
            "label": account["label"],
            "windows": sorted(windows, key=lambda item: item["id"]),
        })
    return {"version": 1, "accounts": accounts}


def register_cli(commands):
    parser = commands.add_parser("account", help="Configured local execution accounts")
    actions = parser.add_subparsers(dest="account_action", required=True)
    for action in ("list", "show", "pause", "resume", "pace"):
        leaf = actions.add_parser(action)
        leaf.add_argument("--data-root")
        leaf.add_argument("--format", choices=("json", "text"), default="json")
        if action != "list":
            leaf.add_argument("account_id")
        if action == "pause":
            leaf.add_argument("--reason", required=True)
            leaf.add_argument("--resets-at")
        if action == "pace":
            leaf.add_argument("--slack-percent", type=float, required=True)
        leaf.set_defaults(handler=command)


def command(args):
    from .planning_api import render

    if args.account_action == "list":
        result = {"accounts": list_accounts(args.data_root)}
    elif args.account_action == "show":
        result = show_account(args.data_root, args.account_id)
    elif args.account_action == "pause":
        result = pause(args.data_root, args.account_id, reason=args.reason, resets_at=args.resets_at)
    elif args.account_action == "pace":
        result = set_pace(args.data_root, args.account_id, args.slack_percent)
    else:
        result = resume(args.data_root, args.account_id)
    if args.format == "text":
        rows = result["accounts"] if isinstance(result, dict) and "accounts" in result else [result]
        print("\n".join(
            f"{row['id']}: {row['status']} provider={row['provider']} models={','.join(row['models'])} reset={row.get('resets_at') or 'unknown'}"
            for row in rows
        ))
    else:
        print(render(result, format="json"))
    return 0
