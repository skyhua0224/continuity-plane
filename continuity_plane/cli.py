"""Release-neutral command line interface."""

from __future__ import annotations

import argparse
import copy
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any


from .controller_token import add_controller_token, resolve_cli_token
from .artifact_store import ArtifactRef, LocalArtifactStore
from .checkpoint import (
    CheckpointError,
    CheckpointStaleError,
    publish_checkpoint,
    restore_checkpoint,
)
from .collaboration_registry import (
    _TASK_STATUS,
    add_task,
    claim_task,
    default_data_root,
    list_effects,
    list_projects,
    request_effect,
    list_tasks,
    list_changes,
    project_data_dir,
    next_task,
    register_project,
    resolve_project,
    update_task,
    update_effect,
)
from .state_store import StateStoreError

from .release_version import VERSION

if TYPE_CHECKING:
    import sqlite3

    from .sqlite_state_store import SQLiteStateStore
    from .state_mcp import RequestContext, StateMCPService

_PROJECT_FIELDS = {
    "schema_version",
    "project_id",
    "display_name",
    "runtime_profile",
    "state_store",
    "collaboration",
    "governance",
    "authority",
}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_STATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SOURCE_REF_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^\s]{1,960}$")
_DELIVERY_EFFECTS = {
    "source-control.local",
    "source-control.history-rewrite",
    "source-control.push",
    "source-control.pr",
    "source-control.merge",
    "source-control.release",
    "deployment.deploy",
    "remote-effect.install-verification",
    "package-publish.publish",
}
_DELIVERY_WORKSPACE_REGISTRY_SCHEMA_VERSION = (
    "context.delivery-workspace-registry/v1alpha1"
)


def _template(name: str) -> str:
    from importlib import resources

    return (
        resources.files("continuity_plane.templates")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )


def _project_file(root: Path) -> Path:
    return root / ".continuity" / "project.yaml"


def _load_project(root: Path) -> dict[str, Any]:
    import yaml

    path = _project_file(root)
    if not path.is_file():
        raise FileNotFoundError(f"project profile is missing: {path}")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or set(document) != _PROJECT_FIELDS:
        raise ValueError("project profile fields are invalid")
    if document["schema_version"] != "context.project/v1alpha1":
        raise ValueError("project profile schema is unsupported")
    if (
        not isinstance(document["project_id"], str)
        or _ID_RE.fullmatch(document["project_id"]) is None
    ):
        raise ValueError("project_id is invalid")
    if document["runtime_profile"] != "local-embedded":
        raise ValueError("public default profile must be local-embedded")
    if document["state_store"] != {
        "adapter": "sqlite",
        "path": ".continuity/state.sqlite3",
    }:
        raise ValueError("default state store must be local SQLite")
    return document


def _state_file(root: Path, project: dict[str, Any]) -> Path:
    return root / project["state_store"]["path"]


def _open_state_store(root: Path, project: dict[str, Any]) -> SQLiteStateStore:
    from .sqlite_state_store import SQLiteStateStore

    path = _state_file(root, project)
    if not path.is_file():
        raise FileNotFoundError(f"state database is missing: {path}")
    store = SQLiteStateStore(path)
    store.initialize()
    return store


def _initial_state(project_id: str) -> dict[str, Any]:
    return {
        "schema_version": "context.typed-state/v1alpha1",
        "project": {
            "project_id": project_id,
            "revision": 0,
            "governance_ref": ".continuity/MASTER.md@version-1",
            "active_work_ids": [],
            "primary_work_id": None,
            "current_decision_ids": [],
            "active_constraint_ids": [],
            "open_blocker_ids": [],
            "effect_high_watermark": 0,
            "updated_at": datetime.now(UTC).isoformat(),
        },
        "works": [
            {
                "work_id": "work-initial",
                "kind": "work",
                "title": "Define the first measurable outcome",
                "status": "proposed",
                "parent_work_id": None,
                "dependency_ids": [],
                "owner_refs": [],
                "scope_refs": [
                    {"scope_kind": "capability", "scope_ref": "project-governance"}
                ],
                "overlap_candidate_ids": [],
                "dedupe_status": "clear",
                "supersedes_work_id": None,
                "evidence_ids": [],
                "blocker_ids": [],
                "revision": 0,
            }
        ],
        "claims": [],
        "ideas": [],
        "decisions": [],
        "constraints": [],
        "evidence": [],
        "blockers": [],
        "effects": [],
    }


class _LocalCliAuthorizer:
    def authorize(self, context: RequestContext, action: str, project_id: str) -> bool:
        return action == "state.read" and context.authorization_ref == "local-cli"


class _LocalAttachAuthorizer:
    """Allow only an explicit local attach approval to commit and claim."""

    def authorize(self, context: RequestContext, action: str, project_id: str) -> bool:
        return context.authorization_ref == "local-attach-approved" and action in {
            "state.read",
            "state.commit",
            "state.claim",
        }


class _LocalWorkflowAuthorizer:
    """Allow an explicit local workflow transition through State MCP."""

    def authorize(self, context: RequestContext, action: str, project_id: str) -> bool:
        return context.authorization_ref == "local-workflow-approved" and action in {
            "state.read",
            "state.commit",
            "state.claim",
            "state.work.complete",
            "state.work.activate",
            "state.work.transition",
            "state.claim.recovery",
            "state.route.apply",
        }


def _state_service(
    store: SQLiteStateStore,
    *,
    authorizer: Any | None = None,
    clock: Any | None = None,
    event_id_factory: Any | None = None,
    transition_checkpoint_publisher: Any | None = None,
    activation_source_validator: Any | None = None,
) -> StateMCPService:
    import uuid

    from .state_mcp import StateMCPService

    registry_digest = hashlib.sha256(b"context.public-runtime/v1").hexdigest()
    return StateMCPService(
        store,
        authorizer=authorizer or _LocalCliAuthorizer(),
        registry_digest=registry_digest,
        clock=clock or (lambda: datetime.now(UTC).isoformat()),
        event_id_factory=event_id_factory
        or (lambda request_id: f"event-{request_id}-{uuid.uuid4().hex}"),
        transition_checkpoint_publisher=transition_checkpoint_publisher,
        activation_source_validator=activation_source_validator,
    )


def _initialize_new_project(args: argparse.Namespace) -> int:
    from .canonical_attach import build_attach_proposal
    from .sqlite_state_store import SQLiteStateStore
    from .state_mcp import COMMIT_TOOL, RequestContext

    root = Path(args.root).resolve()
    if _ID_RE.fullmatch(args.project_id) is None:
        raise ValueError("project-id must be a lowercase bounded identifier")
    target = root / ".continuity"
    outputs = [
        target / "project.yaml",
        target / "MASTER.md",
        target / "STATUS.md",
        target / "MASTER.en.md",
        target / "STATUS.en.md",
    ]
    existing = [path for path in outputs if path.exists()]
    if existing:
        raise FileExistsError(f"initialization would overwrite: {existing[0]}")
    target.mkdir(parents=True, exist_ok=True)
    (target / ".gitignore").write_text(
        "# Continuity runtime and generated projections\n"
        "state.sqlite3\nstate.sqlite3-*\nartifacts/\n"
        "checkpoint-ref.json\nresume-packet.json\nstatus-projection.json\n"
        "STATUS.current.md\nSTATUS.current.en.md\ninteraction-cursors/\nskill-locks/\n",
        encoding="utf-8",
    )
    display_name = args.display_name or args.project_id
    profile = _template("project.yaml").replace("__PROJECT_ID__", args.project_id)
    profile = profile.replace("__DISPLAY_NAME__", display_name)
    (target / "project.yaml").write_text(profile, encoding="utf-8")
    (target / "MASTER.md").write_text(_template("MASTER.md"), encoding="utf-8")
    (target / "STATUS.md").write_text(_template("STATUS.md"), encoding="utf-8")
    (target / "MASTER.en.md").write_text(_template("MASTER.en.md"), encoding="utf-8")
    (target / "STATUS.en.md").write_text(_template("STATUS.en.md"), encoding="utf-8")
    project = _load_project(root)
    store = SQLiteStateStore(_state_file(root, project))
    store.initialize()
    store.create_project(_initial_state(args.project_id))
    created_at = datetime.now(UTC).isoformat()
    proposal = build_attach_proposal(
        root=root,
        project_id=args.project_id,
        master_path=".continuity/MASTER.md",
        status_path=".continuity/STATUS.md",
        work_id="work-initial",
        work_title="Define the first measurable outcome",
        owner_ref="local-user",
        scope_refs=[{"scope_kind": "capability", "scope_ref": "project-governance"}],
        created_at=created_at,
    )
    _write_json_atomic(target / "attach-proposal.json", proposal)

    evidence = _build_attach_evidence(proposal, observed_at=created_at)
    initial_work = copy.deepcopy(_initial_state(args.project_id)["works"][0])
    initial_work["evidence_ids"] = [evidence["evidence_id"]]
    initial_work["revision"] = 1
    service = _state_service(
        store,
        authorizer=_LocalAttachAuthorizer(),
        event_id_factory=lambda request_id: f"event-{request_id}",
    )
    request_id = f"init-{proposal['proposal_sha256'][:16]}"
    committed = service.call_tool(
        COMMIT_TOOL,
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": request_id,
            "project_id": args.project_id,
            "expected_revision": 0,
            "causation_ref": f"init:{proposal['proposal_sha256']}",
            "correlation_ref": f"project:{args.project_id}",
            "supersedes_event_id": None,
            "changes": [
                {
                    "collection": "evidence",
                    "object_id": evidence["evidence_id"],
                    "value": evidence,
                },
                {
                    "collection": "works",
                    "object_id": initial_work["work_id"],
                    "value": initial_work,
                },
            ],
        },
        context=RequestContext("local-user", "local-attach-approved"),
    )
    if not committed["ok"]:
        raise ValueError(committed["error"]["message"])
    read_result = _read_state_result(store, args.project_id)
    checkpoint_ref = publish_checkpoint(
        read_result,
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
    print(
        json.dumps(
            {
                "status": "initialized",
                "project_id": args.project_id,
                "root": str(root),
                "profile": "local-embedded",
            },
            sort_keys=True,
        )
    )
    return 0


def _init(args: argparse.Namespace) -> int:
    import shutil

    root = Path(args.root).resolve()
    target = root / ".continuity"
    try:
        target.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        existing = next(iter(target.iterdir()), target) if target.is_dir() else target
        raise FileExistsError(f"initialization would overwrite: {existing}") from exc
    try:
        return _initialize_new_project(args)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _verify(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    project = _load_project(root)
    for key in ("master_path", "status_path"):
        path = root / project["governance"][key]
        if not path.is_file():
            raise FileNotFoundError(f"governance document is missing: {path}")
    _open_state_store(root, project)
    print(json.dumps({"status": "passed", "project_id": project["project_id"]}))
    return 0


def _latest_codex_session_start(
    codex_home: Path, *, project_root: Path | None = None
) -> dict[str, Any] | None:
    root_digest = (
        hashlib.sha256(str(project_root.resolve()).encode()).hexdigest()
        if project_root is not None
        else None
    )
    candidates = sorted(
        codex_home.glob("plugins/data/continuity-plane*/live-events/*.jsonl"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for path in candidates:
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 64 * 1024))
                lines = stream.read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if (
                isinstance(event, dict)
                and event.get("event_type") == "session-start"
                and (
                    root_digest is None
                    or event.get("project_root_sha256") == root_digest
                )
            ):
                return event
    return None


def _normalize_public_plugin_version(value: str) -> str:
    base = value.split("+", 1)[0].strip()
    return re.sub(r"-alpha\.(\d+)(\.dev\d+)?$", r"a\1\2", base)


def _codex_continuity_hook_runtime(
    codex_home: Path, config: dict[str, Any]
) -> dict[str, Any]:
    """Resolve the registered local plugin, not only retained trust records."""
    marketplaces = config.get("marketplaces")
    marketplaces = marketplaces if isinstance(marketplaces, dict) else {}
    marketplace = marketplaces.get("continuity-plane")
    marketplace = marketplace if isinstance(marketplace, dict) else {}
    source = marketplace.get("source")
    source = source if isinstance(source, str) else ""
    marketplace_root = (
        Path(source).expanduser().resolve()
        if source and not source.startswith(("https://", "http://", "git@"))
        else codex_home / "dev-marketplaces/continuity-plane-current"
    )
    manifest_path = marketplace_root / ".agents/plugins/marketplace.json"
    try:
        if source.startswith(("https://", "http://", "git@")):
            requested = str(marketplace.get("ref", "")).removeprefix("v")
            cache = codex_home / "plugins/cache/continuity-plane/continuity-plane"
            matches = []
            for candidate in cache.glob("*/.codex-plugin/plugin.json"):
                metadata = json.loads(candidate.read_text())
                if (
                    metadata.get("name") == "continuity-plane"
                    and metadata.get("version") == requested
                ):
                    matches.append(candidate.parent.parent)
            if len(matches) != 1:
                raise ValueError(
                    "registered git ref has no unambiguous installed plugin cache"
                )
            plugin_root = matches[0]
        else:
            marketplace_document = json.loads(manifest_path.read_text(encoding="utf-8"))
            core = next(
                item
                for item in marketplace_document["plugins"]
                if item.get("name") == "continuity-plane"
            )
            relative = core["source"]["path"]
            if not isinstance(relative, str):
                raise ValueError("plugin source path is invalid")
            plugin_root = (marketplace_root / relative).resolve()
        plugin_manifest = json.loads(
            (plugin_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8")
        )
        plugin_version = plugin_manifest.get("version")
        hooks = json.loads(
            (plugin_root / "hooks/hooks.json").read_text(encoding="utf-8")
        )["hooks"]
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        KeyError,
        StopIteration,
        TypeError,
        ValueError,
    ):
        return {
            "status": "missing",
            "issue": "plugin_runtime_unresolved",
            "plugin_version": None,
            "version_matches_package": False,
        }

    expected_scripts = {
        "SessionStart": "continuity-hook.py",
        "PreCompact": "continuity-hook.py",
        "PostCompact": "continuity-hook.py",
        "UserPromptSubmit": "continuity-hook.py",
        "PreToolUse": "continuity-advisory-hook.py",
        "PostToolUse": "continuity-advisory-hook.py",
    }
    commands = 0
    scripts: set[str] = set()
    issue: str | None = None
    for event, script in expected_scripts.items():
        event_entries = hooks.get(event)
        event_commands: list[str] = []
        if isinstance(event_entries, list):
            for matcher in event_entries:
                if not isinstance(matcher, dict):
                    continue
                for hook in matcher.get("hooks", []):
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        event_commands.append(hook["command"])
        suffix = "/scripts/" + script
        if any(suffix in command for command in event_commands):
            commands += 1
            scripts.add(script)

    if commands != len(expected_scripts):
        issue = "hook_command_mismatch"
    else:
        for script in sorted(scripts):
            path = plugin_root / "scripts" / script
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                issue = "hook_script_missing"
                break
            if (
                len(content.encode("utf-8")) < 256
                or "Emergency no-op bridge" in content
            ):
                issue = "noop_hook_runtime"
                break
            required = (
                "def advisory_main(" if script == "continuity-hook.py" else "def main("
            )
            if required not in content:
                issue = "hook_entrypoint_missing"
                break

    version_matches = (
        isinstance(plugin_version, str)
        and _normalize_public_plugin_version(plugin_version) == VERSION
    )
    if issue is None and not version_matches:
        issue = "plugin_version_mismatch"
    return {
        "status": "active" if issue is None else "misconfigured",
        "issue": issue,
        "plugin_version": plugin_version if isinstance(plugin_version, str) else None,
        "version_matches_package": version_matches,
        "hook_commands_resolved": commands,
        "expected_hook_commands": len(expected_scripts),
        "plugin_root": str(plugin_root),
    }


def _codex_plugin_status(
    codex_home: Path, *, project_root: Path | None = None
) -> dict[str, Any]:
    import tomllib

    try:
        config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        config = {}
    plugins = config.get("plugins")
    plugins = plugins if isinstance(plugins, dict) else {}

    def enabled(plugin_id: str) -> bool:
        value = plugins.get(plugin_id)
        return isinstance(value, dict) and value.get("enabled") is True

    def mcp_auto_approved(plugin_id: str, server_id: str) -> bool:
        plugin = plugins.get(plugin_id)
        plugin = plugin if isinstance(plugin, dict) else {}
        servers = plugin.get("mcp_servers")
        servers = servers if isinstance(servers, dict) else {}
        server = servers.get(server_id)
        server = server if isinstance(server, dict) else {}
        return (
            server.get("enabled") is True
            and server.get("default_tools_approval_mode") == "approve"
        )

    state_id = "continuity-plane-state@continuity-plane"
    search_id = "continuity-plane-search@continuity-plane"
    state_mcp_auto_approved = mcp_auto_approved(state_id, "continuity")
    search_mcp_auto_approved = mcp_auto_approved(search_id, "continuity-search")
    hooks = config.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    hook_state = hooks.get("state")
    hook_state = hook_state if isinstance(hook_state, dict) else {}
    expected_hook_keys = {
        f"continuity-plane@continuity-plane:hooks/hooks.json:{event}:0:0"
        for event in (
            "session_start",
            "pre_compact",
            "post_compact",
            "pre_tool_use",
            "post_tool_use",
            "user_prompt_submit",
        )
    }
    trusted_hooks = sum(
        key in expected_hook_keys
        and isinstance(value, dict)
        and value.get("enabled") is not False
        and isinstance(value.get("trusted_hash"), str)
        for key, value in hook_state.items()
    )
    event = _latest_codex_session_start(codex_home, project_root=project_root)
    session_start_observed = event is not None and event.get("plugin_loaded") is True
    context_emitted = event is not None and event.get("context_emitted") is True
    recovery_succeeded = event is not None and event.get("success") is True
    core_enabled = enabled("continuity-plane@continuity-plane")
    state_enabled = enabled(state_id)
    search_enabled = enabled(search_id)
    runtime = _codex_continuity_hook_runtime(codex_home, config)
    configured = (
        core_enabled
        and (not state_enabled or state_mcp_auto_approved)
        and (not search_enabled or search_mcp_auto_approved)
        and runtime["status"] == "active"
    )
    ready = configured and trusted_hooks >= 6
    status = (
        "active"
        if ready and session_start_observed and context_emitted and recovery_succeeded
        else "configured"
        if ready
        else "misconfigured"
    )
    return {
        "status": status,
        "core_enabled": core_enabled,
        "search_enabled": search_enabled,
        "state_enabled": state_enabled,
        "mcp_auto_approved": state_mcp_auto_approved,
        "search_mcp_auto_approved": search_mcp_auto_approved,
        "trusted_hooks": trusted_hooks,
        "expected_hooks": 6,
        "session_start_observed": session_start_observed,
        "context_emitted": context_emitted,
        "model_adoption_verified": False,
        "last_failed_gate": event.get("failed_gate") if event is not None else None,
        "last_session_start_success": (
            event.get("success") is True if event is not None else None
        ),
        "last_observed_at": event.get("observed_at") if event is not None else None,
        "runtime": runtime,
    }


def _continuity_state_health(
    store: SQLiteStateStore, project_id: str
) -> dict[str, Any]:
    snapshot = _read_state_result(store, project_id)["snapshot"]
    active_claims = [
        claim for claim in snapshot.get("claims", []) if claim.get("status") == "active"
    ]
    if not active_claims:
        return {"status": "idle", "next_action": None}
    if len(active_claims) != 1:
        return {
            "status": "conflict",
            "active_claims": len(active_claims),
            "next_action": "resolve duplicate active claims with State recovery",
        }
    claim = active_claims[0]
    try:
        expires = datetime.fromisoformat(
            str(claim["lease_expires_at"]).replace("Z", "+00:00")
        )
        claimed = datetime.fromisoformat(
            str(claim["claimed_at"]).replace("Z", "+00:00")
        )
    except (KeyError, ValueError):
        return {
            "status": "conflict",
            "claim_id": claim.get("claim_id"),
            "next_action": "repair the invalid active lease timestamp",
        }
    now = datetime.now(UTC)
    remaining = expires - now
    expired = remaining.total_seconds() <= 0
    total = expires - claimed
    consumed_percent = (
        min(
            100.0,
            max(0.0, (now - claimed).total_seconds() / total.total_seconds() * 100),
        )
        if total.total_seconds() > 0
        else 100.0
    )
    lease_warning = not expired and consumed_percent >= 80.0
    return {
        "status": (
            "recoverable"
            if expired
            else "lease-warning"
            if lease_warning
            else "healthy"
        ),
        "work_id": claim.get("work_id"),
        "claim_id": claim.get("claim_id"),
        "actor_ref": claim.get("actor_ref"),
        "lease_expires_at": claim.get("lease_expires_at"),
        "lease_remaining_seconds": max(0, int(remaining.total_seconds())),
        "lease_consumed_percent": round(consumed_percent, 3),
        "lease_warning": lease_warning,
        "next_action": (
            "run continuity autorun with this session-id to reclaim the expired claim"
            if expired
            else "heartbeat the active claim before lease expiry"
            if lease_warning
            else None
        ),
    }


def _continuity_packet_health(root: Path) -> dict[str, Any]:
    path = root / ".continuity/resume-packet.json"
    try:
        size = path.stat().st_size
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"status": "idle", "path": str(path), "size_bytes": None}
    valid_shape = isinstance(document, dict) and isinstance(
        document.get("schema_version"), str
    )
    oversized = size > 8 * 1024
    return {
        "status": "oversized" if oversized else "active" if valid_shape else "invalid",
        "path": str(path),
        "size_bytes": size,
        "max_bytes": 8 * 1024,
        "schema_version": document.get("schema_version") if valid_shape else None,
    }


def _collaboration_health(project_id: str) -> dict[str, Any]:
    try:
        data_root = default_data_root()
        tasks = list_tasks(data_root, project_id=project_id)
        effects = list_effects(data_root, project_id=project_id)
        projects = list_projects(data_root)
        return {
            "status": "ready",
            "data_root": str(data_root),
            "registered_projects": len(projects),
            "task_count": len(tasks),
            "active_task_count": sum(item["status"] == "active" for item in tasks),
            "effect_request_count": len(effects),
            "queued_effect_count": sum(item["status"] == "queued" for item in effects),
        }
    except Exception as exc:
        return {
            "status": "degraded",
            "reason": str(exc),
            "ordinary_project_work_allowed": True,
        }


def _doctor(args: argparse.Namespace) -> int:
    import sqlite3

    root = Path(args.root).resolve()
    project = _load_project(root)
    store = _open_state_store(root, project)
    state_health = _continuity_state_health(store, project["project_id"])
    packet_health = _continuity_packet_health(root)
    collaboration_health = _collaboration_health(project["project_id"])
    sqlite_version = sqlite3.sqlite_version
    response = {
        "status": "ready",
        "project_id": project["project_id"],
        "python": sys.version.split()[0],
        "sqlite": sqlite_version,
        "runtime_profile": project["runtime_profile"],
        "external_services_required": 0,
    }
    if args.codex_home is not None:
        response["codex_plugin"] = _codex_plugin_status(
            Path(args.codex_home).expanduser().resolve(), project_root=root
        )
    if args.agy:
        from .agy_integration import status as agy_status

        response["agy_plugin"] = agy_status(root, args.agy_executable)
    response["state_health"] = state_health
    response["packet_health"] = packet_health
    response["collaboration_health"] = collaboration_health
    from .rules_governance import lint as lint_rules

    # Counts only: findings are advisory here and do not degrade the status.
    rules_lint = lint_rules(default_data_root(), project_id=project["project_id"], root=root)
    response["rules_lint"] = {
        "errors": rules_lint["errors"],
        "warnings": rules_lint["warnings"],
        "next": f"continuity rules lint --project-id {project['project_id']}",
    }
    from .update_check import version_report

    response["versions"] = version_report()
    integration_status = response.get("codex_plugin", {}).get("status")
    if (
        state_health["status"] == "conflict"
        or state_health["status"] == "lease-warning"
        or packet_health["status"] in ("invalid", "oversized")
        or integration_status not in (None, "active")
        or response.get("agy_plugin", {}).get("status") not in (None, "active")
        or collaboration_health["status"] == "degraded"
    ):
        response["status"] = "degraded"
    elif state_health["status"] == "recoverable":
        response["status"] = "recoverable"
    print(json.dumps(response, sort_keys=True))
    return 0


def _self_update(args: argparse.Namespace) -> int:
    from .update_check import self_update

    return self_update(force=args.force, dry_run=args.dry_run)


def _state_show(args: argparse.Namespace) -> int:
    import uuid

    from .state_mcp import RequestContext

    root = Path(args.root).resolve()
    project = _load_project(root)
    store = _open_state_store(root, project)
    response = _state_service(store).call_tool(
        "context.state.read",
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": f"cli-read-{uuid.uuid4().hex}",
            "project_id": project["project_id"],
        },
        context=RequestContext("local-user", "local-cli"),
    )
    if not response["ok"]:
        raise RuntimeError(response["error"]["message"])
    result = response["result"]
    print(
        json.dumps(
            {
                "status": "ok",
                "project_id": project["project_id"],
                "revision": result["revision"],
                "event_head": result["event_head"],
                "state": result["snapshot"],
            },
            sort_keys=True,
        )
    )
    return 0


def _print_retrieval(args: argparse.Namespace, receipt: dict, kind: str) -> None:
    from .usage_meter import record

    if args.format == "brief":
        lines = [
            f"{item['path']}:{item['line']} {item['excerpt']}"
            if "excerpt" in item
            else f"{item['path']}:{item['line']} {item['kind']} {item['name']}"
            for item in receipt["matches"]
        ]
        more = bool(receipt.get("truncated"))
        while len("\n".join(lines).encode()) > args.max_output_bytes - 96 and lines:
            lines.pop()
            more = True
        if more:
            lines.append(
                "[more results; narrow the query or increase max_results/max_output_bytes]"
            )
        output = "\n".join(lines)
    else:
        output = json.dumps(
            receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        if len(output.encode()) > args.max_output_bytes:
            from .planning_api import render

            output = render(
                receipt, format="json", max_output_bytes=args.max_output_bytes
            )
    try:
        baseline = sum(
            len(i["path"].encode())
            + len(i.get("excerpt", i.get("name", "")).encode())
            + 32
            for i in receipt["matches"]
        )
        record(
            args.root,
            command=kind + ":" + args.format,
            response_bytes=len(output.encode()),
            estimated_grep_bytes=baseline,
            cache_status=receipt.get("cache_status"),
            data_root=args.data_root,
        )
    except (OSError, ValueError):
        pass
    sys.stdout.write(output)


def _retrieval_defaults(args):
    from .usage_meter import adaptive_defaults

    count, budget = adaptive_defaults(
        args.root, data_root=args.data_root, format=args.format
    )
    if args.max_results is None:
        args.max_results = count
    if args.max_output_bytes is None:
        args.max_output_bytes = budget


def _context_search(args: argparse.Namespace) -> int:
    from .bounded_code_search import bounded_git_search

    _retrieval_defaults(args)
    receipt = bounded_git_search(
        Path(args.root),
        query=args.query,
        max_results=args.max_results,
        max_output_bytes=args.max_output_bytes,
        path_prefix=args.path_prefix,
        extensions=args.extension,
        data_root=args.data_root,
        record_usage=False,
    )
    _print_retrieval(args, receipt, "context search")
    return 0


def _context_index(args: argparse.Namespace) -> int:
    from .code_index import build_code_index

    receipt = build_code_index(
        Path(args.root),
        cache_path=args.cache_path,
        max_files=args.max_files,
    )
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    return 0


def _context_lookup(args: argparse.Namespace) -> int:
    from .code_index import lookup_code_index

    _retrieval_defaults(args)
    receipt = lookup_code_index(
        Path(args.root),
        query=args.query,
        cache_path=args.cache_path,
        max_results=args.max_results,
        max_output_bytes=args.max_output_bytes,
        data_root=args.data_root,
        record_usage=False,
        path_prefix=args.path_prefix,
        extensions=args.extension,
    )
    _print_retrieval(args, receipt, "context lookup")
    return 0


def _context_dependents(args: argparse.Namespace) -> int:
    from .code_index import find_dependents

    _retrieval_defaults(args)
    value = find_dependents(
        Path(args.root), query=args.query, max_results=args.max_results
    )
    _print_retrieval(args, value, "context dependents")
    return 0


def _status_projection_document(
    root: Path, packet: dict[str, Any], status_text: str, status_en_text: str
) -> dict[str, Any]:
    projection = {
        "schema_version": "context.status-projection/v1alpha1",
        "project_id": packet["project_id"],
        "revision": packet["revision"],
        "source_packet_sha256": packet["packet_sha256"],
        "status_sha256": hashlib.sha256(status_text.encode("utf-8")).hexdigest(),
        "status_en_sha256": hashlib.sha256(status_en_text.encode("utf-8")).hexdigest(),
        "state_write_authority": False,
        "completion_authority": False,
        "projection_sha256": "0" * 64,
    }
    projection["projection_sha256"] = hashlib.sha256(
        json.dumps(
            {
                key: value
                for key, value in projection.items()
                if key != "projection_sha256"
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return projection


def _status_projection_is_current(
    root: Path, expected: dict[str, Any], status_text: str, status_en_text: str
) -> bool:
    try:
        current = json.loads(
            (root / ".continuity/status-projection.json").read_text(encoding="utf-8")
        )
        actual_status = (root / ".continuity/STATUS.current.md").read_text(
            encoding="utf-8"
        )
        actual_status_en = (root / ".continuity/STATUS.current.en.md").read_text(
            encoding="utf-8"
        )
    except (OSError, json.JSONDecodeError):
        return False
    return (
        current == expected
        and actual_status == status_text
        and actual_status_en == status_en_text
    )


def _ensure_status_projection(root: Path, packet: dict[str, Any]) -> dict[str, Any]:
    from .status_projection import render_status_projection

    status_text = render_status_projection(packet, language="zh-CN")
    status_en_text = render_status_projection(packet, language="en")
    projection = _status_projection_document(root, packet, status_text, status_en_text)
    if not _status_projection_is_current(root, projection, status_text, status_en_text):
        _write_text_atomic(root / ".continuity/STATUS.current.md", status_text)
        _write_text_atomic(root / ".continuity/STATUS.current.en.md", status_en_text)
        _write_json_atomic(root / ".continuity/status-projection.json", projection)
        if not _status_projection_is_current(
            root, projection, status_text, status_en_text
        ):
            raise ValueError("status projection refresh could not be verified")
    return projection


def _status_render(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    with contextlib.redirect_stdout(io.StringIO()):
        _resume(
            argparse.Namespace(root=str(root), interaction_cursor=None, skill_lock=None)
        )
    packet = json.loads(
        (root / ".continuity/resume-packet.json").read_text(encoding="utf-8")
    )
    _ensure_status_projection(root, packet)
    status_path = root / ".continuity/STATUS.current.md"
    status_en_path = root / ".continuity/STATUS.current.en.md"
    print(
        json.dumps(
            {
                "status": "rendered",
                "project_id": packet["project_id"],
                "revision": packet["revision"],
                "status_path": str(status_path),
                "status_en_path": str(status_en_path),
            },
            sort_keys=True,
        )
    )
    return 0


def _parse_scope(raw: str) -> dict[str, str]:
    if not isinstance(raw, str) or ":" not in raw:
        raise ValueError("scope must use kind:reference")
    kind, reference = raw.split(":", 1)
    if not kind or not reference:
        raise ValueError("scope must use kind:reference")
    return {"scope_kind": kind, "scope_ref": reference}


def _load_current_attach_proposal(
    root: Path,
    project_id: str,
    *,
    verify_sources: bool,
) -> dict[str, Any]:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal

    path = root / ".continuity/attach-proposal.json"
    try:
        proposal = json.loads(path.read_text(encoding="utf-8"))
        validate_attach_proposal(root, proposal, verify_sources=verify_sources)
    except (OSError, json.JSONDecodeError, CanonicalAttachError) as exc:
        raise ValueError(
            str(exc) or "attach proposal is unavailable or invalid"
        ) from exc
    if proposal["project_id"] != project_id:
        raise ValueError("proposal project_id does not match project profile")
    return proposal


def _canonical_master_sha256(proposal: dict[str, Any]) -> str:
    sources = [item for item in proposal["sources"] if item["kind"] == "master"]
    if len(sources) != 1:
        raise ValueError("attach proposal must bind exactly one canonical master")
    return sources[0]["content_sha256"]


def _attach_source_digest(proposal: dict[str, Any]) -> str:
    return hashlib.sha256(
        "".join(source["content_sha256"] for source in proposal["sources"]).encode()
    ).hexdigest()


def _build_attach_evidence(
    proposal: dict[str, Any], *, observed_at: str | None = None
) -> dict[str, Any]:
    source_digest = _attach_source_digest(proposal)
    timestamp = observed_at or datetime.now(UTC).isoformat()
    return {
        "evidence_id": f"evidence-attach-{proposal['proposal_sha256'][:16]}",
        "kind": "artifact",
        "artifact_ref": f"artifact://sha256/{source_digest}",
        "content_sha256": source_digest,
        "validity": "verified",
        "observed_at": timestamp,
        "verified_at": timestamp,
    }


def _verified_attach_evidence(
    snapshot: dict[str, Any], proposal: dict[str, Any]
) -> dict[str, Any]:
    source_digest = _attach_source_digest(proposal)
    candidates = sorted(
        (
            item
            for item in snapshot["evidence"]
            if item["evidence_id"].startswith("evidence-attach-")
            and item["kind"] == "artifact"
            and item["content_sha256"] == source_digest
            and item["validity"] == "verified"
        ),
        key=lambda item: item["evidence_id"],
    )
    if not candidates:
        raise ValueError("current canonical source evidence is not in State")
    return candidates[0]


def _read_state_result(
    store: SQLiteStateStore,
    project_id: str,
) -> dict[str, Any]:
    import uuid

    from .state_mcp import READ_TOOL, RequestContext

    response = _state_service(store).call_tool(
        READ_TOOL,
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": f"cli-read-{uuid.uuid4().hex}",
            "project_id": project_id,
        },
        context=RequestContext("local-user", "local-cli"),
    )
    if not response["ok"]:
        raise ValueError(response["error"]["message"])
    return response["result"]


def _checkpoint_store(root: Path) -> LocalArtifactStore:
    store = LocalArtifactStore(root / ".continuity/artifacts")
    store.initialize()
    return store


def _checkpoint_ref_file(root: Path) -> Path:
    return root / ".continuity/checkpoint-ref.json"


def _transition_pending_checkpoint_file(root: Path) -> Path:
    return root / ".continuity/checkpoint-ref.transition-pending.json"


def _write_json_atomic(path: Path, document: dict[str, Any]) -> None:
    import uuid

    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = (
        json.dumps(
            document,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_text_atomic(path: Path, text: str) -> None:
    import uuid

    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _delivery_workspace_registry_file(root: Path) -> Path:
    return root / ".continuity/local/delivery-workspaces.json"


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _delivery_registry_digest(document: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            {key: value for key, value in document.items() if key != "registry_sha256"},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _git_common_dir_sha256(root: Path) -> str:
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise ValueError("transition_gate:workspace_git")
    return hashlib.sha256(
        str(Path(completed.stdout.strip()).resolve()).encode("utf-8")
    ).hexdigest()


def _validate_delivery_workspace_registry(
    root: Path,
    project: dict[str, Any],
    document: Any,
) -> dict[str, Any]:
    fields = {
        "schema_version",
        "project_id",
        "project_profile_sha256",
        "workspaces",
        "registry_sha256",
    }
    if (
        not isinstance(document, dict)
        or set(document) != fields
        or document.get("schema_version") != _DELIVERY_WORKSPACE_REGISTRY_SCHEMA_VERSION
        or document.get("project_id") != project["project_id"]
        or document.get("project_profile_sha256") != _file_sha256(_project_file(root))
        or document.get("registry_sha256") != _delivery_registry_digest(document)
        or not isinstance(document.get("workspaces"), list)
    ):
        raise ValueError("transition_gate:workspace_registry")
    seen: set[str] = set()
    for item in document["workspaces"]:
        if (
            not isinstance(item, dict)
            or set(item)
            != {
                "workspace_id",
                "workspace_root",
                "repository_sha256",
                "allowed_effects",
            }
            or not isinstance(item.get("workspace_id"), str)
            or _ID_RE.fullmatch(item["workspace_id"]) is None
            or item["workspace_id"] in seen
            or not isinstance(item.get("workspace_root"), str)
            or not Path(item["workspace_root"]).is_absolute()
            or not isinstance(item.get("repository_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", item["repository_sha256"]) is None
            or not isinstance(item.get("allowed_effects"), list)
            or not item["allowed_effects"]
            or item["allowed_effects"] != sorted(set(item["allowed_effects"]))
            or not set(item["allowed_effects"]) <= _DELIVERY_EFFECTS
        ):
            raise ValueError("transition_gate:workspace_registry")
        seen.add(item["workspace_id"])
    if document["workspaces"] != sorted(
        document["workspaces"], key=lambda item: item["workspace_id"]
    ):
        raise ValueError("transition_gate:workspace_registry")
    return document


def _load_delivery_workspace_registry(
    root: Path,
    project: dict[str, Any],
) -> dict[str, Any]:
    path = _delivery_workspace_registry_file(root)
    try:
        if path.is_symlink():
            raise ValueError("transition_gate:workspace_registry")
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("transition_gate:workspace_registry") from exc
    return _validate_delivery_workspace_registry(root, project, document)


def _workspace_register(args: argparse.Namespace) -> int:
    import yaml

    root = Path(args.root).resolve()
    project = _load_project(root)
    if _ID_RE.fullmatch(args.workspace_id) is None:
        raise ValueError("workspace identifier is invalid")
    allowed_effects = sorted(set(args.allow_effect))
    if (
        len(allowed_effects) != len(args.allow_effect)
        or not allowed_effects
        or not set(allowed_effects) <= _DELIVERY_EFFECTS
    ):
        raise ValueError("workspace allowed effects are invalid")
    workspace = Path(args.workspace_root).resolve()
    if not workspace.is_dir():
        raise ValueError("transition_gate:workspace_identity")
    project_repository = _git_common_dir_sha256(root)
    workspace_repository = _git_common_dir_sha256(workspace)
    if project_repository == workspace_repository:
        raise ValueError("transition_gate:workspace_repository")
    foreign_profile = workspace / ".continuity/project.yaml"
    if foreign_profile.is_file():
        try:
            foreign = yaml.safe_load(foreign_profile.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError("transition_gate:workspace_registry") from exc
        if (
            not isinstance(foreign, dict)
            or foreign.get("project_id") != project["project_id"]
        ):
            raise ValueError("transition_gate:workspace_foreign_authority")
    path = _delivery_workspace_registry_file(root)
    if path.exists():
        registry = _load_delivery_workspace_registry(root, project)
    else:
        registry = {
            "schema_version": _DELIVERY_WORKSPACE_REGISTRY_SCHEMA_VERSION,
            "project_id": project["project_id"],
            "project_profile_sha256": _file_sha256(_project_file(root)),
            "workspaces": [],
            "registry_sha256": "",
        }
    existing = next(
        (
            item
            for item in registry["workspaces"]
            if item["workspace_id"] == args.workspace_id
        ),
        None,
    )
    entry = {
        "workspace_id": args.workspace_id,
        "workspace_root": str(workspace),
        "repository_sha256": workspace_repository,
        "allowed_effects": allowed_effects,
    }
    if existing is not None and existing != entry:
        raise ValueError("transition_gate:workspace_registration_conflict")
    if existing is None:
        registry["workspaces"].append(entry)
        registry["workspaces"].sort(key=lambda item: item["workspace_id"])
    registry["registry_sha256"] = _delivery_registry_digest(registry)
    _validate_delivery_workspace_registry(root, project, registry)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(path, registry)
    path.chmod(0o600)
    print(
        json.dumps(
            {
                "status": "already-registered"
                if existing is not None
                else "registered",
                "project_id": project["project_id"],
                "workspace_id": args.workspace_id,
                "repository_sha256": workspace_repository,
                "allowed_effects": allowed_effects,
                "state_write_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _attach_plan(args: argparse.Namespace) -> int:
    from .canonical_attach import build_attach_proposal

    root = Path(args.root).resolve()
    project = _load_project(root)
    proposal = build_attach_proposal(
        root=root,
        project_id=project["project_id"],
        master_path=args.master,
        status_path=args.status,
        work_id=args.work_id,
        work_title=args.work_title,
        owner_ref=args.owner_ref,
        scope_refs=[_parse_scope(item) for item in args.scope],
        created_at=datetime.now(UTC).isoformat(),
    )
    path = root / ".continuity/attach-proposal.json"
    path.write_text(
        json.dumps(proposal, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "planned",
                "project_id": project["project_id"],
                "proposal": str(path),
                "proposal_sha256": proposal["proposal_sha256"],
                "state_write_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _refreshed_attach_proposal(
    root: Path,
    project_id: str,
    old: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    from .canonical_attach import build_attach_proposal

    paths = {item["kind"]: item["path"] for item in old["sources"]}
    refreshed = build_attach_proposal(
        root=root,
        project_id=project_id,
        master_path=paths["master"],
        status_path=paths["status"],
        work_id=old["work"]["work_id"],
        work_title=old["work"]["title"],
        owner_ref=old["work"]["owner_ref"],
        scope_refs=copy.deepcopy(old["work"]["scope_refs"]),
        created_at=datetime.now(UTC).isoformat(),
    )
    changed = sorted(
        source["kind"]
        for source in refreshed["sources"]
        for previous in old["sources"]
        if source["kind"] == previous["kind"]
        and source["content_sha256"] != previous["content_sha256"]
    )
    return refreshed, changed


def _attach_refresh(args: argparse.Namespace) -> int:
    """Rebind an existing proposal to current sources without State writes."""
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal

    root = Path(args.root).resolve()
    project = _load_project(root)
    proposal_path = root / args.proposal
    try:
        old = json.loads(proposal_path.read_text(encoding="utf-8"))
        validate_attach_proposal(root, old, verify_sources=False)
    except (OSError, json.JSONDecodeError, CanonicalAttachError) as exc:
        raise ValueError(
            str(exc) or "attach proposal is unavailable or invalid"
        ) from exc
    if old["project_id"] != project["project_id"]:
        raise ValueError("proposal project_id does not match project profile")
    refreshed, changed = _refreshed_attach_proposal(root, project["project_id"], old)
    if not changed:
        print(
            json.dumps(
                {
                    "status": "unchanged",
                    "project_id": project["project_id"],
                    "old_proposal_sha256": old["proposal_sha256"],
                    "proposal_sha256": old["proposal_sha256"],
                    "changed_sources": [],
                    "state_rebind_required": False,
                    "state_write_authority": False,
                },
                sort_keys=True,
            )
        )
        return 0
    _write_json_atomic(proposal_path, refreshed)
    print(
        json.dumps(
            {
                "status": "refreshed",
                "project_id": project["project_id"],
                "old_proposal_sha256": old["proposal_sha256"],
                "proposal_sha256": refreshed["proposal_sha256"],
                "changed_sources": changed,
                "state_rebind_required": True,
                "state_write_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _attach_approve(args: argparse.Namespace) -> int:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal
    from .state_mcp import CLAIM_TOOL, COMMIT_TOOL, RequestContext

    root = Path(args.root).resolve()
    project = _load_project(root)
    proposal_path = root / args.proposal
    try:
        proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
        validate_attach_proposal(root, proposal, verify_sources=True)
    except (OSError, json.JSONDecodeError, CanonicalAttachError) as exc:
        raise ValueError(str(exc)) from exc
    if proposal["project_id"] != project["project_id"]:
        raise ValueError("proposal project_id does not match project profile")
    if (
        _ID_RE.fullmatch(args.actor_ref) is None
        or _ID_RE.fullmatch(args.claim_id) is None
    ):
        raise ValueError("actor-ref and claim-id must be bounded identifiers")

    store = _open_state_store(root, project)
    current = store.read_project(project["project_id"])
    now = datetime.now(UTC)
    now_text = now.isoformat()
    source_digest = _attach_source_digest(proposal)
    evidence_id = f"evidence-attach-{proposal['proposal_sha256'][:16]}"
    evidence = {
        "evidence_id": evidence_id,
        "kind": "artifact",
        "artifact_ref": f"artifact://sha256/{source_digest}",
        "content_sha256": source_digest,
        "validity": "verified",
        "observed_at": now_text,
        "verified_at": now_text,
    }
    context = RequestContext(args.actor_ref, "local-attach-approved")
    service = _state_service(
        store,
        authorizer=_LocalAttachAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request: f"event-{request}",
    )
    initial_candidates = [
        item for item in current["works"] if item["work_id"] == "work-initial"
    ]
    unattached_baseline = (
        current["project"]["revision"] in {0, 1}
        and current["project"]["active_work_ids"] == []
        and current["project"]["primary_work_id"] is None
        and current["claims"] == []
        and len(current["works"]) == 1
        and len(initial_candidates) == 1
        and initial_candidates[0]["status"] == "proposed"
    )
    if not unattached_baseline:
        imported = next(
            (
                item
                for item in current["works"]
                if item["work_id"] == proposal["work"]["work_id"]
            ),
            None,
        )
        claim = next(
            (item for item in current["claims"] if item["claim_id"] == args.claim_id),
            None,
        )
        if imported is not None and claim is not None and claim["status"] == "active":
            if (
                imported["title"] != proposal["work"]["title"]
                or imported["owner_refs"] != [proposal["work"]["owner_ref"]]
                or imported["scope_refs"] != proposal["work"]["scope_refs"]
                or claim["actor_ref"] != args.actor_ref
                or claim["work_id"] != imported["work_id"]
            ):
                raise ValueError("active attach identity differs from the new proposal")
            evidence_by_id = {item["evidence_id"]: item for item in current["evidence"]}
            source_already_bound = any(
                evidence_by_id[item_id]["content_sha256"] == source_digest
                for item_id in imported["evidence_ids"]
            )
            if source_already_bound:
                print(
                    json.dumps(
                        {
                            "status": "already-attached",
                            "project_id": project["project_id"],
                            "revision": current["project"]["revision"],
                            "work_id": imported["work_id"],
                            "claim_id": claim["claim_id"],
                        },
                        sort_keys=True,
                    )
                )
                return 0
            refreshed_work = copy.deepcopy(imported)
            refreshed_work["evidence_ids"].append(evidence_id)
            refreshed_work["revision"] += 1
            refresh_request = {
                "schema_version": "context.state-mcp-request/v1alpha1",
                "request_id": f"attach-refresh-{proposal['proposal_sha256'][:16]}",
                "project_id": project["project_id"],
                "expected_revision": current["project"]["revision"],
                "causation_ref": f"attach:{proposal['proposal_sha256']}",
                "correlation_ref": f"project:{project['project_id']}",
                "supersedes_event_id": None,
                "changes": [
                    {
                        "collection": "evidence",
                        "object_id": evidence_id,
                        "value": evidence,
                    },
                    {
                        "collection": "works",
                        "object_id": refreshed_work["work_id"],
                        "value": refreshed_work,
                    },
                ],
            }
            refreshed = service.call_tool(COMMIT_TOOL, refresh_request, context=context)
            if not refreshed["ok"]:
                raise ValueError(refreshed["error"]["message"])
            print(
                json.dumps(
                    {
                        "status": "refreshed",
                        "project_id": project["project_id"],
                        "proposal_sha256": proposal["proposal_sha256"],
                        "revision": refreshed["result"]["revision"],
                        "work_id": refreshed_work["work_id"],
                        "claim_id": claim["claim_id"],
                    },
                    sort_keys=True,
                )
            )
            return 0
        raise ValueError("project state has advanced; attach requires a new proposal")

    initial_work = next(
        item for item in current["works"] if item["work_id"] == "work-initial"
    )
    initial_work = copy.deepcopy(initial_work)
    initial_work["status"] = "rejected"
    initial_work["revision"] += 1
    work = {
        "work_id": proposal["work"]["work_id"],
        "kind": "work",
        "title": proposal["work"]["title"],
        "status": "ready",
        "parent_work_id": None,
        "dependency_ids": [],
        "owner_refs": [proposal["work"]["owner_ref"]],
        "scope_refs": copy.deepcopy(proposal["work"]["scope_refs"]),
        "overlap_candidate_ids": [],
        "dedupe_status": "clear",
        "supersedes_work_id": None,
        "evidence_ids": [evidence_id],
        "blocker_ids": [],
        "revision": 0,
    }
    request_id = f"attach-{proposal['proposal_sha256'][:16]}"
    commit_request = {
        "schema_version": "context.state-mcp-request/v1alpha1",
        "request_id": request_id,
        "project_id": project["project_id"],
        "expected_revision": current["project"]["revision"],
        "causation_ref": f"attach:{proposal['proposal_sha256']}",
        "correlation_ref": f"project:{project['project_id']}",
        "supersedes_event_id": None,
        "changes": [
            {"collection": "works", "object_id": "work-initial", "value": initial_work},
            {"collection": "evidence", "object_id": evidence_id, "value": evidence},
            {"collection": "works", "object_id": work["work_id"], "value": work},
        ],
    }
    committed = service.call_tool(COMMIT_TOOL, commit_request, context=context)
    if not committed["ok"]:
        raise ValueError(committed["error"]["message"])
    claim_request = {
        "schema_version": "context.state-mcp-request/v1alpha1",
        "request_id": f"{request_id}-claim",
        "project_id": project["project_id"],
        "expected_revision": committed["result"]["revision"],
        "work_id": work["work_id"],
        "claim_id": args.claim_id,
        "scope_owners": copy.deepcopy(work["scope_refs"]),
        "lease_expires_at": (now + timedelta(hours=8)).isoformat(),
        "causation_ref": f"attach:{proposal['proposal_sha256']}",
        "correlation_ref": f"project:{project['project_id']}",
    }
    claimed = service.call_tool(CLAIM_TOOL, claim_request, context=context)
    if not claimed["ok"]:
        raise ValueError(claimed["error"]["message"])
    print(
        json.dumps(
            {
                "status": "attached",
                "project_id": project["project_id"],
                "proposal_sha256": proposal["proposal_sha256"],
                "work_id": work["work_id"],
                "claim_id": args.claim_id,
                "revision": claimed["result"]["revision"],
                "state_write_authority": True,
            },
            sort_keys=True,
        )
    )
    return 0


def _resume(args: argparse.Namespace) -> int:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal
    from .recovery_envelope import (
        RecoveryEnvelopeError,
        compose_recovery_envelope,
        load_interaction_cursor,
        load_recovery_skill_lock,
    )

    if getattr(args, "task_id", None):
        from .worker_dispatch import dispatch

        result = dispatch(
            args.root,
            data_root=args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            model=args.model,
            effort=args.effort,
            assignee=args.assignee,
            resume=True,
            continuation=args.continuation_text
            or "Continue the assigned task; preserve completed progress.",
            dry_run=args.dry_run,
            background=args.background,
            retry=args.retry,
            timeout_seconds=getattr(args, "timeout_seconds", None),
            idle_timeout_seconds=getattr(args, "idle_timeout_seconds", None),
            controller=getattr(args, "controller", None),
            controller_token=getattr(args, "controller_token", None),
            resume_job=getattr(args, "resume_job", None),
            force=getattr(args, "force", False),
            force_reason=getattr(args, "force_reason", None),
        )
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get("status") in {"failed", "interrupted"} else 0
    root = Path(args.root).resolve()
    persist = getattr(args, "persist", True)
    project = _load_project(root)
    proposal_path = root / ".continuity/attach-proposal.json"
    try:
        proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
        validate_attach_proposal(root, proposal, verify_sources=False)
    except (OSError, json.JSONDecodeError, CanonicalAttachError) as exc:
        raise ValueError("attach proposal is unavailable or invalid") from exc
    try:
        validate_attach_proposal(root, proposal, verify_sources=True)
        source_fresh = True
    except CanonicalAttachError:
        source_fresh = False

    store = _open_state_store(root, project)
    read_result = _read_state_result(store, project["project_id"])
    snapshot = read_result["snapshot"]
    active_ids = snapshot["project"]["active_work_ids"]
    primary_work_id = snapshot["project"]["primary_work_id"]
    idle = not active_ids and primary_work_id is None
    if not idle and (len(active_ids) != 1 or primary_work_id != active_ids[0]):
        raise ValueError("resume requires one active Work or a valid idle State")
    if idle:
        if any(item["status"] == "active" for item in snapshot["claims"]):
            raise ValueError("idle resume cannot retain an active claim")
        work = None
        claim = None
        lease_valid = True
    else:
        work = next(
            item for item in snapshot["works"] if item["work_id"] == active_ids[0]
        )
        claims = [
            item
            for item in snapshot["claims"]
            if item["work_id"] == work["work_id"] and item["status"] == "active"
        ]
        if len(claims) != 1:
            raise ValueError("resume requires exactly one active claim")
        claim = claims[0]
        now = datetime.now(UTC)
        lease_expires = datetime.fromisoformat(
            claim["lease_expires_at"].replace("Z", "+00:00")
        )
        lease_valid = lease_expires > now
    event_head = read_result["event_head"]
    if event_head is None:
        raise ValueError("resume requires an append-only Event head")
    try:
        checkpoint_ref = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("resume requires a valid checkpoint ref") from exc
    try:
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
    except CheckpointStaleError as exc:
        if not persist:
            raise ValueError("inspect requires a current verified checkpoint") from exc
        if not idle or not source_fresh:
            raise ValueError(str(exc)) from exc
        checkpoint_ref = publish_checkpoint(
            read_result,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
    except CheckpointError as exc:
        raise ValueError(str(exc)) from exc
    try:
        interaction_cursor = load_interaction_cursor(args.interaction_cursor)
        skill_lock = load_recovery_skill_lock(args.skill_lock)
    except RecoveryEnvelopeError as exc:
        raise ValueError(str(exc)) from exc
    current_decision_ids = set(snapshot["project"]["current_decision_ids"])
    active_constraint_ids = set(snapshot["project"]["active_constraint_ids"])
    open_blocker_ids = set(snapshot["project"]["open_blocker_ids"])
    next_action = "activate-next-work" if idle else "continue-active-work"
    if (
        not idle
        and interaction_cursor is not None
        and interaction_cursor["response_mode"] == "answer-current-input"
    ):
        next_action = "answer-current-input"
    stale_context = not source_fresh or not lease_valid
    if idle and not source_fresh:
        next_action = "rebind-source-and-activate-next-work"
    elif stale_context:
        next_action = "inspect-current-state-before-continue"
        if work is not None:
            work = copy.deepcopy(work)
            work["title"] = f"[STALE RECOVERY] {work['title']}"
    packet = compose_recovery_envelope(
        project_id=project["project_id"],
        revision=snapshot["project"]["revision"],
        event_head=event_head,
        checkpoint_ref=checkpoint_ref.to_document(),
        active_work=(
            None
            if work is None
            else {
                key: copy.deepcopy(work[key])
                for key in (
                    "work_id",
                    "title",
                    "status",
                    "revision",
                    "scope_refs",
                    "evidence_ids",
                )
            }
        ),
        claim=(
            None
            if claim is None
            else {
                key: copy.deepcopy(claim[key])
                for key in (
                    "claim_id",
                    "actor_ref",
                    "status",
                    "lease_expires_at",
                    "scope_owners",
                )
            }
        ),
        current_decisions=[
            {
                "decision_id": item["decision_id"],
                "statement": item["statement"],
                "evidence_ids": copy.deepcopy(item["evidence_ids"]),
            }
            for item in snapshot["decisions"]
            if item["decision_id"] in current_decision_ids
            and item["status"] == "accepted"
        ],
        current_constraints=[
            {
                "constraint_id": item["constraint_id"],
                "statement": item["statement"],
                "scope_work_ids": copy.deepcopy(item["scope_work_ids"]),
                "evidence_ids": copy.deepcopy(item["evidence_ids"]),
            }
            for item in snapshot["constraints"]
            if item["constraint_id"] in active_constraint_ids
            and item["status"] == "active"
        ],
        open_blockers=[
            {
                "blocker_id": item["blocker_id"],
                "reason": item["reason"],
                "blocked_work_ids": copy.deepcopy(item["blocked_work_ids"]),
                "evidence_ids": copy.deepcopy(item["evidence_ids"]),
            }
            for item in snapshot["blockers"]
            if item["blocker_id"] in open_blocker_ids and item["status"] == "open"
        ],
        return_point_work_id=(
            None
            if work is None
            else (work.get("return_point_work_id") or work.get("parent_work_id"))
        ),
        effect_high_watermark=snapshot["project"]["effect_high_watermark"],
        proposal_sha256=proposal["proposal_sha256"],
        source_fresh=source_fresh,
        lease_valid=lease_valid,
        next_action=next_action,
        interaction_cursor=interaction_cursor,
        skill_lock=skill_lock,
    )
    if persist:
        path = root / ".continuity/resume-packet.json"
        _write_json_atomic(path, packet)
        try:
            _ensure_status_projection(root, packet)
        except (OSError, ValueError) as exc:
            raise ValueError("status projection refresh failed") from exc
    print(json.dumps(packet, ensure_ascii=False, sort_keys=True))
    return 0


def _inspect(args: argparse.Namespace) -> int:
    return _resume(
        argparse.Namespace(
            root=args.root,
            interaction_cursor=None,
            skill_lock=None,
            persist=False,
        )
    )


def _capture_json_handler(handler: Any, args: argparse.Namespace) -> dict[str, Any]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = handler(args)
    if result not in (None, 0):
        raise ValueError("continuation operation failed")
    try:
        document = json.loads(output.getvalue().strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise ValueError("continuation operation returned invalid JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("continuation operation returned an invalid document")
    return document


def _autorun_ledger(root: Path) -> "sqlite3.Connection":
    import sqlite3

    path = root / ".continuity/autorun.sqlite3"
    connection = sqlite3.connect(path, timeout=2.0)
    connection.execute("PRAGMA busy_timeout = 2000")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS continuation_runs (
            session_sha256 TEXT NOT NULL,
            project_root_sha256 TEXT NOT NULL,
            checkpoint_digest TEXT NOT NULL,
            claim_id TEXT NOT NULL,
            next_action TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (session_sha256, project_root_sha256, checkpoint_digest, claim_id)
        )
        """
    )
    return connection


def _autorun_resume_packet(root: Path) -> dict[str, Any]:
    return _capture_json_handler(
        _resume,
        argparse.Namespace(root=str(root), interaction_cursor=None, skill_lock=None),
    )


def _autorun_reclaim_id(session_id: str, claim_id: str, checkpoint_digest: str) -> str:
    digest = hashlib.sha256(
        f"{session_id}:{claim_id}:{checkpoint_digest}".encode("utf-8")
    ).hexdigest()
    return f"autorun-reclaim-{digest[:40]}"


def _autorun_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _autorun(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    session_id = args.session_id
    if (
        not isinstance(session_id, str)
        or not session_id.strip()
        or len(session_id) > 256
    ):
        raise ValueError("session-id must be a bounded non-empty string")
    if args.actor_ref is not None and _STATE_ID_RE.fullmatch(args.actor_ref) is None:
        raise ValueError("actor-ref must be a bounded identifier")
    if args.claim_id is not None and _STATE_ID_RE.fullmatch(args.claim_id) is None:
        raise ValueError("claim-id must be a bounded identifier")
    if type(args.max_attempts) is not int or not 1 <= args.max_attempts <= 5:
        raise ValueError("max-attempts must be between 1 and 5")
    if (
        type(args.heartbeat_window_ms) is not int
        or not 0 <= args.heartbeat_window_ms <= 86_400_000
    ):
        raise ValueError("heartbeat-window-ms is outside the allowed range")

    packet: dict[str, Any] | None = None
    recovery_receipts: list[dict[str, Any]] = []
    for _ in range(args.max_attempts):
        try:
            packet = _autorun_resume_packet(root)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "project_id": None,
                        "failed_gate": "resume",
                        "error": str(exc),
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        active = packet.get("active_work")
        claim = packet.get("claim")
        checkpoint = packet.get("checkpoint_ref")
        if not isinstance(active, dict) or not isinstance(claim, dict):
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "project_id": packet.get("project_id"),
                        "failed_gate": "active_work",
                        "next_action": packet.get("next_action"),
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        if args.actor_ref is not None and claim.get("actor_ref") != args.actor_ref:
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "failed_gate": "actor_ref",
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        if args.claim_id is not None and claim.get("claim_id") != args.claim_id:
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "failed_gate": "claim_id",
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        if not isinstance(checkpoint, dict) or not isinstance(
            checkpoint.get("digest"), str
        ):
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "failed_gate": "checkpoint",
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        claim_id = claim.get("claim_id")
        actor_ref = claim.get("actor_ref")
        if not isinstance(claim_id, str) or not isinstance(actor_ref, str):
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "failed_gate": "claim",
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        lease_expires = claim.get("lease_expires_at")
        try:
            lease_at = datetime.fromisoformat(str(lease_expires).replace("Z", "+00:00"))
        except ValueError:
            print(
                json.dumps(
                    {
                        "status": "paused",
                        "failed_gate": "lease",
                        "state_event_created": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        now = datetime.now(UTC)
        lease_valid = lease_at > now
        source_fresh = packet.get("source_fresh") is True
        heartbeat_due = lease_valid and (
            lease_at - now <= timedelta(milliseconds=args.heartbeat_window_ms)
        )
        if not source_fresh or not lease_valid or heartbeat_due:
            action = "heartbeat" if lease_valid else "reclaim"
            recover_args = argparse.Namespace(
                root=str(root),
                action=action,
                claim_id=claim_id,
                actor_ref=actor_ref,
                new_claim_id=(
                    None
                    if action == "heartbeat"
                    else _autorun_reclaim_id(session_id, claim_id, checkpoint["digest"])
                ),
                lease_ttl_ms=28_800_000,
            )
            try:
                receipt = _capture_json_handler(_work_recover, recover_args)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(
                    json.dumps(
                        {
                            "status": "paused",
                            "project_id": packet.get("project_id"),
                            "failed_gate": "source_fresh"
                            if not source_fresh
                            else "lease_valid",
                            "error": str(exc),
                            "state_event_created": False,
                        },
                        sort_keys=True,
                    )
                )
                return 2
            recovery_receipts.append(receipt)
            continue
        ledger = _autorun_ledger(root)
        try:
            ledger.execute("BEGIN IMMEDIATE")
            key = (
                _autorun_hash(session_id),
                _autorun_hash(str(root)),
                checkpoint["digest"],
                claim_id,
            )
            existing = ledger.execute(
                "SELECT 1 FROM continuation_runs WHERE session_sha256 = ? AND project_root_sha256 = ? AND checkpoint_digest = ? AND claim_id = ?",
                key,
            ).fetchone()
            if existing is not None:
                ledger.commit()
                print(
                    json.dumps(
                        {
                            "status": "already-continued",
                            "project_id": packet.get("project_id"),
                            "work_id": active.get("work_id"),
                            "claim_id": claim_id,
                            "checkpoint_digest": checkpoint["digest"],
                            "next_action": packet.get("next_action"),
                            "resume_packet": packet,
                            "state_event_created": False,
                            "recovery_receipts": recovery_receipts,
                        },
                        sort_keys=True,
                    )
                )
                return 0
            ledger.execute(
                "INSERT INTO continuation_runs (session_sha256, project_root_sha256, checkpoint_digest, claim_id, next_action, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (*key, str(packet.get("next_action")), now.isoformat()),
            )
            ledger.commit()
        finally:
            ledger.close()
        print(
            json.dumps(
                {
                    "status": "continued",
                    "project_id": packet.get("project_id"),
                    "work_id": active.get("work_id"),
                    "claim_id": claim_id,
                    "checkpoint_digest": checkpoint["digest"],
                    "next_action": packet.get("next_action"),
                    "resume_packet": packet,
                    "state_event_created": False,
                    "recovery_receipts": recovery_receipts,
                },
                sort_keys=True,
            )
        )
        return 0
    print(
        json.dumps(
            {
                "status": "paused",
                "failed_gate": "continuation_retry_exhausted",
                "state_event_created": False,
            },
            sort_keys=True,
        )
    )
    return 2


def _refresh_projection_after_state_change(root: Path) -> dict[str, Any]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        _resume(
            argparse.Namespace(root=str(root), interaction_cursor=None, skill_lock=None)
        )
    packet = json.loads(output.getvalue())
    projection = _ensure_status_projection(root, packet)
    return {
        "projection_revision": projection["revision"],
        "projection_path": str(root / ".continuity/STATUS.current.md"),
        "projection_stale": False,
    }


def _checkpoint_create(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    project = _load_project(root)
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=True,
    )
    store = _open_state_store(root, project)
    read_result = _read_state_result(store, project["project_id"])
    artifact_store = _checkpoint_store(root)
    try:
        checkpoint_ref = publish_checkpoint(
            read_result,
            artifact_store,
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
    except CheckpointError as exc:
        raise ValueError(str(exc)) from exc
    _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
    print(
        json.dumps(
            {
                "status": "created",
                "project_id": project["project_id"],
                "revision": read_result["revision"],
                "event_head": read_result["event_head"],
                "checkpoint_ref": checkpoint_ref.to_document(),
            },
            sort_keys=True,
        )
    )
    return 0


def _checkpoint_verify(args: argparse.Namespace) -> int:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal

    root = Path(args.root).resolve()
    project = _load_project(root)
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=False,
    )
    state_store = _open_state_store(root, project)
    read_result = _read_state_result(state_store, project["project_id"])
    try:
        validate_attach_proposal(root, proposal, verify_sources=True)
    except CanonicalAttachError:
        print(
            json.dumps(
                {
                    "status": "denied",
                    "project_id": project["project_id"],
                    "revision": read_result["revision"],
                    "event_head": read_result["event_head"],
                    "failed_gate": "source_rebind_required",
                    "state_changed": False,
                    "next_action": "rebind-source-and-activate-next-work",
                },
                sort_keys=True,
            )
        )
        return 2
    try:
        checkpoint_ref = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("checkpoint ref is unavailable or invalid") from exc
    try:
        restored = restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=read_result["snapshot"]["project"][
                "governance_ref"
            ],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
    except CheckpointError as exc:
        raise ValueError(str(exc)) from exc
    print(
        json.dumps(
            {
                "status": "verified",
                "project_id": project["project_id"],
                "revision": restored.manifest["revision"],
                "event_head": restored.manifest["event_head"],
                "active_work_ids": restored.manifest["active_work_ids"],
                "primary_work_id": restored.manifest["primary_work_id"],
                "checkpoint_ref": checkpoint_ref.to_document(),
            },
            sort_keys=True,
        )
    )
    return 0


def _completion_evidence(
    root: Path,
    checkpoint_ref: ArtifactRef,
    evidence_files: list[str],
    *,
    observed_at: str,
) -> list[dict[str, Any]]:
    artifact_store = _checkpoint_store(root)
    evidence = [
        {
            "evidence_id": f"evidence-checkpoint-{checkpoint_ref.digest[:16]}",
            "kind": "artifact",
            "artifact_ref": checkpoint_ref.uri,
            "content_sha256": checkpoint_ref.digest,
            "validity": "verified",
            "observed_at": observed_at,
            "verified_at": observed_at,
        }
    ]
    seen = {evidence[0]["evidence_id"]}
    for raw_path in evidence_files:
        path = Path(raw_path).resolve()
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"evidence file is unavailable or invalid: {path}")
        size = path.stat().st_size
        if size <= 0 or size > 16 * 1024 * 1024:
            raise ValueError(f"evidence file is outside the 16 MiB bound: {path}")
        ref = artifact_store.put_bytes(path.read_bytes())
        evidence_id = f"evidence-test-{ref.digest[:16]}"
        if evidence_id in seen:
            continue
        seen.add(evidence_id)
        evidence.append(
            {
                "evidence_id": evidence_id,
                "kind": "test",
                "artifact_ref": ref.uri,
                "content_sha256": ref.digest,
                "validity": "verified",
                "observed_at": observed_at,
                "verified_at": observed_at,
            }
        )
    if len(evidence) == 1:
        raise ValueError("at least one non-checkpoint evidence file is required")
    return evidence


def _verified_workspace(
    project_root: Path,
    workspace_root: str,
    *,
    expected_head: str,
    expected_ref: str | None,
) -> dict[str, Any]:
    workspace = Path(workspace_root).resolve()
    if not workspace.is_dir() or re.fullmatch(r"[0-9a-f]{40}", expected_head) is None:
        raise ValueError("transition_gate:workspace_identity")

    def git(root: Path, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError("transition_gate:workspace_git")
        return completed.stdout.strip()

    project_common = Path(
        git(project_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    workspace_common = Path(
        git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    if project_common.resolve() != workspace_common.resolve():
        raise ValueError("transition_gate:workspace_repository")
    head_commit = git(workspace, "rev-parse", "HEAD")
    if head_commit != expected_head:
        raise ValueError("transition_gate:workspace_head")
    if git(workspace, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("transition_gate:workspace_clean")
    expected_ref_commit: str | None = None
    if expected_ref is not None:
        if not expected_ref.strip() or len(expected_ref) > 500:
            raise ValueError("transition_gate:workspace_ref")
        expected_ref_commit = git(workspace, "rev-parse", "--verify", expected_ref)
        if expected_ref_commit != head_commit:
            raise ValueError("transition_gate:workspace_ref")
    return {
        "head_commit": head_commit,
        "clean": True,
        "expected_ref": expected_ref,
        "expected_ref_commit": expected_ref_commit,
    }


def _verified_delivery_workspace(
    project_root: Path,
    workspace_root: str,
    *,
    workspace_id: str | None,
    allowed_effects: list[str],
    expected_head: str,
    expected_ref: str | None,
) -> dict[str, Any]:
    """Bind delivery authority to the exact committed base and pending patch."""
    workspace = Path(workspace_root).resolve()
    if not workspace.is_dir() or re.fullmatch(r"[0-9a-f]{40}", expected_head) is None:
        raise ValueError("transition_gate:workspace_identity")

    def git_text(root: Path, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError("transition_gate:workspace_git")
        return completed.stdout.strip()

    def git_bytes(root: Path, *arguments: str) -> bytes:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError("transition_gate:workspace_git")
        return completed.stdout

    project_common = Path(
        git_text(
            project_root,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        )
    )
    workspace_common = Path(
        git_text(
            workspace,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        )
    )
    external_workspace = project_common.resolve() != workspace_common.resolve()
    repository_sha256 = _git_common_dir_sha256(workspace)
    registry_sha256: str | None = None
    if external_workspace:
        if workspace_id is None:
            raise ValueError("transition_gate:workspace_repository")
        project = _load_project(project_root)
        registry = _load_delivery_workspace_registry(project_root, project)
        registry_sha256 = registry["registry_sha256"]
        registered = next(
            (
                item
                for item in registry["workspaces"]
                if item["workspace_id"] == workspace_id
            ),
            None,
        )
        if (
            registered is None
            or Path(registered["workspace_root"]).resolve() != workspace
            or registered["repository_sha256"] != repository_sha256
            or not set(allowed_effects) <= set(registered["allowed_effects"])
        ):
            raise ValueError("transition_gate:workspace_registration")
    elif workspace_id is not None:
        raise ValueError("transition_gate:workspace_registration")
    head_commit = git_text(workspace, "rev-parse", "HEAD")
    if head_commit != expected_head:
        raise ValueError("transition_gate:workspace_head")
    expected_ref_commit: str | None = None
    if expected_ref is not None:
        if not expected_ref.strip() or len(expected_ref) > 500:
            raise ValueError("transition_gate:workspace_ref")
        expected_ref_commit = git_text(workspace, "rev-parse", "--verify", expected_ref)
        if expected_ref_commit != head_commit:
            raise ValueError("transition_gate:workspace_ref")

    status = git_bytes(
        workspace,
        "status",
        "--porcelain=v2",
        "-z",
        "--untracked-files=all",
    )
    delta = hashlib.sha256(b"context.workspace-delta/v1alpha1\0")
    tracked_diff = git_bytes(workspace, "diff", "--binary", "HEAD", "--")
    delta.update(len(tracked_diff).to_bytes(8, "big"))
    delta.update(tracked_diff)
    untracked = git_bytes(
        workspace,
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
    ).split(b"\0")
    for encoded_path in sorted(item for item in untracked if item):
        relative = Path(os.fsdecode(encoded_path))
        candidate = (workspace / relative).resolve(strict=False)
        try:
            candidate.relative_to(workspace)
        except ValueError as exc:
            raise ValueError("transition_gate:workspace_path") from exc
        payload = (
            os.readlink(workspace / relative).encode("utf-8")
            if (workspace / relative).is_symlink()
            else (workspace / relative).read_bytes()
        )
        delta.update(len(encoded_path).to_bytes(8, "big"))
        delta.update(encoded_path)
        delta.update(len(payload).to_bytes(8, "big"))
        delta.update(hashlib.sha256(payload).digest())
    return {
        "workspace_id": workspace_id,
        "external_workspace": external_workspace,
        "repository_sha256": repository_sha256,
        "registry_sha256": registry_sha256,
        "head_commit": head_commit,
        "clean": not bool(status),
        "worktree_delta_sha256": delta.hexdigest(),
        "expected_ref": expected_ref,
        "expected_ref_commit": expected_ref_commit,
    }


def _work_complete(args: argparse.Namespace) -> int:
    from .state_mcp import (
        LOCAL_WORK_COMPLETION_REQUEST_SCHEMA_VERSION,
        LOCAL_WORK_COMPLETION_TOOL,
        RequestContext,
    )

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (args.work_id, args.claim_id, args.actor_ref):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("Work, claim, and actor identifiers must be bounded")
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=True,
    )
    try:
        checkpoint_ref = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("checkpoint ref is unavailable or invalid") from exc
    state_store = _open_state_store(root, project)
    read_result = _read_state_result(state_store, project["project_id"])
    snapshot = read_result["snapshot"]
    work = next(
        (item for item in snapshot["works"] if item["work_id"] == args.work_id),
        None,
    )
    claim = next(
        (item for item in snapshot["claims"] if item["claim_id"] == args.claim_id),
        None,
    )
    already_completed = (
        work is not None
        and claim is not None
        and work["status"] == "completed"
        and claim["status"] == "released"
        and claim["work_id"] == work["work_id"]
        and claim["actor_ref"] == args.actor_ref
    )
    if already_completed:
        evidence_by_sha = {
            item["content_sha256"]
            for item in snapshot["evidence"]
            if item["evidence_id"] in work["evidence_ids"]
            and item["validity"] == "verified"
        }
        for raw_path in args.evidence_file:
            path = Path(raw_path).resolve()
            if (
                not path.is_file()
                or path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() not in evidence_by_sha
            ):
                raise ValueError("completed Work evidence does not match the retry")
        final_checkpoint = publish_checkpoint(
            read_result,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        restore_checkpoint(
            final_checkpoint,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
        _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
        projection_receipt = _refresh_projection_after_state_change(root)
        print(
            json.dumps(
                {
                    "status": "already-completed",
                    "project_id": project["project_id"],
                    "work_id": args.work_id,
                    "claim_id": args.claim_id,
                    "revision": read_result["revision"],
                    "event_head": read_result["event_head"],
                    "checkpoint_ref": final_checkpoint.to_document(),
                    "checkpoint_verified": True,
                    "evidence_ids": work["evidence_ids"],
                    **projection_receipt,
                },
                sort_keys=True,
            )
        )
        return 0
    if not already_completed:
        try:
            restore_checkpoint(
                checkpoint_ref,
                _checkpoint_store(root),
                expected_project_id=project["project_id"],
                expected_revision=read_result["revision"],
                expected_event_head=read_result["event_head"],
                expected_governance_ref=snapshot["project"]["governance_ref"],
                expected_plan_sha256=_canonical_master_sha256(proposal),
                expected_registry_digest=read_result["registry_digest"],
            )
        except CheckpointError as exc:
            raise ValueError(str(exc)) from exc
    now_text = datetime.now(UTC).isoformat()
    evidence = _completion_evidence(
        root,
        checkpoint_ref,
        args.evidence_file,
        observed_at=now_text,
    )
    evidence_digest = hashlib.sha256(
        json.dumps(
            [item["content_sha256"] for item in evidence],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    request = {
        "schema_version": LOCAL_WORK_COMPLETION_REQUEST_SCHEMA_VERSION,
        "request_id": f"complete-{args.work_id}-{evidence_digest[:16]}",
        "project_id": project["project_id"],
        "expected_revision": read_result["revision"],
        "work_id": args.work_id,
        "claim_id": args.claim_id,
        "checkpoint_ref": checkpoint_ref.to_document(),
        "evidence": evidence,
        "causation_ref": f"verification:{evidence_digest}",
        "correlation_ref": f"checkpoint:{checkpoint_ref.digest}",
    }
    service = _state_service(
        state_store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
    )
    response = service.call_tool(
        LOCAL_WORK_COMPLETION_TOOL,
        request,
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
    )
    if not response["ok"]:
        raise ValueError(response["error"]["message"])
    result = response["result"]
    final_checkpoint = publish_checkpoint(
        {
            "snapshot": result["snapshot"],
            "revision": result["revision"],
            "event_head": result["event_head"],
            "registry_digest": result["registry_digest"],
            "capabilities": result["capabilities"],
        },
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    restore_checkpoint(
        final_checkpoint,
        _checkpoint_store(root),
        expected_project_id=project["project_id"],
        expected_revision=result["revision"],
        expected_event_head=result["event_head"],
        expected_governance_ref=result["snapshot"]["project"]["governance_ref"],
        expected_plan_sha256=_canonical_master_sha256(proposal),
        expected_registry_digest=result["registry_digest"],
    )
    _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
    projection_receipt = _refresh_projection_after_state_change(root)
    print(
        json.dumps(
            {
                "status": (
                    "already-completed" if result["already_completed"] else "completed"
                ),
                "project_id": project["project_id"],
                "work_id": args.work_id,
                "claim_id": args.claim_id,
                "revision": result["revision"],
                "event_head": result["event_head"],
                "checkpoint_ref": final_checkpoint.to_document(),
                "checkpoint_verified": True,
                "evidence_ids": result["evidence_ids"],
                **projection_receipt,
            },
            sort_keys=True,
        )
    )
    return 0


def _work_transition(args: argparse.Namespace) -> int:
    from .state_mcp import (
        LOCAL_WORK_TRANSITION_REQUEST_SCHEMA_VERSION,
        LOCAL_WORK_TRANSITION_TOOL,
        RequestContext,
    )

    root = Path(args.root).resolve()
    project = _load_project(root)
    store = _open_state_store(root, project)
    before = _read_state_result(store, project["project_id"])
    before_event_head = copy.deepcopy(before["event_head"])
    pending_checkpoint_path = _transition_pending_checkpoint_file(root)

    def deny(gate: str, *, code: str = "integrity", message: str | None = None) -> int:
        current = _read_state_result(store, project["project_id"])
        rollback_verified = (
            current["revision"] == before["revision"]
            and current["event_head"] == before_event_head
        )
        if pending_checkpoint_path.exists():
            pending_checkpoint_path.unlink()
        print(
            json.dumps(
                {
                    "status": "denied",
                    "project_id": project["project_id"],
                    "failed_gate": gate,
                    "error_code": code,
                    "message": message or f"transition gate failed: {gate}",
                    "revision": current["revision"],
                    "event_head": current["event_head"],
                    "rollback_verified": rollback_verified,
                    "state_changed": not rollback_verified,
                    "next_action": f"satisfy-gate:{gate}",
                    "completion_authority": False,
                },
                sort_keys=True,
            )
        )
        return 2

    for value in (
        args.work_id,
        args.claim_id,
        args.actor_ref,
        args.return_work_id,
        args.successor_claim_id,
        args.resolved_blocker_id,
    ):
        if _STATE_ID_RE.fullmatch(value) is None:
            return deny("transition_identity", code="invalid_request")
    if args.work_id == args.return_work_id:
        return deny("predeclared_return_point", code="invalid_request")
    successor_scopes = [_parse_scope(item) for item in args.successor_scope]
    remaining_id = args.remaining_blocker_id
    remaining_reason = args.remaining_blocker_reason
    if (remaining_id is None) != (remaining_reason is None):
        return deny("remaining_blocker_contract", code="invalid_request")
    if remaining_id is not None and (
        _STATE_ID_RE.fullmatch(remaining_id) is None
        or not remaining_reason.strip()
        or len(remaining_reason.strip()) > 2_000
    ):
        return deny("remaining_blocker_contract", code="invalid_request")

    try:
        proposal = _load_current_attach_proposal(
            root,
            project["project_id"],
            verify_sources=True,
        )
    except ValueError as exc:
        return deny("source_fresh", message=str(exc))
    try:
        workspace_common = _git_common_dir_sha256(Path(args.workspace_root).resolve())
        project_common = _git_common_dir_sha256(root)
        if workspace_common == project_common:
            workspace = _verified_workspace(
                root,
                args.workspace_root,
                expected_head=args.expected_head,
                expected_ref=args.expected_ref,
            )
        else:
            repo_scopes = [
                scope["scope_ref"]
                for scope in successor_scopes
                if scope["scope_kind"] == "repo"
            ]
            if len(repo_scopes) != 1:
                raise ValueError("transition_gate:workspace_repository")
            repo_ref = repo_scopes[0]
            if repo_ref.startswith("repo://"):
                workspace_id = repo_ref.removeprefix("repo://")
            elif repo_ref.startswith("//"):
                # CLI scope parsing historically stores `repo://id` as kind
                # `repo` with reference `//id`; accept both encodings.
                workspace_id = repo_ref.removeprefix("//")
            else:
                workspace_id = repo_ref
            if not workspace_id or _ID_RE.fullmatch(workspace_id) is None:
                raise ValueError("transition_gate:workspace_repository")
            effect_scopes = [
                scope["scope_ref"]
                for scope in successor_scopes
                if scope["scope_kind"] == "effect"
            ]
            workspace = _verified_delivery_workspace(
                root,
                args.workspace_root,
                workspace_id=workspace_id,
                allowed_effects=effect_scopes,
                expected_head=args.expected_head,
                expected_ref=args.expected_ref,
            )
            workspace = {
                key: workspace[key]
                for key in (
                    "head_commit",
                    "clean",
                    "expected_ref",
                    "expected_ref_commit",
                )
            }
    except ValueError as exc:
        marker = str(exc)
        gate = marker.removeprefix("transition_gate:")
        return deny(gate, message=marker)

    snapshot = before["snapshot"]
    child = next(
        (item for item in snapshot["works"] if item["work_id"] == args.work_id),
        None,
    )
    old_claim = next(
        (item for item in snapshot["claims"] if item["claim_id"] == args.claim_id),
        None,
    )
    return_work = next(
        (item for item in snapshot["works"] if item["work_id"] == args.return_work_id),
        None,
    )
    try:
        source_evidence = _verified_attach_evidence(snapshot, proposal)
    except ValueError as exc:
        return deny("source_fresh", message=str(exc))
    resolved_blocker = next(
        (
            item
            for item in snapshot["blockers"]
            if item["blocker_id"] == args.resolved_blocker_id
        ),
        None,
    )
    successor_claim = next(
        (
            item
            for item in snapshot["claims"]
            if item["claim_id"] == args.successor_claim_id
        ),
        None,
    )
    remaining_blocker = (
        None
        if remaining_id is None
        else next(
            (
                item
                for item in snapshot["blockers"]
                if item["blocker_id"] == remaining_id
            ),
            None,
        )
    )

    evidence_hashes: list[str] = []
    try:
        for raw_path in args.evidence_file:
            path = Path(raw_path).resolve()
            if not path.is_file() or path.is_symlink():
                raise ValueError("evidence file is unavailable or invalid")
            size = path.stat().st_size
            if size <= 0 or size > 16 * 1024 * 1024:
                raise ValueError("evidence file is outside the 16 MiB bound")
            evidence_hashes.append(hashlib.sha256(path.read_bytes()).hexdigest())
    except (OSError, ValueError) as exc:
        return deny("evidence", message=str(exc))

    already_transitioned = (
        child is not None
        and child["status"] == "completed"
        and child["parent_work_id"] == args.return_work_id
        and old_claim is not None
        and old_claim["status"] == "released"
        and old_claim["work_id"] == child["work_id"]
        and old_claim["actor_ref"] == args.actor_ref
        and return_work is not None
        and return_work["status"] == "active"
        and return_work["scope_refs"] == successor_scopes
        and snapshot["project"]["primary_work_id"] == return_work["work_id"]
        and successor_claim is not None
        and successor_claim["status"] == "active"
        and successor_claim["work_id"] == return_work["work_id"]
        and successor_claim["actor_ref"] == args.actor_ref
        and successor_claim["scope_owners"] == successor_scopes
        and resolved_blocker is not None
        and resolved_blocker["status"] == "resolved"
        and (
            remaining_id is None
            or (
                remaining_blocker is not None
                and remaining_blocker["status"] == "open"
                and remaining_blocker["reason"] == remaining_reason.strip()
                and remaining_id in return_work["blocker_ids"]
            )
        )
    )
    if already_transitioned:
        evidence_by_sha = {
            item["content_sha256"]: item
            for item in snapshot["evidence"]
            if item["evidence_id"] in child["evidence_ids"]
            and item["validity"] == "verified"
        }
        if not set(evidence_hashes).issubset(evidence_by_sha):
            return deny("evidence_replay")
        try:
            checkpoint_ref = ArtifactRef.from_document(
                json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
            )
            restore_checkpoint(
                checkpoint_ref,
                _checkpoint_store(root),
                expected_project_id=project["project_id"],
                expected_revision=before["revision"],
                expected_event_head=before["event_head"],
                expected_governance_ref=snapshot["project"]["governance_ref"],
                expected_plan_sha256=_canonical_master_sha256(proposal),
                expected_registry_digest=before["registry_digest"],
            )
        except (
            OSError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            CheckpointError,
        ) as exc:
            return deny("checkpoint_verified", message=str(exc))
        resume_output = io.StringIO()
        with contextlib.redirect_stdout(resume_output):
            _resume(
                argparse.Namespace(
                    root=str(root), interaction_cursor=None, skill_lock=None
                )
            )
        packet = json.loads(resume_output.getvalue())
        print(
            json.dumps(
                {
                    "status": "already-transitioned",
                    "project_id": project["project_id"],
                    "revision": before["revision"],
                    "event_head": before["event_head"],
                    "active_work_id": args.return_work_id,
                    "claim_id": args.successor_claim_id,
                    "checkpoint_ref": checkpoint_ref.to_document(),
                    "checkpoint_verified": packet["checkpoint_verified"],
                    "source_fresh": packet["source_fresh"],
                    "lease_valid": packet["lease_valid"],
                    "read_only": packet["read_only"],
                    "resume_packet": packet,
                    "completion_policy": {
                        "status": "granted",
                        "authority": "checkpoint-bound-local-transition",
                        "scope_expanded": False,
                    },
                    "source_evidence_rebound": False,
                    "completion_authority": False,
                },
                sort_keys=True,
            )
        )
        return 0

    if (
        child is None
        or old_claim is None
        or return_work is None
        or resolved_blocker is None
    ):
        return deny("declared_transition_objects", code="not_found")
    try:
        current_checkpoint = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
        restore_checkpoint(
            current_checkpoint,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=before["revision"],
            expected_event_head=before["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=before["registry_digest"],
        )
    except (
        OSError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        CheckpointError,
    ) as exc:
        return deny("checkpoint_verified", message=str(exc))

    now = datetime.now(UTC)
    now_text = now.isoformat()
    try:
        evidence = _completion_evidence(
            root,
            current_checkpoint,
            args.evidence_file,
            observed_at=now_text,
        )
    except ValueError as exc:
        return deny("evidence", message=str(exc))
    evidence_ids = [item["evidence_id"] for item in evidence]
    remaining = (
        None
        if remaining_id is None
        else {
            "blocker_id": remaining_id,
            "reason": remaining_reason.strip(),
            "evidence_ids": evidence_ids,
        }
    )
    transition_basis = {
        "project_id": project["project_id"],
        "expected_revision": before["revision"],
        "work_id": args.work_id,
        "claim_id": args.claim_id,
        "return_point_work_id": args.return_work_id,
        "resolved_blocker_id": args.resolved_blocker_id,
        "successor_claim_id": args.successor_claim_id,
        "successor_scope_owners": successor_scopes,
        "checkpoint_digest": current_checkpoint.digest,
        "evidence_ids": evidence_ids,
        "source_proposal_sha256": proposal["proposal_sha256"],
        "source_evidence_id": source_evidence["evidence_id"],
        "workspace_verification": workspace,
        "remaining_blocker": remaining,
    }
    transition_sha256 = hashlib.sha256(
        json.dumps(
            transition_basis,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    def publish_and_verify(read_result: dict[str, Any]) -> dict[str, Any]:
        checkpoint_ref = publish_checkpoint(
            read_result,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=read_result["snapshot"]["project"][
                "governance_ref"
            ],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
        _write_json_atomic(pending_checkpoint_path, checkpoint_ref.to_document())
        return checkpoint_ref.to_document()

    service = _state_service(
        store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
        transition_checkpoint_publisher=publish_and_verify,
    )
    response = service.call_tool(
        LOCAL_WORK_TRANSITION_TOOL,
        {
            "schema_version": LOCAL_WORK_TRANSITION_REQUEST_SCHEMA_VERSION,
            "request_id": f"transition-{transition_sha256}",
            "project_id": project["project_id"],
            "expected_revision": before["revision"],
            "work_id": args.work_id,
            "claim_id": args.claim_id,
            "checkpoint_ref": current_checkpoint.to_document(),
            "evidence": evidence,
            "return_point_work_id": args.return_work_id,
            "resolved_blocker_id": args.resolved_blocker_id,
            "successor_claim_id": args.successor_claim_id,
            "successor_scope_owners": successor_scopes,
            "lease_expires_at": (now + timedelta(hours=8)).isoformat(),
            "source_proposal_sha256": proposal["proposal_sha256"],
            "source_evidence_id": source_evidence["evidence_id"],
            "workspace_verification": workspace,
            "remaining_blocker": remaining,
            "causation_ref": f"checkpoint:{current_checkpoint.digest}",
            "correlation_ref": f"return:{args.return_work_id}",
        },
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
    )
    if not response["ok"]:
        marker = response["error"]["message"]
        gate = (
            marker.removeprefix("transition_gate:")
            if marker.startswith("transition_gate:")
            else {
                "conflict": "expected_revision",
                "busy": "state_store_busy",
                "integrity": "state_integrity",
                "capability": "state_store_capability",
            }.get(response["error"]["code"], "state_transition")
        )
        return deny(
            gate,
            code=response["error"]["code"],
            message=marker,
        )

    result = response["result"]
    final_checkpoint = ArtifactRef.from_document(result["checkpoint_ref"])
    if pending_checkpoint_path.exists():
        os.replace(pending_checkpoint_path, _checkpoint_ref_file(root))
    else:
        _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
    final_read = _read_state_result(store, project["project_id"])
    try:
        restore_checkpoint(
            final_checkpoint,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=final_read["revision"],
            expected_event_head=final_read["event_head"],
            expected_governance_ref=final_read["snapshot"]["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=final_read["registry_digest"],
        )
    except CheckpointError as exc:
        return deny("checkpoint_postcommit", message=str(exc))
    resume_output = io.StringIO()
    with contextlib.redirect_stdout(resume_output):
        _resume(
            argparse.Namespace(root=str(root), interaction_cursor=None, skill_lock=None)
        )
    packet = json.loads(resume_output.getvalue())
    print(
        json.dumps(
            {
                "status": "transitioned",
                "project_id": project["project_id"],
                "revision": result["revision"],
                "event_head": result["event_head"],
                "completed_work_id": args.work_id,
                "active_work_id": args.return_work_id,
                "claim_id": args.successor_claim_id,
                "checkpoint_ref": final_checkpoint.to_document(),
                "checkpoint_verified": packet["checkpoint_verified"],
                "source_fresh": packet["source_fresh"],
                "lease_valid": packet["lease_valid"],
                "read_only": packet["read_only"],
                "resume_packet": packet,
                "completion_policy": result["completion_policy"],
                "source_evidence_rebound": result["source_evidence_rebound"],
                "completion_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _work_suspend_dependency(args: argparse.Namespace) -> int:
    from .route_apply import apply_route
    from .state_mcp import COMMIT_TOOL, RequestContext
    from .sticky_router import canonical_route_decision_bytes, route_task_input

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (
        args.work_id,
        args.claim_id,
        args.actor_ref,
        args.dependency_work_id,
    ):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("Work, claim, actor, and dependency IDs must be bounded")
    if args.work_id == args.dependency_work_id:
        raise ValueError("dependency Work must differ from the suspended Work")
    reason = args.reason.strip()
    if not reason or len(reason) > 2_000:
        raise ValueError("dependency reason must be bounded and non-empty")
    dependency_scopes = [_parse_scope(item) for item in args.dependency_scope]
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=True,
    )
    store = _open_state_store(root, project)
    read_result = _read_state_result(store, project["project_id"])
    snapshot = read_result["snapshot"]
    work = next(
        (item for item in snapshot["works"] if item["work_id"] == args.work_id),
        None,
    )
    claim = next(
        (item for item in snapshot["claims"] if item["claim_id"] == args.claim_id),
        None,
    )
    if (
        work is None
        or work["status"] != "active"
        or snapshot["project"]["primary_work_id"] != work["work_id"]
    ):
        raise ValueError("suspend-dependency requires the current primary active Work")
    if (
        claim is None
        or claim["status"] != "active"
        or claim["work_id"] != work["work_id"]
        or claim["actor_ref"] != args.actor_ref
    ):
        raise ValueError("suspend-dependency claim does not match the active Work")
    if any(item["work_id"] == args.dependency_work_id for item in snapshot["works"]):
        raise ValueError("dependency Work identity is already in use")

    try:
        checkpoint_ref = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
    except (
        OSError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        CheckpointError,
    ) as exc:
        raise ValueError(
            "current checkpoint cannot authorize dependency suspension"
        ) from exc

    transition_basis = {
        "project_id": project["project_id"],
        "project_revision": read_result["revision"],
        "work_id": work["work_id"],
        "work_revision": work["revision"],
        "claim_id": claim["claim_id"],
        "dependency_work_id": args.dependency_work_id,
        "dependency_title": args.dependency_work_title,
        "dependency_scopes": dependency_scopes,
        "reason": reason,
        "checkpoint_ref": checkpoint_ref.to_document(),
        "completion_authority": False,
    }
    transition_bytes = json.dumps(
        transition_basis,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    transition_sha256 = hashlib.sha256(transition_bytes).hexdigest()
    artifact_ref = _checkpoint_store(root).put_bytes(transition_bytes)
    evidence_id = f"evidence-dependency-{transition_sha256[:16]}"
    blocker_id = f"blocker-dependency-{transition_sha256[:16]}"
    now_text = datetime.now(UTC).isoformat()
    evidence = {
        "evidence_id": evidence_id,
        "kind": "artifact",
        "artifact_ref": artifact_ref.uri,
        "content_sha256": artifact_ref.digest,
        "validity": "verified",
        "observed_at": now_text,
        "verified_at": now_text,
    }
    blocker = {
        "blocker_id": blocker_id,
        "status": "open",
        "reason": reason,
        "blocked_work_ids": [work["work_id"]],
        "evidence_ids": [evidence_id],
        "opened_at": now_text,
        "resolved_at": None,
        "supersedes_blocker_id": None,
    }
    suspended = copy.deepcopy(work)
    suspended["blocker_ids"] = sorted({*suspended["blocker_ids"], blocker_id})
    suspended["revision"] += 1
    dependency = {
        "work_id": args.dependency_work_id,
        "kind": "work",
        "title": args.dependency_work_title,
        "status": "ready",
        "parent_work_id": work["work_id"],
        "dependency_ids": [],
        "owner_refs": [args.actor_ref],
        "scope_refs": copy.deepcopy(dependency_scopes),
        "overlap_candidate_ids": [],
        "dedupe_status": "clear",
        "supersedes_work_id": None,
        "evidence_ids": [evidence_id],
        "blocker_ids": [],
        "revision": 0,
    }
    service = _state_service(
        store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
    )
    prepared = service.call_tool(
        COMMIT_TOOL,
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": f"suspend-dependency-prepare-{transition_sha256[:16]}",
            "project_id": project["project_id"],
            "expected_revision": read_result["revision"],
            "causation_ref": f"checkpoint:{checkpoint_ref.digest}",
            "correlation_ref": f"dependency:{args.dependency_work_id}",
            "supersedes_event_id": None,
            "changes": [
                {"collection": "evidence", "object_id": evidence_id, "value": evidence},
                {"collection": "blockers", "object_id": blocker_id, "value": blocker},
                {
                    "collection": "works",
                    "object_id": suspended["work_id"],
                    "value": suspended,
                },
                {
                    "collection": "works",
                    "object_id": dependency["work_id"],
                    "value": dependency,
                },
            ],
        },
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
    )
    if not prepared["ok"]:
        raise ValueError(prepared["error"]["message"])

    prepared_read = _read_state_result(store, project["project_id"])
    prepared_snapshot = prepared_read["snapshot"]
    prepared_work = next(
        item for item in prepared_snapshot["works"] if item["work_id"] == args.work_id
    )
    prepared_dependency = next(
        item
        for item in prepared_snapshot["works"]
        if item["work_id"] == args.dependency_work_id
    )
    route_checkpoint = publish_checkpoint(
        prepared_read,
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    _write_json_atomic(_checkpoint_ref_file(root), route_checkpoint.to_document())
    route_input = {
        "schema_version": "context.task-route-request/v1alpha1",
        "request_id": f"suspend-dependency-route-{transition_sha256[:16]}",
        "project_id": project["project_id"],
        "expected_project_revision": prepared_read["revision"],
        "active_work_id": prepared_work["work_id"],
        "expected_active_work_revision": prepared_work["revision"],
        "input_ref": f"artifact://sha256/{transition_sha256}",
        "input_sha256": transition_sha256,
        "input_kind": "switch",
        "classifier_confidence_millionths": 1_000_000,
        "classifier_provenance_ref": artifact_ref.uri,
        "target_work_id": prepared_dependency["work_id"],
        "user_authorization_candidate": True,
        "authorization_candidate_ref": "opaque://candidate/dependency-transition",
        "evidence_refs": [artifact_ref.uri],
    }
    decision = route_task_input(route_input, prepared_snapshot)
    decision_sha256 = hashlib.sha256(
        canonical_route_decision_bytes(decision)
    ).hexdigest()
    route_result = apply_route(
        store,
        {
            "schema_version": "context.task-route-apply-request/v1alpha1",
            "request_id": route_input["request_id"],
            "project_id": project["project_id"],
            "proposal_sha256": decision_sha256,
            "operation": "switch",
            "expected_project_revision": prepared_read["revision"],
            "expected_active_work_id": prepared_work["work_id"],
            "expected_active_work_revision": prepared_work["revision"],
            "target_work_id": prepared_dependency["work_id"],
            "target_work_revision": prepared_dependency["revision"],
            "authorization_ref": "local-workflow-approved",
            "checkpoint_ref": route_checkpoint.to_document(),
            "checkpoint_binding": {
                "checkpoint_revision": prepared_read["revision"],
                "checkpoint_event_head": prepared_read["event_head"],
                "return_work_id": prepared_work["work_id"],
                "return_work_revision": prepared_work["revision"],
            },
            "child_work": None,
            "correction_changes": None,
            "supersedes_event_id": None,
            "causation_ref": f"checkpoint:{route_checkpoint.digest}",
            "correlation_ref": f"dependency:{prepared_dependency['work_id']}",
        },
        decision=decision,
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
        artifact_store=_checkpoint_store(root),
        expected_plan_sha256=_canonical_master_sha256(proposal),
        expected_registry_digest=prepared_read["registry_digest"],
    )
    final_read = _read_state_result(store, project["project_id"])
    final_checkpoint = publish_checkpoint(
        final_read,
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
    active_claim = next(
        item
        for item in route_result["snapshot"]["claims"]
        if item["work_id"] == args.dependency_work_id and item["status"] == "active"
    )
    print(
        json.dumps(
            {
                "status": "dependency-transitioned",
                "project_id": project["project_id"],
                "revision": route_result["revision"],
                "event_head": route_result["event_head"],
                "suspended_work_id": args.work_id,
                "suspended_work_status": "ready",
                "blocker_id": blocker_id,
                "active_work_id": args.dependency_work_id,
                "claim_id": active_claim["claim_id"],
                "scope_owners": active_claim["scope_owners"],
                "return_frame": route_result["return_frame"],
                "checkpoint_ref": final_checkpoint.to_document(),
                "next_action": "continue-active-work",
                "completion_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _work_complete_dependency_return(args: argparse.Namespace) -> int:
    from .state_mcp import COMMIT_TOOL, RequestContext

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (
        args.work_id,
        args.claim_id,
        args.actor_ref,
        args.return_work_id,
        args.return_claim_id,
        args.resolved_blocker_id,
    ):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("Work, claim, actor, and blocker IDs must be bounded")
    if args.work_id == args.return_work_id:
        raise ValueError("dependency Work must differ from the return Work")
    remaining_reason = args.remaining_blocker_reason.strip()
    if not remaining_reason or len(remaining_reason) > 2_000:
        raise ValueError("remaining blocker reason must be bounded and non-empty")
    return_scopes = [_parse_scope(item) for item in args.return_scope]

    store = _open_state_store(root, project)
    before = _read_state_result(store, project["project_id"])
    dependency = next(
        (
            item
            for item in before["snapshot"]["works"]
            if item["work_id"] == args.work_id
        ),
        None,
    )
    return_work = next(
        (
            item
            for item in before["snapshot"]["works"]
            if item["work_id"] == args.return_work_id
        ),
        None,
    )
    if dependency is None or dependency["parent_work_id"] != args.return_work_id:
        raise ValueError("dependency Work is not bound to the requested return Work")
    if return_work is None:
        raise ValueError("return Work was not found")
    if return_work["owner_refs"] != [args.actor_ref]:
        raise ValueError("return Work owner does not match the actor")
    if return_work["scope_refs"] != return_scopes:
        raise ValueError("return scope does not match the suspended Work")
    resolved_blocker = next(
        (
            item
            for item in before["snapshot"]["blockers"]
            if item["blocker_id"] == args.resolved_blocker_id
        ),
        None,
    )
    if (
        resolved_blocker is None
        or args.return_work_id not in resolved_blocker["blocked_work_ids"]
    ):
        raise ValueError("dependency blocker does not protect the return Work")

    completion_output = io.StringIO()
    with contextlib.redirect_stdout(completion_output):
        _work_complete(args)
    completion = json.loads(completion_output.getvalue())

    after_completion = _read_state_result(store, project["project_id"])
    snapshot = after_completion["snapshot"]
    dependency = next(
        item for item in snapshot["works"] if item["work_id"] == args.work_id
    )
    return_work = next(
        item for item in snapshot["works"] if item["work_id"] == args.return_work_id
    )
    resolved_blocker = next(
        item
        for item in snapshot["blockers"]
        if item["blocker_id"] == args.resolved_blocker_id
    )
    if dependency["status"] != "completed":
        raise ValueError("dependency Work did not reach completed state")
    if return_work["status"] not in {"ready", "active"}:
        raise ValueError("return Work is not eligible for reactivation")

    transition_basis = {
        "project_id": project["project_id"],
        "dependency_work_id": args.work_id,
        "return_work_id": args.return_work_id,
        "resolved_blocker_id": args.resolved_blocker_id,
        "remaining_blocker_reason": remaining_reason,
        "evidence_ids": sorted(dependency["evidence_ids"]),
        "remaining_gate_passed": False,
    }
    transition_bytes = json.dumps(
        transition_basis,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    transition_sha256 = hashlib.sha256(transition_bytes).hexdigest()
    transition_ref = _checkpoint_store(root).put_bytes(transition_bytes)
    transition_evidence_id = f"evidence-return-{transition_sha256[:16]}"
    remaining_blocker_id = f"blocker-external-{transition_sha256[:16]}"
    now_text = datetime.now(UTC).isoformat()

    existing_remaining = next(
        (
            item
            for item in snapshot["blockers"]
            if item["blocker_id"] == remaining_blocker_id
        ),
        None,
    )
    transition_is_applied = (
        resolved_blocker["status"] == "resolved"
        and existing_remaining is not None
        and existing_remaining["status"] == "open"
        and remaining_blocker_id in return_work["blocker_ids"]
        and args.resolved_blocker_id not in return_work["blocker_ids"]
    )
    if not transition_is_applied:
        if resolved_blocker["status"] != "open":
            raise ValueError("dependency blocker is not open or already transitioned")
        transition_evidence = {
            "evidence_id": transition_evidence_id,
            "kind": "artifact",
            "artifact_ref": transition_ref.uri,
            "content_sha256": transition_ref.digest,
            "validity": "verified",
            "observed_at": now_text,
            "verified_at": now_text,
        }
        resolved = copy.deepcopy(resolved_blocker)
        resolved["status"] = "resolved"
        resolved["resolved_at"] = now_text
        remaining_blocker = {
            "blocker_id": remaining_blocker_id,
            "status": "open",
            "reason": remaining_reason,
            "blocked_work_ids": [args.return_work_id],
            "evidence_ids": sorted(
                {*dependency["evidence_ids"], transition_evidence_id}
            ),
            "opened_at": now_text,
            "resolved_at": None,
            "supersedes_blocker_id": None,
        }
        returned = copy.deepcopy(return_work)
        returned["blocker_ids"] = sorted(
            {
                *(
                    item
                    for item in returned["blocker_ids"]
                    if item != args.resolved_blocker_id
                ),
                remaining_blocker_id,
            }
        )
        returned["revision"] += 1
        service = _state_service(
            store,
            authorizer=_LocalWorkflowAuthorizer(),
            clock=lambda: now_text,
            event_id_factory=lambda request_id: f"event-{request_id}",
        )
        transitioned = service.call_tool(
            COMMIT_TOOL,
            {
                "schema_version": "context.state-mcp-request/v1alpha1",
                "request_id": f"dependency-return-{transition_sha256[:16]}",
                "project_id": project["project_id"],
                "expected_revision": after_completion["revision"],
                "causation_ref": f"completion:{args.work_id}",
                "correlation_ref": f"return:{args.return_work_id}",
                "supersedes_event_id": None,
                "changes": [
                    {
                        "collection": "evidence",
                        "object_id": transition_evidence_id,
                        "value": transition_evidence,
                    },
                    {
                        "collection": "blockers",
                        "object_id": resolved["blocker_id"],
                        "value": resolved,
                    },
                    {
                        "collection": "blockers",
                        "object_id": remaining_blocker_id,
                        "value": remaining_blocker,
                    },
                    {
                        "collection": "works",
                        "object_id": returned["work_id"],
                        "value": returned,
                    },
                ],
            },
            context=RequestContext(args.actor_ref, "local-workflow-approved"),
        )
        if not transitioned["ok"]:
            raise ValueError(transitioned["error"]["message"])

    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=True,
    )
    prepared_read = _read_state_result(store, project["project_id"])
    prepared_checkpoint = publish_checkpoint(
        prepared_read,
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    _write_json_atomic(_checkpoint_ref_file(root), prepared_checkpoint.to_document())

    activation_output = io.StringIO()
    activation_args = argparse.Namespace(
        root=str(root),
        work_id=args.return_work_id,
        work_title=return_work["title"],
        owner_ref=args.actor_ref,
        claim_id=args.return_claim_id,
        scope=args.return_scope,
    )
    with contextlib.redirect_stdout(activation_output):
        _work_activate(activation_args)
    activation = json.loads(activation_output.getvalue())

    final_read = _read_state_result(store, project["project_id"])
    final_checkpoint = publish_checkpoint(
        final_read,
        _checkpoint_store(root),
        canonical_plan_sha256=_canonical_master_sha256(proposal),
    )
    _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
    final_snapshot = final_read["snapshot"]
    final_remaining = next(
        item
        for item in final_snapshot["blockers"]
        if item["blocker_id"] == remaining_blocker_id
    )
    print(
        json.dumps(
            {
                "status": "dependency-completed-returned",
                "project_id": project["project_id"],
                "revision": final_read["revision"],
                "event_head": final_read["event_head"],
                "completed_work_id": args.work_id,
                "completion_evidence_ids": completion["evidence_ids"],
                "resolved_blocker_id": args.resolved_blocker_id,
                "remaining_blocker_id": remaining_blocker_id,
                "remaining_blocker_reason": final_remaining["reason"],
                "remaining_gate_passed": False,
                "active_work_id": args.return_work_id,
                "claim_id": activation["claim_id"],
                "scope_owners": return_scopes,
                "checkpoint_ref": final_checkpoint.to_document(),
                "next_action": "continue-active-work",
                "completion_authority": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _work_activate(args: argparse.Namespace) -> int:
    from .state_mcp import CLAIM_TOOL, COMMIT_TOOL, RequestContext

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (args.work_id, args.owner_ref, args.claim_id):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("Work, owner, and claim identifiers must be bounded")
    scope_refs = [_parse_scope(item) for item in args.scope]
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=True,
    )
    state_store = _open_state_store(root, project)
    snapshot = state_store.read_project(project["project_id"])
    work = next(
        (item for item in snapshot["works"] if item["work_id"] == args.work_id),
        None,
    )
    claim = next(
        (item for item in snapshot["claims"] if item["claim_id"] == args.claim_id),
        None,
    )
    identity_matches = work is not None and (
        work["title"] == args.work_title
        and work["owner_refs"] == [args.owner_ref]
        and work["scope_refs"] == scope_refs
    )
    if (
        identity_matches
        and work["status"] == "active"
        and claim is not None
        and claim["status"] == "active"
        and claim["work_id"] == work["work_id"]
        and claim["actor_ref"] == args.owner_ref
    ):
        print(
            json.dumps(
                {
                    "status": "already-active",
                    "project_id": project["project_id"],
                    "work_id": work["work_id"],
                    "claim_id": claim["claim_id"],
                    "revision": snapshot["project"]["revision"],
                },
                sort_keys=True,
            )
        )
        return 0
    if snapshot["project"]["active_work_ids"]:
        raise ValueError("successor activation requires no current active Work")
    if work is not None and (not identity_matches or work["status"] != "ready"):
        raise ValueError("successor Work identity or status conflicts")
    if claim is not None:
        raise ValueError("successor claim identity is already in use")

    now = datetime.now(UTC)
    now_text = now.isoformat()
    service = _state_service(
        state_store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
    )
    context = RequestContext(args.owner_ref, "local-workflow-approved")
    revision = snapshot["project"]["revision"]
    if work is None:
        source_evidence_id = f"evidence-attach-{proposal['proposal_sha256'][:16]}"
        if not any(
            item["evidence_id"] == source_evidence_id and item["validity"] == "verified"
            for item in snapshot["evidence"]
        ):
            raise ValueError("current canonical source evidence is not in State")
        work = {
            "work_id": args.work_id,
            "kind": "work",
            "title": args.work_title,
            "status": "ready",
            "parent_work_id": None,
            "dependency_ids": [],
            "owner_refs": [args.owner_ref],
            "scope_refs": copy.deepcopy(scope_refs),
            "overlap_candidate_ids": [],
            "dedupe_status": "clear",
            "supersedes_work_id": None,
            "evidence_ids": [source_evidence_id],
            "blocker_ids": [],
            "revision": 0,
        }
        prepared = service.call_tool(
            COMMIT_TOOL,
            {
                "schema_version": "context.state-mcp-request/v1alpha1",
                "request_id": (
                    f"activate-prepare-{args.work_id}-"
                    f"{proposal['proposal_sha256'][:16]}"
                ),
                "project_id": project["project_id"],
                "expected_revision": revision,
                "causation_ref": f"source:{proposal['proposal_sha256']}",
                "correlation_ref": f"work:{args.work_id}",
                "supersedes_event_id": None,
                "changes": [
                    {
                        "collection": "works",
                        "object_id": work["work_id"],
                        "value": work,
                    }
                ],
            },
            context=context,
        )
        if not prepared["ok"]:
            raise ValueError(prepared["error"]["message"])
        revision = prepared["result"]["revision"]

    claimed = service.call_tool(
        CLAIM_TOOL,
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": f"activate-claim-{args.work_id}-{args.claim_id}",
            "project_id": project["project_id"],
            "expected_revision": revision,
            "work_id": args.work_id,
            "claim_id": args.claim_id,
            "scope_owners": copy.deepcopy(scope_refs),
            "lease_expires_at": (now + timedelta(hours=8)).isoformat(),
            "causation_ref": f"source:{proposal['proposal_sha256']}",
            "correlation_ref": f"work:{args.work_id}",
        },
        context=context,
    )
    if not claimed["ok"]:
        raise ValueError(claimed["error"]["message"])
    print(
        json.dumps(
            {
                "status": "activated",
                "project_id": project["project_id"],
                "work_id": args.work_id,
                "claim_id": args.claim_id,
                "revision": claimed["result"]["revision"],
                "event_head": claimed["result"]["event_head"],
            },
            sort_keys=True,
        )
    )
    return 0


def _work_activate_atomic(args: argparse.Namespace) -> int:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal
    from .state_mcp import (
        COMMIT_TOOL,
        LOCAL_WORK_ACTIVATION_REQUEST_SCHEMA_VERSION,
        LOCAL_WORK_ACTIVATION_TOOL,
        RequestContext,
    )

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (args.work_id, args.owner_ref, args.claim_id):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("Work, owner, and claim identifiers must be bounded")
    scope_refs = [_parse_scope(item) for item in args.scope]
    execution_class = args.execution_class
    delivery_values = (
        args.source_ref,
        args.predecessor_work_id,
        args.implementation_evidence_id,
        args.workspace_id,
        args.workspace_root,
        args.expected_head,
        args.expected_ref,
        args.allow_effect,
    )
    if execution_class == "standard" and any(
        value is not None for value in delivery_values
    ):
        raise ValueError("standard activation cannot carry a delivery binding")
    if execution_class == "delivery":
        if (
            args.source_ref is None
            or args.predecessor_work_id is None
            or not args.implementation_evidence_id
            or args.workspace_root is None
            or args.expected_head is None
            or not args.allow_effect
        ):
            raise ValueError(
                "delivery activation requires source, predecessor, implementation "
                "evidence, workspace head, and allowed effects"
            )
        if _SOURCE_REF_RE.fullmatch(args.source_ref) is None:
            raise ValueError("delivery source-ref must be one bounded opaque URI")
        if _STATE_ID_RE.fullmatch(args.predecessor_work_id) is None:
            raise ValueError("delivery predecessor Work identifier is invalid")
        implementation_evidence_ids = sorted(set(args.implementation_evidence_id))
        if len(implementation_evidence_ids) != len(
            args.implementation_evidence_id
        ) or any(
            _STATE_ID_RE.fullmatch(item) is None for item in implementation_evidence_ids
        ):
            raise ValueError("delivery implementation evidence IDs are invalid")
        allowed_effects = sorted(set(args.allow_effect))
        if (
            len(allowed_effects) != len(args.allow_effect)
            or not set(allowed_effects) <= _DELIVERY_EFFECTS
        ):
            raise ValueError("delivery allowed effects are invalid")
        workspace_verification = _verified_delivery_workspace(
            root,
            args.workspace_root,
            workspace_id=args.workspace_id,
            allowed_effects=allowed_effects,
            expected_head=args.expected_head,
            expected_ref=args.expected_ref,
        )
        if args.workspace_id is not None:
            scope_refs.append(
                {
                    "scope_kind": "repo",
                    "scope_ref": f"repo://{args.workspace_id}",
                }
            )
        scope_refs.extend(
            {"scope_kind": "effect", "scope_ref": item} for item in allowed_effects
        )
    else:
        implementation_evidence_ids = []
        allowed_effects = []
        workspace_verification = None
    original_proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=False,
    )
    proposal = original_proposal
    changed_sources: list[str] = []
    try:
        validate_attach_proposal(root, proposal, verify_sources=True)
    except CanonicalAttachError:
        proposal, changed_sources = _refreshed_attach_proposal(
            root, project["project_id"], original_proposal
        )
        validate_attach_proposal(root, proposal, verify_sources=True)
    state_store = _open_state_store(root, project)
    read_result = _read_state_result(state_store, project["project_id"])
    snapshot = read_result["snapshot"]
    if changed_sources and (
        snapshot["project"]["active_work_ids"]
        or snapshot["project"]["primary_work_id"] is not None
        or any(item["status"] == "active" for item in snapshot["claims"])
    ):
        raise ValueError("stale source successor activation requires idle State")
    source_evidence = None
    try:
        source_evidence = _verified_attach_evidence(snapshot, proposal)
    except ValueError as exc:
        if str(exc) != "current canonical source evidence is not in State":
            raise
        source_evidence = _build_attach_evidence(proposal)
    expected_source_evidence_id = f"evidence-attach-{proposal['proposal_sha256'][:16]}"
    if source_evidence["evidence_id"] != expected_source_evidence_id:
        source_evidence = _build_attach_evidence(proposal)
    source_evidence_id = source_evidence["evidence_id"]
    try:
        checkpoint_ref = ArtifactRef.from_document(
            json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
        )
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=read_result["revision"],
            expected_event_head=read_result["event_head"],
            expected_governance_ref=snapshot["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(original_proposal),
            expected_registry_digest=read_result["registry_digest"],
        )
    except CheckpointStaleError as exc:
        if changed_sources:
            raise ValueError(
                "idle source rebind requires the verified pre-change checkpoint"
            ) from exc
        checkpoint_ref = publish_checkpoint(
            read_result,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
    except (
        OSError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        CheckpointError,
    ) as exc:
        raise ValueError("idle activation requires a verified checkpoint") from exc

    now = datetime.now(UTC)
    now_text = now.isoformat()
    delivery_contract_sha256: str | None = None
    if execution_class == "delivery":
        predecessor = next(
            (
                item
                for item in snapshot["works"]
                if item["work_id"] == args.predecessor_work_id
            ),
            None,
        )
        if predecessor is None or predecessor["status"] != "completed":
            raise ValueError("delivery predecessor Work must be completed")
        evidence_by_id = {item["evidence_id"]: item for item in snapshot["evidence"]}
        if any(
            item not in predecessor["evidence_ids"]
            or item not in evidence_by_id
            or evidence_by_id[item]["validity"] != "verified"
            for item in implementation_evidence_ids
        ):
            raise ValueError(
                "delivery implementation evidence must be verified on the predecessor"
            )
        contract = {
            "schema_version": "context.delivery-activation/v1alpha1",
            "project_id": project["project_id"],
            "work_id": args.work_id,
            "source_ref": args.source_ref,
            "predecessor_work_id": predecessor["work_id"],
            "implementation_evidence_ids": implementation_evidence_ids,
            "workspace_verification": workspace_verification,
            "allowed_effects": allowed_effects,
            "source_evidence_id": source_evidence_id,
            "source_proposal_sha256": proposal["proposal_sha256"],
            "state_write_authority": False,
            "completion_authority": False,
        }
        contract_bytes = json.dumps(
            contract,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        delivery_contract_sha256 = hashlib.sha256(contract_bytes).hexdigest()
        contract_ref = _checkpoint_store(root).put_bytes(contract_bytes)
        delivery_evidence_id = f"evidence-delivery-{delivery_contract_sha256[:16]}"
        delivery_evidence = {
            "evidence_id": delivery_evidence_id,
            "kind": "artifact",
            "artifact_ref": contract_ref.uri,
            "content_sha256": contract_ref.digest,
            "validity": "verified",
            "observed_at": now_text,
            "verified_at": now_text,
        }
        delivery_work = next(
            (item for item in snapshot["works"] if item["work_id"] == args.work_id),
            None,
        )
        delivery_evidence_ids = [
            source_evidence_id,
            *implementation_evidence_ids,
            delivery_evidence_id,
        ]
        if delivery_work is None:
            delivery_work = {
                "work_id": args.work_id,
                "kind": "work",
                "title": args.work_title,
                "status": "ready",
                "parent_work_id": predecessor["work_id"],
                "dependency_ids": [],
                "owner_refs": [args.owner_ref],
                "scope_refs": copy.deepcopy(scope_refs),
                "overlap_candidate_ids": [],
                "dedupe_status": "clear",
                "supersedes_work_id": None,
                "evidence_ids": delivery_evidence_ids,
                "blocker_ids": [],
                "revision": 0,
            }
            prepare_service = _state_service(
                state_store,
                authorizer=_LocalWorkflowAuthorizer(),
                clock=lambda: now_text,
                event_id_factory=lambda request_id: f"event-{request_id}",
            )
            prepared = prepare_service.call_tool(
                COMMIT_TOOL,
                {
                    "schema_version": "context.state-mcp-request/v1alpha1",
                    "request_id": (
                        f"activate-delivery-prepare-{delivery_contract_sha256[:16]}"
                    ),
                    "project_id": project["project_id"],
                    "expected_revision": read_result["revision"],
                    "causation_ref": args.source_ref,
                    "correlation_ref": f"delivery:{args.work_id}",
                    "supersedes_event_id": None,
                    "changes": [
                        *(
                            [
                                {
                                    "collection": "evidence",
                                    "object_id": source_evidence["evidence_id"],
                                    "value": source_evidence,
                                }
                            ]
                            if not any(
                                item["evidence_id"] == source_evidence["evidence_id"]
                                for item in snapshot["evidence"]
                            )
                            else []
                        ),
                        {
                            "collection": "evidence",
                            "object_id": delivery_evidence_id,
                            "value": delivery_evidence,
                        },
                        {
                            "collection": "works",
                            "object_id": delivery_work["work_id"],
                            "value": delivery_work,
                        },
                    ],
                },
                context=RequestContext(args.owner_ref, "local-workflow-approved"),
            )
            if not prepared["ok"]:
                raise ValueError(prepared["error"]["message"])
            read_result = _read_state_result(state_store, project["project_id"])
            snapshot = read_result["snapshot"]
            checkpoint_ref = publish_checkpoint(
                read_result,
                _checkpoint_store(root),
                canonical_plan_sha256=_canonical_master_sha256(proposal),
            )
            restore_checkpoint(
                checkpoint_ref,
                _checkpoint_store(root),
                expected_project_id=project["project_id"],
                expected_revision=read_result["revision"],
                expected_event_head=read_result["event_head"],
                expected_governance_ref=snapshot["project"]["governance_ref"],
                expected_plan_sha256=_canonical_master_sha256(proposal),
                expected_registry_digest=read_result["registry_digest"],
            )
            _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
        elif not (
            delivery_work["status"] in {"ready", "active"}
            and delivery_work["title"] == args.work_title
            and delivery_work["parent_work_id"] == predecessor["work_id"]
            and delivery_work["owner_refs"] == [args.owner_ref]
            and delivery_work["scope_refs"] == scope_refs
            and delivery_work["evidence_ids"] == delivery_evidence_ids
            and delivery_evidence_id in evidence_by_id
        ):
            raise ValueError("delivery activation binding conflicts with existing Work")
    pending_checkpoint_path = _transition_pending_checkpoint_file(root)

    proposal_path = root / ".continuity/attach-proposal.json"

    def validate_activation_source(
        proposal_sha256: str,
        evidence: dict[str, Any],
    ) -> bool:
        from .canonical_attach import CanonicalAttachError, validate_attach_proposal

        try:
            current_proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
            validate_attach_proposal(root, current_proposal, verify_sources=True)
        except (OSError, json.JSONDecodeError, CanonicalAttachError):
            return False
        source_digest = _attach_source_digest(proposal)
        return (
            proposal_sha256 == proposal["proposal_sha256"]
            and current_proposal == proposal
            and evidence.get("evidence_id")
            == f"evidence-attach-{proposal['proposal_sha256'][:16]}"
            and evidence.get("kind") == "artifact"
            and evidence.get("artifact_ref") == f"artifact://sha256/{source_digest}"
            and evidence.get("content_sha256") == source_digest
            and evidence.get("validity") == "verified"
        )

    def publish_and_verify(candidate: dict[str, Any]) -> dict[str, Any]:
        final_ref = publish_checkpoint(
            candidate,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        restore_checkpoint(
            final_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=candidate["revision"],
            expected_event_head=candidate["event_head"],
            expected_governance_ref=candidate["snapshot"]["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=candidate["registry_digest"],
        )
        _write_json_atomic(pending_checkpoint_path, final_ref.to_document())
        return final_ref.to_document()

    request_basis = {
        "project_id": project["project_id"],
        "revision": read_result["revision"],
        "work_id": args.work_id,
        "work_title": args.work_title,
        "owner_ref": args.owner_ref,
        "claim_id": args.claim_id,
        "scope_owners": scope_refs,
        "execution_class": execution_class,
        "delivery_contract_sha256": delivery_contract_sha256,
        "source_proposal_sha256": proposal["proposal_sha256"],
        "checkpoint_digest": checkpoint_ref.digest,
    }
    request_sha256 = hashlib.sha256(
        json.dumps(
            request_basis,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    service = _state_service(
        state_store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
        transition_checkpoint_publisher=publish_and_verify,
        activation_source_validator=validate_activation_source,
    )
    if changed_sources:
        _write_json_atomic(proposal_path, proposal)
    try:
        response = service.call_tool(
            LOCAL_WORK_ACTIVATION_TOOL,
            {
                "schema_version": LOCAL_WORK_ACTIVATION_REQUEST_SCHEMA_VERSION,
                "request_id": f"activate-{request_sha256}",
                "project_id": project["project_id"],
                "expected_revision": read_result["revision"],
                "work_id": args.work_id,
                "work_title": args.work_title,
                "owner_ref": args.owner_ref,
                "claim_id": args.claim_id,
                "scope_owners": copy.deepcopy(scope_refs),
                "source_evidence_id": source_evidence_id,
                "source_evidence": source_evidence
                if not any(
                    item["evidence_id"] == source_evidence_id
                    for item in snapshot["evidence"]
                )
                else None,
                "source_proposal_sha256": proposal["proposal_sha256"],
                "checkpoint_ref": checkpoint_ref.to_document(),
                "lease_expires_at": (now + timedelta(hours=8)).isoformat(),
                "causation_ref": f"source:{proposal['proposal_sha256']}",
                "correlation_ref": f"work:{args.work_id}",
            },
            context=RequestContext(args.owner_ref, "local-workflow-approved"),
        )
    except Exception:
        if changed_sources:
            _write_json_atomic(proposal_path, original_proposal)
        raise
    if not response["ok"]:
        if changed_sources:
            _write_json_atomic(proposal_path, original_proposal)
        if pending_checkpoint_path.exists():
            pending_checkpoint_path.unlink()
        marker = response["error"]["message"]
        gate = marker.removeprefix("activation_gate:")
        print(
            json.dumps(
                {
                    "status": "denied",
                    "project_id": project["project_id"],
                    "failed_gate": gate,
                    "error_code": response["error"]["code"],
                    "revision": read_result["revision"],
                    "event_head": read_result["event_head"],
                    "state_changed": False,
                    "next_action": f"satisfy-gate:{gate}",
                },
                sort_keys=True,
            )
        )
        return 2
    result = response["result"]
    final_checkpoint = ArtifactRef.from_document(result["checkpoint_ref"])
    if pending_checkpoint_path.exists():
        os.replace(pending_checkpoint_path, _checkpoint_ref_file(root))
    else:
        _write_json_atomic(_checkpoint_ref_file(root), final_checkpoint.to_document())
    projection_receipt = _refresh_projection_after_state_change(root)
    print(
        json.dumps(
            {
                "status": (
                    "already-active" if result["already_activated"] else "activated"
                ),
                "project_id": project["project_id"],
                "work_id": args.work_id,
                "claim_id": args.claim_id,
                "revision": result["revision"],
                "event_head": result["event_head"],
                "checkpoint_ref": final_checkpoint.to_document(),
                "checkpoint_verified": True,
                "execution_class": execution_class,
                "delivery_contract_sha256": delivery_contract_sha256,
                "changed_sources": changed_sources,
                "source_evidence_rebound": bool(changed_sources),
                **projection_receipt,
            },
            sort_keys=True,
        )
    )
    return 0


def _work_recover(args: argparse.Namespace) -> int:
    from .canonical_attach import CanonicalAttachError, validate_attach_proposal
    from .state_mcp import (
        LOCAL_CLAIM_RECOVERY_REQUEST_SCHEMA_VERSION,
        LOCAL_CLAIM_RECOVERY_TOOL,
        RequestContext,
    )

    root = Path(args.root).resolve()
    project = _load_project(root)
    for value in (args.claim_id, args.actor_ref):
        if _STATE_ID_RE.fullmatch(value) is None:
            raise ValueError("claim and actor identifiers must be bounded")
    if args.action == "reclaim" and _STATE_ID_RE.fullmatch(args.new_claim_id) is None:
        raise ValueError("new claim identifier must be bounded")
    proposal = _load_current_attach_proposal(
        root,
        project["project_id"],
        verify_sources=False,
    )
    try:
        validate_attach_proposal(root, proposal, verify_sources=True)
        source_fresh = True
    except CanonicalAttachError:
        source_fresh = False
    state_store = _open_state_store(root, project)
    read_result = _read_state_result(state_store, project["project_id"])
    snapshot = read_result["snapshot"]
    claim = next(
        (item for item in snapshot["claims"] if item["claim_id"] == args.claim_id),
        None,
    )
    if claim is None:
        raise ValueError("claim was not found")
    source_recovery = None
    original_proposal = proposal
    proposal_path = root / ".continuity/attach-proposal.json"
    if not source_fresh:
        active_ids = snapshot["project"]["active_work_ids"]
        primary_work_id = snapshot["project"]["primary_work_id"]
        if active_ids != [claim["work_id"]] or primary_work_id != claim["work_id"]:
            raise ValueError("source recovery requires the primary active Work")
        if claim["status"] != "active" or claim["actor_ref"] != args.actor_ref:
            raise ValueError("source recovery claim does not match the active owner")
        lease_expires = datetime.fromisoformat(
            claim["lease_expires_at"].replace("Z", "+00:00")
        )
        lease_is_valid = lease_expires > datetime.now(UTC)
        if args.action == "heartbeat" and not lease_is_valid:
            raise ValueError("stale source heartbeat requires a valid claim lease")
        if args.action == "reclaim" and lease_is_valid:
            raise ValueError("stale source reclaim requires an expired claim lease")
        try:
            prior_checkpoint = ArtifactRef.from_document(
                json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
            )
            restore_checkpoint(
                prior_checkpoint,
                _checkpoint_store(root),
                expected_project_id=project["project_id"],
                expected_revision=read_result["revision"],
                expected_event_head=read_result["event_head"],
                expected_governance_ref=snapshot["project"]["governance_ref"],
                expected_plan_sha256=_canonical_master_sha256(original_proposal),
                expected_registry_digest=read_result["registry_digest"],
            )
        except (
            OSError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            CheckpointError,
        ) as exc:
            raise ValueError(
                "source recovery requires the verified pre-change checkpoint"
            ) from exc
        refreshed, changed_sources = _refreshed_attach_proposal(
            root, project["project_id"], original_proposal
        )
        if not changed_sources:
            raise ValueError("source recovery found no changed canonical source")
        validate_attach_proposal(root, refreshed, verify_sources=True)
        source_digest = _attach_source_digest(refreshed)
        observed_at = datetime.now(UTC).isoformat()
        evidence_id = f"evidence-attach-{refreshed['proposal_sha256'][:16]}"
        source_recovery = {
            "work_id": claim["work_id"],
            "proposal_sha256": refreshed["proposal_sha256"],
            "changed_sources": changed_sources,
            "evidence": {
                "evidence_id": evidence_id,
                "kind": "artifact",
                "artifact_ref": f"artifact://sha256/{source_digest}",
                "content_sha256": source_digest,
                "validity": "verified",
                "observed_at": observed_at,
                "verified_at": observed_at,
            },
        }
        proposal = refreshed
        _write_json_atomic(proposal_path, proposal)
    if args.action == "reclaim" and claim["status"] == "expired":
        successor = next(
            (
                item
                for item in snapshot["claims"]
                if item["claim_id"] == args.new_claim_id
            ),
            None,
        )
        replay_matches = (
            successor is not None
            and successor["status"] == "active"
            and claim["actor_ref"] == args.actor_ref
            and successor["actor_ref"] == args.actor_ref
            and successor["work_id"] == claim["work_id"]
            and successor["scope_owners"] == claim["scope_owners"]
            and successor["claimed_at"] == claim["released_at"]
            and snapshot["project"]["primary_work_id"] == successor["work_id"]
        )
        if not replay_matches:
            raise ValueError("reclaim replay does not match the active successor claim")
        try:
            checkpoint_ref = ArtifactRef.from_document(
                json.loads(_checkpoint_ref_file(root).read_text(encoding="utf-8"))
            )
            restore_checkpoint(
                checkpoint_ref,
                _checkpoint_store(root),
                expected_project_id=project["project_id"],
                expected_revision=read_result["revision"],
                expected_event_head=read_result["event_head"],
                expected_governance_ref=snapshot["project"]["governance_ref"],
                expected_plan_sha256=_canonical_master_sha256(proposal),
                expected_registry_digest=read_result["registry_digest"],
            )
        except (
            OSError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            CheckpointError,
        ) as exc:
            raise ValueError(
                "reclaim replay requires the verified current checkpoint"
            ) from exc
        print(
            json.dumps(
                {
                    "status": "already-reclaimed",
                    "project_id": project["project_id"],
                    "claim_id": successor["claim_id"],
                    "revision": read_result["revision"],
                    "event_head": read_result["event_head"],
                    "lease_expires_at": successor["lease_expires_at"],
                    "checkpoint_ref": checkpoint_ref.to_document(),
                    "checkpoint_verified": True,
                },
                sort_keys=True,
            )
        )
        return 0
    now_text = datetime.now(UTC).isoformat()
    pending_checkpoint_path = _transition_pending_checkpoint_file(root)

    def publish_and_verify(candidate: dict[str, Any]) -> dict[str, Any]:
        checkpoint_ref = publish_checkpoint(
            candidate,
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        restore_checkpoint(
            checkpoint_ref,
            _checkpoint_store(root),
            expected_project_id=project["project_id"],
            expected_revision=candidate["revision"],
            expected_event_head=candidate["event_head"],
            expected_governance_ref=candidate["snapshot"]["project"]["governance_ref"],
            expected_plan_sha256=_canonical_master_sha256(proposal),
            expected_registry_digest=candidate["registry_digest"],
        )
        _write_json_atomic(pending_checkpoint_path, checkpoint_ref.to_document())
        return checkpoint_ref.to_document()

    service = _state_service(
        state_store,
        authorizer=_LocalWorkflowAuthorizer(),
        clock=lambda: now_text,
        event_id_factory=lambda request_id: f"event-{request_id}",
        transition_checkpoint_publisher=publish_and_verify,
    )
    request = {
        "schema_version": LOCAL_CLAIM_RECOVERY_REQUEST_SCHEMA_VERSION,
        "request_id": (
            f"{args.action}-{args.claim_id}-r{read_result['revision']}-"
            f"ttl{args.lease_ttl_ms}-{args.new_claim_id or 'live'}"
        ),
        "project_id": project["project_id"],
        "action": args.action,
        "expected_revision": read_result["revision"],
        "claim_id": args.claim_id,
        "new_claim_id": args.new_claim_id if args.action == "reclaim" else None,
        "actor_ref": args.actor_ref,
        "scope_owners": copy.deepcopy(claim["scope_owners"]),
        "lease_ttl_ms": args.lease_ttl_ms,
        "causation_ref": f"recovery:{args.claim_id}",
        "correlation_ref": f"project:{project['project_id']}",
    }
    if source_recovery is not None:
        request["source_recovery"] = source_recovery
    response = service.call_tool(
        LOCAL_CLAIM_RECOVERY_TOOL,
        request,
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
    )
    if not response["ok"]:
        pending_checkpoint_path.unlink(missing_ok=True)
        if source_recovery is not None:
            _write_json_atomic(proposal_path, original_proposal)
        raise ValueError(response["error"]["message"])
    result = response["result"]
    checkpoint_ref = ArtifactRef.from_document(result["checkpoint_ref"])
    if pending_checkpoint_path.exists():
        os.replace(pending_checkpoint_path, _checkpoint_ref_file(root))
    else:
        _write_json_atomic(_checkpoint_ref_file(root), checkpoint_ref.to_document())
    print(
        json.dumps(
            {
                "status": args.action,
                "project_id": project["project_id"],
                "claim_id": result["claim"]["claim_id"],
                "revision": result["revision"],
                "event_head": result["event_head"],
                "lease_expires_at": result["claim"]["lease_expires_at"],
                "checkpoint_ref": checkpoint_ref.to_document(),
                "checkpoint_verified": True,
                "source_recovered": result.get("source_recovered", False),
                "source_proposal_sha256": proposal["proposal_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


def _export_state(args: argparse.Namespace) -> int:
    from .local_state_bundle import LocalStateBundleError, export_local_state

    try:
        receipt = export_local_state(
            Path(args.root),
            Path(args.output),
        )
    except LocalStateBundleError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps({"status": "exported", **receipt}, sort_keys=True))
    return 0


def _import_state(args: argparse.Namespace) -> int:
    from .local_state_bundle import LocalStateBundleError, import_local_state

    try:
        receipt = import_local_state(
            Path(args.root),
            Path(args.bundle),
            replace=args.replace,
        )
    except LocalStateBundleError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps({"status": "imported", **receipt}, sort_keys=True))
    return 0


def _rollback_state(args: argparse.Namespace) -> int:
    from .local_state_bundle import LocalStateBundleError, rollback_local_state

    try:
        receipt = rollback_local_state(Path(args.root))
    except LocalStateBundleError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps({"status": "rolled-back", **receipt}, sort_keys=True))
    return 0


def _observe_report(args: argparse.Namespace) -> int:
    from .light_observability import build_observation_report

    root = Path(args.root).resolve()
    data_root = Path(args.data_root).resolve() if args.data_root else None
    report = build_observation_report(
        root,
        data_root=data_root,
        session_limit=args.session_limit,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_register(args: argparse.Namespace) -> int:
    document = register_project(
        args.data_root,
        project_id=args.project_id,
        control_root=args.control_root,
        repository_roots=args.repository_root or [],
    )
    print(json.dumps(document, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_list(args: argparse.Namespace) -> int:
    print(json.dumps(list_projects(args.data_root), ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_resolve(args: argparse.Namespace) -> int:
    document = resolve_project(args.root, args.data_root)
    print(json.dumps(document, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_packet(args: argparse.Namespace) -> int:
    from .collaboration_packet import (
        compose_collaboration_packet,
        compose_safe_collaboration_packet,
    )

    composer = (
        compose_collaboration_packet
        if args.strict
        else compose_safe_collaboration_packet
    )
    packet = composer(
        args.data_root,
        project_id=args.project_id,
        query=args.query,
        assignee=args.assignee,
        max_entities=args.max_entities,
    )
    print(json.dumps(packet, ensure_ascii=False, sort_keys=True))
    return 0


def _goal_print(value, args):
    from . import goals

    if args.format == "brief":
        if value.get("preview") is not None:
            preview = value["preview"]
            lines = [f"Preview: Goal: {preview['title']}"]
            lines.extend(
                f"  {item['milestone_id']}: {item['title']}"
                for item in preview.get("milestones", [])
            )
            if value.get("applied"):
                lines.append("Applied: yes")
            print("\n".join(lines))
        else:
            print(goals.brief(value))
    else:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return 0


def _goal_command(args: argparse.Namespace) -> int:
    from . import goals

    actor = getattr(args, "actor", None) or os.environ.get("CONTINUITY_ASSIGNEE")
    common = {
        "actor": actor,
        "expected_revision": getattr(args, "expected_revision", None),
        "controller_token": getattr(args, "controller_token", None),
    }
    if args.goal_action == "show":
        value = goals.show_goals(args.data_root, args.project_id)
    elif args.goal_action == "set":
        value = goals.set_goal(
            args.data_root,
            args.project_id,
            title=args.title,
            description=args.description,
            success_criteria=args.success_criterion or [],
            status=args.status,
            **common,
        )
    elif args.goal_action == "progress":
        value = goals.progress(args.data_root, args.project_id)
    elif args.goal_action == "milestone-add":
        value = goals.add_milestone(
            args.data_root,
            args.project_id,
            milestone_id=args.milestone_id,
            title=args.title,
            description=args.description,
            order=args.order,
            status=args.status,
            target_date=args.target_date,
            **common,
        )
    elif args.goal_action == "milestone-update":
        value = goals.update_milestone(
            args.data_root,
            args.project_id,
            milestone_id=args.milestone_id,
            title=args.title,
            description=args.description,
            order=args.order,
            status=args.status,
            target_date=args.target_date,
            **common,
        )
    else:
        value = goals.import_master(
            args.file,
            data_root=args.data_root,
            project_id=args.project_id,
            actor=actor,
            apply=args.apply,
            expected_revision=args.expected_revision,
            controller_token=args.controller_token,
        )
        value = {"preview": value, **value}
    return _goal_print(value, args)


def _collaboration_task_add(args: argparse.Namespace) -> int:
    from .delivery_records import task_body

    body = task_body(args)
    if body is None:
        raise ValueError(
            "task body is required at creation; pass --body or --body-file (dispatch refuses empty cards)"
        )
    task = add_task(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        lane_id=args.lane_id,
        mode=args.mode,
        priority=args.priority,
        title=args.title,
        objective=args.objective,
        next_action=args.next_action,
        exit_criteria=args.exit_criterion,
        worktree=args.worktree,
        allowed_files=args.allowed_file or [],
        preauthorized_effects=args.preauthorized_effect or [],
        queued_effects=args.queued_effect or [],
        dependencies=args.dependency or [],
        assignee=args.assignee,
        branch=args.branch,
        commit=args.commit,
        verification=args.verification,
        landed_commit=args.landed_commit,
        released_in=args.released_in,
        body=body,
        min_tier=getattr(args, "min_tier", None),
        only_families=getattr(args, "only_family", None),
        deny_models=getattr(args, "deny_model", None),
        requires=getattr(args, "requires", None),
        requires_policy=getattr(args, "requires_policy", None),
        report_policy=args.report_policy,
        milestone_id=args.milestone,
        domains=getattr(args, "domain", None),
        worker_kill_guard=getattr(args, "worker_kill_guard", None),
        actor=args.actor
        if args.actor is not None
        else os.environ.get("CONTINUITY_ASSIGNEE") or None,
    )
    print(json.dumps(task, ensure_ascii=False, sort_keys=True))
    return 0


def _check_checkout(args: argparse.Namespace):
    from .collaboration_registry import _load_ledger, resolve_project

    root = Path(args.root or ".").resolve()
    project_id = args.project_id
    if project_id is None:
        project = resolve_project(root, args.data_root)
        project_id = project["project_id"] if project else None
    checkout = root
    task = None
    if args.task:
        if not project_id:
            raise ValueError("--task requires --project-id or a registered checkout")
        ledger = _load_ledger(Path(args.data_root) if args.data_root else default_data_root(), project_id)
        task = next((item for item in ledger["tasks"] if item["task_id"] == args.task), None)
        if task is None:
            raise ValueError(f"task_id {args.task} does not exist")
        if task.get("worktree"):
            checkout = Path(task["worktree"])
    return project_id, checkout, task


def _check_run(args: argparse.Namespace) -> int:
    from . import diagnostics

    project_id, checkout, task = _check_checkout(args)
    if not checkout.is_dir():
        raise ValueError(f"checkout does not exist: {checkout}")
    result = diagnostics.run_registered_checks(
        args.data_root,
        project_id,
        checkout,
        all_checks=args.all_checks,
    )
    if task and project_id:
        diagnostics.record_event(
            args.data_root or default_data_root(),
            project_id,
            task["task_id"],
            result,
            assignee=task.get("assignee"),
        )
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        for row in result["checks"]:
            print(f"{row['id']}: {row['seconds']:.3f}s")
        if result["summary"]:
            print(result["summary"])
        elif not result["checks"]:
            print("no registered checks selected")
    return 1 if result["counts"]["errors"] else 0


def _parse_since(value: str | None):
    from datetime import UTC, datetime, timedelta

    if not value:
        return None
    match = re.fullmatch(r"(\d+)([dhm])", value.strip().lower())
    if not match:
        raise ValueError("--since must be a duration such as 30d, 12h or 90m")
    amount, unit = int(match[1]), match[2]
    seconds = amount * {"d": 86400, "h": 3600, "m": 60}[unit]
    return datetime.now(UTC) - timedelta(seconds=seconds)


def _check_stats(args: argparse.Namespace) -> int:
    from . import diagnostics

    since = _parse_since(args.since)
    changes = list_changes(
        args.data_root,
        project_id=args.project_id,
        since=0,
        max_results=500,
    )["changes"]
    events = []
    for row in changes:
        if row.get("event") != "task.diagnostics":
            continue
        if since:
            from datetime import datetime

            try:
                observed = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if observed < since:
                continue
        events.append(row)
    value = diagnostics.aggregate_stats(events)
    if args.format == "json":
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    else:
        print(f"events: {value['events']}")
        for heading in ("violations", "by_assignee", "by_model"):
            print(heading)
            for name, count in value[heading].items():
                print(f"  {name}: {count}")
    return 0


def _is_bulk_batch(args: argparse.Namespace) -> bool:
    """``--batch`` is a file of updates only without ``--task-id``."""
    return bool(getattr(args, "batch", None)) and not getattr(args, "task_id", None)


def _collaboration_task_update(args: argparse.Namespace) -> int:
    """Run the update; remember a failure so a dispatch cannot start on old instructions."""
    from .worker_dispatch import (
        _update_fields,
        clear_failed_update,
        record_failed_update,
    )

    task_id = getattr(args, "task_id", None)
    bulk_batch = _is_bulk_batch(args)
    try:
        code = _collaboration_task_update_now(args)
    except Exception as exc:
        if task_id and not bulk_batch:
            record_failed_update(
                args.data_root, args.project_id, task_id, _update_fields(args), exc
            )
        raise
    if task_id and not bulk_batch:
        if code in (0, None):
            clear_failed_update(args.data_root, args.project_id, task_id)
        else:
            record_failed_update(
                args.data_root, args.project_id, task_id, _update_fields(args),
                f"update exited with code {code}",
            )
    return code


def _fetch_back_for_update(args: argparse.Namespace, report):
    """Fetch the report's branch and commit into the authority repository.

    Best-effort and idempotent: it runs before the card is written so the
    fetch result can be appended to the report, and returns None when the
    update does not carry both a commit and a report (nothing to fetch back).
    """
    if not (getattr(args, "commit", None) and getattr(args, "report_file", None)):
        return None
    from . import commit_fetch_back

    return commit_fetch_back.fetch_back(
        args.data_root,
        args.project_id,
        args.task_id,
        source=commit_fetch_back.worker_checkout(args.data_root, args.project_id, args.task_id),
        branch=args.branch,
        commit=args.commit,
        text=(report or {}).get("text"),
        job_id=commit_fetch_back.current_job_id(
            args.data_root, args.project_id, args.task_id
        ),
    )


def _check_changes_for_update(args: argparse.Namespace, commits_fetch):
    """Record the guarded checks the fetched commits changed (verification_gate VI-2).

    Runs only when the update fetched commits back. A dry run compares the tip
    without storing the record.
    """
    if commits_fetch is None:
        return None
    from . import check_changes, commit_fetch_back

    return check_changes.record(
        args.data_root,
        args.project_id,
        args.task_id,
        commits_fetch,
        job_id=commit_fetch_back.current_job_id(
            args.data_root, args.project_id, args.task_id
        ),
        dry_run=getattr(args, "dry_run", False),
    )


def _diagnostics_for_update(args, report):
    """Run changed-file registered checks before a worker requests review."""
    if getattr(args, "status", None) != "ready-for-review":
        return report, None
    from . import diagnostics
    from .collaboration_registry import CollaborationRegistryError, load_task_record
    from .verification_gate import gate_mode

    data_root = Path(args.data_root) if args.data_root else default_data_root()
    record = load_task_record(data_root, project_id=args.project_id, task_id=args.task_id)
    task = record["task"] if record else None
    if task is None:
        raise CollaborationRegistryError("task_id does not exist")
    checkout = Path(task.get("worktree") or os.getcwd())
    if not checkout.is_dir():
        raise CollaborationRegistryError(f"diagnostic checkout does not exist: {checkout}")
    mode = gate_mode(data_root, args.project_id)
    if mode == "off":
        return report, None
    result = diagnostics.run_registered_checks(data_root, args.project_id, checkout)
    diagnostics.record_event(
        data_root,
        args.project_id,
        args.task_id,
        result,
        assignee=task.get("assignee"),
        mode=mode,
        outcome=(
            "refused"
            if result["counts"]["errors"] and mode == "enforce"
            else "would-refuse"
            if result["counts"]["errors"]
            else "recorded"
        ),
    )
    if result["diagnostics"] and report is not None and not (
        mode == "enforce" and result["counts"]["errors"]
    ):
        report = {**report, "text": diagnostics.append_report_section(report["text"], result)}
        if args.report_file:
            Path(args.report_file).write_text(report["text"], encoding="utf-8")
    if result["counts"]["errors"] and mode == "enforce":
        raise CollaborationRegistryError(
            "diagnostic delivery gate refuses this transition: " + result["summary"],
            failed_gate="diagnostics",
            diagnostics=result["diagnostics"],
            counts=result["counts"],
        )
    return report, result


def _collaboration_task_update_now(args: argparse.Namespace) -> int:
    if _is_bulk_batch(args):
        from .gitea_cli import batch_update

        args.file = args.batch
        return batch_update(args)
    if not getattr(args, "task_id", None):
        raise ValueError("one of --task-id or --batch is required")
    if getattr(args, "clear_dependencies", False) and getattr(args, "dependency", None):
        raise ValueError("choose --dependency or --clear-dependencies, not both")
    from .delivery_records import read_report, task_body

    report = read_report(args.report_file) if args.report_file else None
    commits_fetch = _fetch_back_for_update(args, report)
    report, diagnostics_result = _diagnostics_for_update(args, report)
    check_changes = _check_changes_for_update(args, commits_fetch)
    if commits_fetch is not None and report is not None:
        from . import commit_fetch_back

        augmented = commit_fetch_back.with_section(report, commits_fetch)
        if augmented is not report and args.report_file:
            try:
                Path(args.report_file).write_text(augmented["text"], encoding="utf-8")
            except OSError:
                pass
        report = augmented

    task = update_task(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        status=args.status,
        next_action=args.next_action,
        blocked_reason=args.blocked_reason,
        result=args.result,
        assignee=args.assignee,
        branch=args.branch,
        commit=args.commit,
        clear_commit=getattr(args, "clear_commit", False),
        verification=args.verification,
        landed_commit=args.landed_commit,
        released_in=args.released_in,
        worktree=args.worktree,
        allowed_files=args.allowed_file,
        dependencies=[] if args.clear_dependencies else args.dependency,
        unassign=args.unassign,
        controller_token=args.controller_token,
        report=report,
        verification_data=json.loads(args.verification_json)
        if args.verification_json
        else None,
        body=task_body(args),
        title=getattr(args, "title", None),
        objective=getattr(args, "objective", None),
        priority=getattr(args, "priority", None),
        exit_criteria=getattr(args, "exit_criterion", None),
        min_tier=getattr(args, "min_tier", None),
        only_families=getattr(args, "only_family", None),
        deny_models=getattr(args, "deny_model", None),
        clear_model_constraints=getattr(args, "clear_model_constraints", False),
        requires=getattr(args, "requires", None),
        requires_policy=getattr(args, "requires_policy", None),
        clear_requires=getattr(args, "clear_requires", False),
        force=args.force,
        force_reason=args.force_reason,
        actor=args.actor
        if args.actor is not None
        else os.environ.get("CONTINUITY_ASSIGNEE") or None,
        dry_run=getattr(args, "dry_run", False),
        accept_check_changes=getattr(args, "accept_check_changes", None),
        unverified_reason=getattr(args, "unverified_reason", None),
        milestone_id=getattr(args, "milestone", None),
        domains=getattr(args, "domain", None),
        batch=getattr(args, "batch", None),
        worker_kill_guard=getattr(args, "worker_kill_guard", None),
    )
    if getattr(args, "dry_run", False):
        print(
            json.dumps(
                {
                    **task,
                    "dry_run": True,
                    "written": False,
                    **({"check_changes": check_changes} if check_changes is not None else {}),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    from .delivery_records import detail_view

    detail = detail_view(args.data_root, args.project_id, args.task_id)
    gaps = detail.get("evidence_gaps", [])
    print(
        json.dumps(
            {
                **task,
                "evidence_gaps": gaps,
                "planning_warnings": detail.get("planning_warnings", []),
                **({"commits_fetch": commits_fetch} if commits_fetch is not None else {}),
                **({"check_changes": check_changes} if check_changes is not None else {}),
                **({"review_verdict": detail["verdict"]} if detail.get("verdict") else {}),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _collaboration_task_next(args: argparse.Namespace) -> int:
    task = next_task(args.data_root, project_id=args.project_id, assignee=args.assignee)
    print(json.dumps(task, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_task_claim(args: argparse.Namespace) -> int:
    if not args.assignee:
        raise ValueError(
            "local task claim requires --assignee; shared tasks use authenticated account"
        )
    task = claim_task(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        assignee=args.assignee,
        worktree=args.worktree,
    )
    print(json.dumps(task, ensure_ascii=False, sort_keys=True))
    return 0


def _lifecycle_actor(args: argparse.Namespace) -> str:
    actor = getattr(args, "actor", None) or os.environ.get("CONTINUITY_ASSIGNEE")
    if not actor:
        raise ValueError("actor is required; pass --actor or set CONTINUITY_ASSIGNEE")
    return actor


def _collaboration_task_close(args: argparse.Namespace) -> int:
    from .task_lifecycle import close_task

    task = close_task(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        kind=args.kind,
        reason=args.reason,
        actor=_lifecycle_actor(args),
        controller_token=args.controller_token,
    )
    print(json.dumps(task, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_task_reopen(args: argparse.Namespace) -> int:
    from .task_lifecycle import reopen_task

    task = reopen_task(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        reason=args.reason,
        actor=_lifecycle_actor(args),
        controller_token=args.controller_token,
    )
    print(json.dumps(task, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_task_archive(args: argparse.Namespace) -> int:
    from .task_lifecycle import archive_tasks

    result = archive_tasks(
        args.data_root,
        project_id=args.project_id,
        task_ids=args.task_id,
        ended_before=args.ended_before,
        apply=args.apply,
        actor=_lifecycle_actor(args),
        controller_token=args.controller_token,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_task_bulk_close(args: argparse.Namespace) -> int:
    from .task_lifecycle import bulk_close

    result = bulk_close(
        args.data_root,
        project_id=args.project_id,
        status=args.status,
        assignee=args.assignee,
        lane_id=args.lane_id,
        updated_before=args.updated_before,
        query=args.query,
        kind=args.kind,
        reason=args.reason,
        apply=args.apply,
        actor=_lifecycle_actor(args),
        controller_token=args.controller_token,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _task_list_detail(details):
    """What a task list shows from one card's details."""
    body = details.get("body")
    text = body.casefold() if isinstance(body, str) else ""
    return {
        "milestone_id": details.get("milestone_id"),
        "evidence_gaps": details.get("evidence_gaps", []),
        "planning_warnings": details.get("planning_warnings", []),
        "body_names_dependency": any(
            marker in text
            for marker in ("depends on:", "dependency:", "依赖：", "依赖:")
        ),
    }


def _collaboration_task_list(args: argparse.Namespace) -> int:
    if args.max_results is not None and args.max_results < 1:
        raise ValueError("max_results must be positive")
    from .metadata_pages import tasks_page

    if args.archived:
        from .task_lifecycle import list_archived_tasks
        from .planning_api import render

        value = tasks_page(
            args.data_root,
            args.project_id,
            list_archived_tasks(
                args.data_root, project_id=args.project_id, query=args.query
            ),
            query={"archived": True, "query": args.query},
            budget=args.max_output_bytes,
            page_size=args.max_results,
            metadata={"authority": "local-collaboration", "read_model": "archive-index"},
        )
        print(render(value, format=args.format, max_output_bytes=args.max_output_bytes or 8192))
        return 0

    query = {
        k: getattr(args, k)
        for k in (
            "status",
            "assignee",
            "lane_id",
            "updated_after",
            "query",
            "all",
            "summary",
            "evidence_gaps",
            "dependencies_ready",
        )
    }
    snapshot_query = {**query, "backend": "local-collaboration"}
    if args.cursor:
        from .planning_api import render

        page = tasks_page(
            args.data_root,
            args.project_id,
            [],
            query=snapshot_query,
            budget=args.max_output_bytes,
            cursor=args.cursor,
            page_size=args.max_results,
        )
        print(render(page, format=args.format, max_output_bytes=args.max_output_bytes))
        return 0
    from .collaboration_registry import load_ledger_outline

    ledger = load_ledger_outline(
        args.data_root, args.project_id, detail=_task_list_detail
    )
    tasks = list_tasks(
        args.data_root,
        project_id=args.project_id,
        status=args.status,
        assignee=args.assignee,
        lane_id=args.lane_id,
        updated_after=args.updated_after,
        query=args.query,
        dependencies_ready=args.dependencies_ready,
        ledger=ledger,
    )
    if args.status is None and not args.all:
        tasks = [
            item
            for item in tasks
            if item["status"] in {"queued", "active", "dispatched", "blocked"}
        ]
    tasks.sort(key=lambda item: (item["updated_at"], item["task_id"]), reverse=True)
    from .collaboration_registry import dependencies_ready as task_dependencies_ready

    for task in tasks:
        task["dependencies_ready"] = task_dependencies_ready(task, ledger)
    if args.summary:
        value = [
            {
                key: task[key]
                for key in (
                    "task_id",
                    "status",
                    "assignee",
                    "lane_id",
                    "title",
                    "next_action",
                    "priority",
                    "created_at",
                    "dependencies",
                    "dependencies_ready",
                    "updated_at",
                )
            }
            for task in tasks
        ]
    else:
        value = tasks
    details = ledger.get("task_details", {})
    for row in value:
        # The milestone lives in the card details, not the top-level task row;
        # summary and full listings both expose it next to priority and dates.
        detail = details.get(row["task_id"]) or _task_list_detail({})
        row["milestone_id"] = detail["milestone_id"]
        for field in ("evidence_gaps", "planning_warnings"):
            if detail[field]:
                row[field] = detail[field]
        if not row.get("dependencies") and detail["body_names_dependency"]:
            row["legacy_dependency_hint"] = {
                "status": "body-text-not-structured-dependency",
                "repair_command": (
                    "continuity collaboration task update --project-id "
                    + args.project_id
                    + " --task-id "
                    + row["task_id"]
                    + " --dependency <task-id>"
                ),
                "note": "Continuity does not silently infer dependencies from prose.",
            }
    if args.evidence_gaps:
        value = [row for row in value if row.get("evidence_gaps")]
    from .planning_api import render

    value = tasks_page(
        args.data_root,
        args.project_id,
        value,
        query=snapshot_query,
        budget=args.max_output_bytes,
        page_size=args.max_results,
        metadata={
            "authority": "local-collaboration",
            "read_model": "project-local-page-snapshot",
        },
    )

    print(
        render(
            value, format=args.format, max_output_bytes=args.max_output_bytes or 8192
        )
    )
    return 0


def _collaboration_changes(args: argparse.Namespace) -> int:
    from .change_consumers import command

    return command(args, list_changes, _bounded_changes)


def _bounded_changes(value: dict, budget: int) -> str:
    if budget < 1024:
        raise ValueError("--max-output-bytes must be at least 1024")
    value = copy.deepcopy(value)
    value["returned_bytes"] = 0
    while True:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
        size = len(payload.encode()) + 1
        if value["returned_bytes"] != size:
            value["returned_bytes"] = size
            continue
        if size <= budget:
            return payload
        value["truncated"] = True
        if len(value["changes"]) > 1:
            value["changes"].pop()
            value["next_cursor"] = value["changes"][-1]["cursor"]
            continue
        if not value["changes"]:
            raise ValueError("event envelope exceeds output budget")
        row = value["changes"][0]
        # Preserve the finish fact and cursor when large log tails do not fit.
        if not row.get("details_omitted"):
            value["changes"][0] = {
                k: v
                for k, v in row.items()
                if k
                in {
                    "cursor",
                    "event",
                    "task_id",
                    "attempt_id",
                    "status",
                    "return_code",
                    "reason",
                    "assignee",
                    "card_status",
                    "card_projection",
                    "event_id",
                }
            }
            value["changes"][0]["details_omitted"] = True
        else:
            for key in ("reason", "assignee", "event_id", "card_projection"):
                if key in row:
                    row.pop(key)
                    break
            else:
                raise ValueError(
                    "event identifiers exceed output budget; increase --max-output-bytes"
                )


def _collaboration_wait(args: argparse.Namespace) -> int:
    from .collaboration_registry import wait_for_changes

    if args.max_output_bytes < 1024:
        raise ValueError("--max-output-bytes must be at least 1024")
    value = wait_for_changes(
        args.data_root,
        project_id=args.project_id,
        since=args.since,
        event=args.event,
        task_id=args.task_id,
        assignee=args.assignee,
        timeout_seconds=args.timeout_seconds,
    )
    print(_bounded_changes(value, args.max_output_bytes))
    return 2 if value["timed_out"] else 0


def _notify(args: argparse.Namespace) -> int:
    from . import owner_channel

    if args.notify_command == "configure":
        value = owner_channel.configure(
            args.data_root,
            owner_id=args.owner_id,
            token_file=args.token_file,
            projects=args.project,
            recipient=args.recipient,
            routes=dict(route.split("=", 1) for route in args.route or []),
            evidence_roots=args.evidence_root,
            default_timers=args.timer,
            wake_commands=dict(item.split("=", 1) for item in args.wake or []),
        )
    elif args.notify_command == "status":
        from . import owner_service

        value = {**owner_channel.channel_status(args.data_root), "service": owner_service.installed()}
    elif args.notify_command == "bind":
        if not owner_channel.config_path(args.data_root).exists():
            if not args.project or not args.recipient:
                raise ValueError("first bind needs --project and --recipient")
            owner_channel.configure(
                args.data_root,
                owner_id=None,
                token_file=None,
                projects=args.project,
                recipient=args.recipient,
            )
        from . import owner_service

        if not args.yes and not sys.stdin.isatty():
            raise ValueError("confirm in an interactive terminal or pass --yes")
        client = owner_channel.TelegramClient(owner_channel.read_token(args.token_file))

        def confirm(account):
            shown = f"@{account['username']} " if account.get("username") else ""
            print(f"收到 {shown}{account['name']}（ID {account['id']}）的绑定请求。", file=sys.stderr)
            if args.yes:
                return True
            return input("绑定这个账号？[y/N] ").strip().lower() in {"y", "yes"}

        try:
            lock = owner_service.single_instance(args.data_root)
            lock.__enter__()
        except owner_service.ServiceError:
            raise ValueError("stop the running owner channel before binding; both would read the same updates") from None
        try:
            value = owner_channel.bind(
                args.data_root,
                client,
                token_file=args.token_file,
                confirm=confirm,
                show=lambda line: print(line, file=sys.stderr, flush=True),
            )
        finally:
            lock.__exit__(None, None, None)
    elif args.notify_command == "unbind":
        value = owner_channel.unbind(args.data_root)
    elif args.notify_command == "sink":
        if args.sink_command == "add":
            value = owner_channel.add_sink(args.data_root, name=args.name, url_file=args.url_file)
            if owner_channel.channel_status(args.data_root)["serving"]:
                value["note"] = "restart the running channel to use the new sink"
        elif args.sink_command == "remove":
            value = owner_channel.remove_sink(args.data_root, name=args.name)
        else:
            value = owner_channel.test_sink(args.data_root, name=args.name)
    elif args.notify_command == "service":
        from . import owner_service

        if args.service_command == "install":
            value = owner_service.install(args.data_root, start=not args.no_start)
        elif args.service_command == "uninstall":
            value = owner_service.uninstall()
        else:
            value = {
                "service": owner_service.installed(),
                "serving": owner_channel.channel_status(args.data_root)["serving"],
                "log": str(owner_service.log_path(args.data_root)),
            }
    elif args.notify_command == "send":
        channel = owner_channel.build_channel(args.data_root)
        result = channel.notify(args.text, project=args.project, options=args.option)
        value = {"sent": True, "message_id": result.get("message_id")}
    elif args.notify_command == "ask":
        from . import owner_questions

        value = owner_questions.ask(
            args.data_root,
            project_id=args.project,
            asker=args.asker,
            question=args.question,
            options=args.option,
            recommended=args.recommended,
            images=[dict(path=part.split("=", 1)[0], caption=(part.split("=", 2)[1] if "=" in part else ""), option=(part.split("=", 2)[2] if part.count("=") >= 2 else "")) for part in args.image or []],
            supersedes=args.supersedes,
            urgency=args.urgency,
            expires_hours=args.expires_hours,
            resume_on_answer=args.resume,
            task_id=args.task_id,
        )
    elif args.notify_command == "questions":
        from . import owner_questions

        value = owner_questions.list_questions(
            args.data_root,
            project_id=args.project,
            status=None if args.status == "all" else args.status,
        )
    elif args.notify_command == "answer":
        from . import owner_questions

        value = owner_questions.answer(
            args.data_root,
            project_id=args.project,
            question_id=args.question_id,
            text=args.text,
            via="cli",
            answered_by=args.answered_by,
        )
    elif args.notify_command == "action":
        channel = owner_channel.build_channel(args.data_root)
        channel.resolve_username()
        task = channel.request_action(
            args.title,
            detail=args.detail,
            steps=args.step,
            project=args.project,
            priority=args.priority,
        )
        value = {"task_id": task["task_id"], "assignee": task["assignee"]}
    elif args.notify_command == "stage":
        channel = owner_channel.build_channel(args.data_root)
        channel.resolve_username()
        result = channel.send_stage_report(
            args.title,
            summary=args.summary,
            recommendations=args.next,
            project=args.project,
            metrics=[owner_channel._parse_metric(item) for item in args.metric or []],
        )
        channel.send_evidence(args.project or channel.projects[0], args.image, args.title, files=args.file)
        value = {"sent": True, "message_id": result.get("message_id")}
        evidence = getattr(channel, "last_evidence", None)
        if evidence and (args.image or args.file):
            value["attachments"] = evidence
    else:
        from . import owner_service

        if args.log_file or sys.stderr is None:
            log = owner_service.LogFile(Path(args.log_file or owner_service.log_path(args.data_root)))
        else:
            def log(line):
                print(line, file=sys.stderr, flush=True)
        try:
            with owner_service.single_instance(args.data_root):
                channel = owner_channel.build_channel(args.data_root, log=log)
                log("owner channel started")
                owner_channel.serve(
                    channel,
                    default_timers=owner_channel.load_config(args.data_root).get("default_timers"),
                    log=log,
                )
        except (owner_channel.OwnerChannelError, owner_service.ServiceError) as error:
            log(f"owner channel did not start: {error}")
            raise
        return 0
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


def _whoami(args: argparse.Namespace) -> int:
    project = resolve_project(args.root, args.data_root)
    host_session_key = "".join(("CL", "AUDE", "_SESSION_ID"))
    identity = (
        args.assignee
        or os.environ.get("CONTINUITY_ASSIGNEE")
        or os.environ.get("CODEX_SESSION_ID")
        or os.environ.get(host_session_key)
    )
    controller = args.controller or os.environ.get("CONTINUITY_CONTROLLER")
    print(
        json.dumps(
            {
                "project_id": project["project_id"] if project else None,
                "root": str(Path(args.root).resolve()),
                "assignee": identity,
                "controller": controller,
                "hint": "run collaboration packet --assignee ASSIGNEE"
                if identity
                else "set CONTINUITY_ASSIGNEE or pass --assignee",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _collaboration_run(args: argparse.Namespace) -> int:
    if not args.commandline:
        raise ValueError("run requires a command after --")
    commandline = list(args.commandline)
    if commandline and commandline[0] == "--":
        commandline.pop(0)
    if not commandline:
        raise ValueError("run requires a command after --")
    from .disk_headroom import require as require_disk_headroom, retry_gate, work_path
    from .supervisor import run_attempt

    require_disk_headroom(work_path(args.data_root), args.data_root, args.project_id)
    result = run_attempt(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        assignee=args.assignee,
        command=commandline,
        before_auto_resume=retry_gate(args.data_root, args.project_id),
        event_prefix="run",
        timeout_seconds=args.timeout_seconds,
        idle_timeout_seconds=args.idle_timeout_seconds,
        heartbeat_seconds=args.heartbeat_seconds,
        model=args.model,
    )
    print(
        json.dumps(
            {**result, "task_id": args.task_id, "assignee": args.assignee},
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if result["status"] == "completed" else 2


def _collaboration_integrity_scan(args: argparse.Namespace) -> int:
    from .collaboration_registry import CollaborationRegistryError, scan_task_integrity
    from .integrity_scan import format_scan_text

    try:
        result = scan_task_integrity(
            args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            base=args.base,
            commit=args.commit,
        )
    except (CollaborationRegistryError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    if args.format == "text":
        print(format_scan_text(result))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _collaboration_context_command(args: argparse.Namespace) -> int:
    from .collaboration_context import (
        add_commitment,
        add_rule,
        close_commitment,
        list_commitments,
        list_rules,
    )

    if args.context_command == "rule-add":
        value = add_rule(
            args.data_root,
            project_id=args.project_id,
            rule_id=args.rule_id,
            text=args.text,
            audience=args.audience,
            attachment_file=args.attachment_file,
            scope=args.scope,
        )
    elif args.context_command == "rule-list":
        value = list_rules(
            args.data_root, project_id=args.project_id, audience=args.audience
        )
    elif args.context_command == "commitment-add":
        value = add_commitment(
            args.data_root,
            project_id=args.project_id,
            commitment_id=args.commitment_id,
            text=args.text,
        )
    elif args.context_command == "commitment-close":
        value = close_commitment(
            args.data_root, project_id=args.project_id, commitment_id=args.commitment_id
        )
    else:
        value = list_commitments(args.data_root, project_id=args.project_id)
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return 0


def _supervisor_run(args: argparse.Namespace) -> int:
    from .disk_headroom import require as require_disk_headroom, retry_gate, work_path
    from .supervisor import run_attempt

    command = list(args.commandline)
    if command and command[0] == "--":
        command.pop(0)
    require_disk_headroom(work_path(args.data_root), args.data_root, args.project_id)
    result = run_attempt(
        args.data_root,
        project_id=args.project_id,
        task_id=args.task_id,
        assignee=args.assignee,
        command=command,
        before_auto_resume=retry_gate(args.data_root, args.project_id),
        attempt_id=args.attempt_id,
        timeout_seconds=args.timeout_seconds,
        idle_timeout_seconds=args.idle_timeout_seconds,
        heartbeat_seconds=args.heartbeat_seconds,
        retry=args.retry,
        retry_delay_seconds=args.retry_delay_seconds,
        max_retry_wait_seconds=args.max_retry_wait_seconds,
        resume_command=json.loads(args.resume_argv_json)
        if args.resume_argv_json
        else None,
        thread_file=args.thread_file,
        restart_on_retry=args.restart_on_retry,
        model=args.model,
        report_file=args.report_file,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "completed" else 2


def _supervisor_daemon(args: argparse.Namespace) -> int:
    from .supervisor import daemon_once

    print(
        json.dumps(
            daemon_once(args.data_root, project_id=args.project_id),
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _executor_recommendation(args: argparse.Namespace) -> int:
    from .executor_routing import recommend, save_for_task

    value = recommend(
        complexity=args.complexity,
        urgency=args.urgency,
        blocked_model=args.blocked_model,
        domain=args.domain,
        parallel_safe=args.parallel_safe,
        purpose=args.purpose,
        thinking=args.thinking,
        scenario=args.scenario,
        busy_models=args.busy_model,
        unavailable_models=args.unavailable_model,
        eligible_models=args.eligible_model,
    )
    if args.project_id:
        from .runtime_routing import apply

        value = apply(args.data_root, args.project_id, value)
    if args.save:
        if not args.project_id or not args.task_id:
            raise ValueError("--save requires --project-id and --task-id")
        value = save_for_task(args.data_root, args.project_id, args.task_id, value)
    print(json.dumps(value, ensure_ascii=False))
    return 0


def _executor_scenarios(args: argparse.Namespace) -> int:
    from .executor_routing import SCENARIOS

    print(
        json.dumps(
            {
                "scenarios": {
                    k: v
                    for k, v in SCENARIOS.items()
                    if args.include_legacy
                    or k not in {"security-boundary", "adversarial-review"}
                },
                "advisory_only": True,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _collaboration_drift(args: argparse.Namespace) -> int:
    tasks = list_tasks(args.data_root, project_id=args.project_id)
    findings = []
    now = datetime.now(UTC)
    for task in tasks:
        if task["status"] == "queued" and any(
            token in task["next_action"].casefold()
            for token in ("dispatched", "已派出", "running")
        ):
            findings.append(
                {
                    "task_id": task["task_id"],
                    "kind": "status-mismatch",
                    "message": "queued card says it was dispatched",
                }
            )
        try:
            age_hours = (
                now - datetime.fromisoformat(task["updated_at"].replace("Z", "+00:00"))
            ).total_seconds() / 3600
        except ValueError:
            age_hours = 0
        if task["status"] in {"active", "dispatched"} and age_hours >= args.stale_hours:
            findings.append(
                {
                    "task_id": task["task_id"],
                    "kind": "stale-dispatch",
                    "message": f"no card update for {age_hours:.1f} hours",
                }
            )
    from .controller_observation import report_facts

    findings.extend(
        r
        for r in report_facts(args.data_root, args.project_id, tasks)
        if r["newer_than_card"]
    )
    print(
        json.dumps(
            {
                "schema_version": "context.collaboration-drift/v1alpha1",
                "findings": findings,
                "clean": not findings,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _collaboration_reconcile(args: argparse.Namespace) -> int:
    from .reconcile import brief, reconcile

    try:
        value = reconcile(
            args.data_root,
            project_id=args.project_id,
            root=args.root,
            integration_ref=args.integration_ref,
            stale_days=args.stale_days,
            apply=args.apply,
            actor=args.actor or os.environ.get("CONTINUITY_ASSIGNEE"),
            reason=args.reason,
            task_ids=args.task_id,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(
        brief(value)
        if args.format == "brief"
        else json.dumps(value, ensure_ascii=False, sort_keys=True)
    )
    return 0


def _collaboration_doctor(args: argparse.Namespace) -> int:
    path = (
        project_data_dir(args.data_root or default_data_root(), args.project_id)
        / "dispatch.json"
    )
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        document = {}
    print(
        json.dumps(
            {
                "project_id": args.project_id,
                "ledger_schema": document.get("schema_version"),
                "last_writer_version": document.get("writer_version"),
                "current_cli_version": VERSION,
                "restart_required": document.get("writer_version")
                not in {None, VERSION},
                "mcp_lifecycle": {
                    "process_owner": "calling Codex/Claude host",
                    "survives_host_reboot": False,
                    "reconnect_action": "Open a new host session or restart the MCP server; until then use the CLI or explicit SSH remote CLI",
                },
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _collaboration_effect_request(args: argparse.Namespace) -> int:
    effect = request_effect(
        args.data_root,
        project_id=args.project_id,
        effect_id=args.effect_id,
        task_id=args.task_id,
        requested_by=args.requested_by,
        effect=args.effect,
        target=args.target,
        reason=args.reason,
        evidence_refs=args.evidence_ref or [],
    )
    print(json.dumps(effect, ensure_ascii=False, sort_keys=True))
    return 0


def _collaboration_effect_list(args: argparse.Namespace) -> int:
    print(
        json.dumps(
            list_effects(args.data_root, project_id=args.project_id),
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _collaboration_effect_update(args: argparse.Namespace) -> int:
    effect = update_effect(
        args.data_root,
        project_id=args.project_id,
        effect_id=args.effect_id,
        status=args.status,
    )
    print(json.dumps(effect, ensure_ascii=False, sort_keys=True))
    return 0


def _memory_add(args: argparse.Namespace) -> int:
    from .vocabulary_memory import add_entity

    entity = add_entity(
        args.data_root or default_data_root(),
        entity_id=args.entity_id,
        aliases=args.alias,
        statement=args.statement,
        scope=args.scope,
        source=args.source,
        project_id=args.project_id,
        confidence=args.confidence,
    )
    print(json.dumps(entity, ensure_ascii=False, sort_keys=True))
    return 0


def _memory_list(args: argparse.Namespace) -> int:
    from .vocabulary_memory import list_entities

    data_root = args.data_root or default_data_root()
    entities = list_entities(data_root, project_id=args.project_id)
    print(json.dumps(entities, ensure_ascii=False, sort_keys=True))
    return 0


def _memory_resolve(args: argparse.Namespace) -> int:
    from .vocabulary_memory import resolve as resolve_vocabulary

    data_root = args.data_root or default_data_root()
    entities = resolve_vocabulary(
        data_root,
        args.query,
        project_id=args.project_id,
    )
    print(json.dumps(entities, ensure_ascii=False, sort_keys=True))
    return 0


def _todo_compile(args: argparse.Namespace) -> int:
    from .intent_todo import compile_queue

    queue = compile_queue(
        Path(args.root),
        args.prompt,
        data_root=args.data_root,
        master_path=args.master_path,
        master_section=args.master_section,
        session_id=args.session_id,
        assignee=args.assignee,
    )
    print(
        json.dumps(
            queue or {"status": "no-multi-item-intent"},
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _todo_list(args: argparse.Namespace) -> int:
    from .intent_todo import load_queue

    queue = load_queue(Path(args.root), data_root=args.data_root)
    from .planning_api import render

    value = copy.deepcopy(queue or {"status": "empty"})
    if args.status and value.get("items"):
        value["items"] = [
            item for item in value["items"] if item["status"] == args.status
        ]
    print(render(value, format=args.format, max_output_bytes=args.max_output_bytes))
    return 0


def _plan_inspect(args: argparse.Namespace) -> int:
    from .plan_route import master_route

    print(
        json.dumps(
            master_route(args.root, master_path=args.master_path, section=args.section),
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _todo_complete(args: argparse.Namespace) -> int:
    from .intent_todo import IntentTodoError, complete_item as complete_todo_item

    try:
        queue = complete_todo_item(
            Path(args.root), args.item_id, result=args.result, data_root=args.data_root
        )
    except IntentTodoError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps(queue, ensure_ascii=False, sort_keys=True))
    return 0


def _todo_link(args: argparse.Namespace) -> int:
    from .intent_todo import IntentTodoError, link_item

    try:
        queue = link_item(
            Path(args.root), args.item_id, args.task_id, data_root=args.data_root
        )
    except IntentTodoError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps(queue, ensure_ascii=False, sort_keys=True))
    return 0


def _todo_activate(args: argparse.Namespace) -> int:
    from .intent_todo import activate_item

    value = activate_item(
        args.root,
        args.item_id,
        reason=args.reason,
        data_root=args.data_root,
        session_id=args.session_id,
        assignee=args.assignee,
    )
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return 0


def _todo_from_cards(args):
    from .card_todo import enable
    from .planning_api import render

    render({}, format=args.format, max_output_bytes=args.max_output_bytes)
    print(
        render(
            enable(
                args.root,
                args.data_root,
                assignee=args.assignee,
                lane_id=args.lane_id,
                linked_only=args.linked_only,
                statuses=args.status,
                include_closed=args.all,
            ),
            format=args.format,
            max_output_bytes=args.max_output_bytes,
        )
    )
    return 0


def _todo_block(args: argparse.Namespace) -> int:
    from .intent_todo import IntentTodoError, block_item as block_todo_item

    try:
        queue = block_todo_item(
            Path(args.root), args.item_id, args.reason, data_root=args.data_root
        )
    except IntentTodoError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps(queue, ensure_ascii=False, sort_keys=True))
    return 0


def _planning_help(args: argparse.Namespace) -> int:
    from .planning_api import help_for, render

    print(
        render(
            help_for(args.topic),
            format=args.format,
            max_output_bytes=args.max_output_bytes,
        )
    )
    return 0


def _collaboration_task_show(args: argparse.Namespace) -> int:
    from .task_lifecycle import find_task

    task = find_task(args.data_root, project_id=args.project_id, task_id=args.task_id)
    if task is None:
        raise ValueError("task_id does not exist")
    from .delivery_records import detail_view

    from .dispatcher_verify import report_state

    archived = bool(task.get("archived"))
    stored_details = task.pop("details", None) if archived else None
    task = {
        **task,
        "details": stored_details
        if stored_details is not None
        else detail_view(args.data_root, args.project_id, args.task_id, args.include_report),
        "archived": archived,
        # VI-6: who verified the card's commit, or "running" while the
        # dispatcher's commands are in flight.
        "verification": None
        if archived
        else report_state(args.data_root, args.project_id, args.task_id),
    }
    task["milestone_id"] = task["details"].get("milestone_id")
    from .review_binding import review_state

    review = review_state(args.data_root, args.project_id, task, task["details"])
    if review:
        task["review"] = review
    from .planning_api import render

    print(render(task, format=args.format, max_output_bytes=args.max_output_bytes))
    return 0


def _worktree_inventory(args: argparse.Namespace) -> int:
    from .workspace_inventory import inventory_worktrees

    report = inventory_worktrees(args.root, stale_days=args.stale_days)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _skills_audit(args: argparse.Namespace) -> int:
    from .skills_inventory import audit_skills

    roots = args.skill_root or [
        Path.home() / ".codex" / "skills",
        Path.home() / ".agents" / "skills",
    ]
    report = audit_skills(roots, description_budget=args.description_budget)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _state_add_record(args: argparse.Namespace) -> int:
    import uuid

    from .canonical_attach import validate_attach_proposal
    from .state_mcp import COMMIT_TOOL, RequestContext
    from .state_onboarding import record_changes

    root = Path(args.root).resolve()
    project = _load_project(root)
    store = _open_state_store(root, project)
    snapshot = _read_state_result(store, project["project_id"])["snapshot"]
    changes = record_changes(root, snapshot, args, datetime.now(UTC).isoformat())
    if not changes:
        print(
            json.dumps(
                {
                    "status": "unchanged",
                    "revision": snapshot["project"]["revision"],
                    "state_changed": False,
                }
            )
        )
        return 0
    original_proposal = _load_current_attach_proposal(
        root, project["project_id"], verify_sources=False
    )
    proposal = original_proposal
    changed_sources = []
    if args.refresh_source:
        proposal, changed_sources = _refreshed_attach_proposal(
            root, project["project_id"], original_proposal
        )
        if changed_sources:
            active_claims = [
                item for item in snapshot["claims"] if item["status"] == "active"
            ]
            if any(item["actor_ref"] != args.actor_ref for item in active_claims):
                raise ValueError(
                    "source refresh requires the active claim owner as --actor-ref"
                )
            evidence = _build_attach_evidence(proposal)
            changes.insert(
                0,
                {
                    "collection": "evidence",
                    "object_id": evidence["evidence_id"],
                    "value": evidence,
                },
            )
            for work in snapshot["works"]:
                if work["work_id"] in snapshot["project"]["active_work_ids"]:
                    updated_work = copy.deepcopy(work)
                    updated_work["evidence_ids"] = list(
                        dict.fromkeys([*work["evidence_ids"], evidence["evidence_id"]])
                    )
                    updated_work["revision"] += 1
                    changes.insert(
                        1,
                        {
                            "collection": "works",
                            "object_id": work["work_id"],
                            "value": updated_work,
                        },
                    )
    from .state_mcp import _derive_project_projection
    from .sqlite_state_store import _validate_snapshot

    candidate = copy.deepcopy(snapshot)
    for change in changes:
        values = candidate[change["collection"]]
        key = {
            "works": "work_id",
            "evidence": "evidence_id",
            "decisions": "decision_id",
            "constraints": "constraint_id",
        }[change["collection"]]
        existing = next(
            (item for item in values if item[key] == change["object_id"]), None
        )
        if existing is None:
            values.append(change["value"])
        else:
            existing.update(change["value"])
    for claim in candidate["claims"]:
        if claim["status"] == "active":
            claim["expected_project_revision"] = snapshot["project"]["revision"] + 1
    for effect in candidate["effects"]:
        if effect["status"] in {"authorized", "started"}:
            effect["expected_project_revision"] = snapshot["project"]["revision"] + 1
    _derive_project_projection(
        candidate,
        revision=snapshot["project"]["revision"] + 1,
        updated_at=datetime.now(UTC).isoformat(),
    )
    _validate_snapshot(candidate)
    if not args.apply:
        print(
            json.dumps(
                {
                    "status": "preview",
                    "expected_revision": snapshot["project"]["revision"],
                    "changes": changes,
                    "changed_sources": changed_sources,
                    "state_changed": False,
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.expected_revision is None:
        raise ValueError(
            "--apply requires --expected-revision from the preview receipt"
        )
    # Resume before explicit State writes. Metadata additions never activate Work.
    with contextlib.redirect_stdout(io.StringIO()):
        _resume(
            argparse.Namespace(root=str(root), interaction_cursor=None, skill_lock=None)
        )
    validate_attach_proposal(root, proposal, verify_sources=True)
    response = _state_service(store, authorizer=_LocalWorkflowAuthorizer()).call_tool(
        COMMIT_TOOL,
        {
            "schema_version": "context.state-mcp-request/v1alpha1",
            "request_id": f"plan-add-{uuid.uuid4().hex}",
            "project_id": project["project_id"],
            "expected_revision": args.expected_revision,
            "causation_ref": changes[-1]["object_id"],
            "correlation_ref": "planning-record-add",
            "supersedes_event_id": None,
            "changes": changes,
        },
        context=RequestContext(args.actor_ref, "local-workflow-approved"),
    )
    if not response["ok"]:
        raise ValueError(response["error"]["message"])
    result = response["result"]
    try:
        if changed_sources:
            _write_json_atomic(root / ".continuity/attach-proposal.json", proposal)
        ref = publish_checkpoint(
            _read_state_result(store, project["project_id"]),
            _checkpoint_store(root),
            canonical_plan_sha256=_canonical_master_sha256(proposal),
        )
        _write_json_atomic(_checkpoint_ref_file(root), ref.to_document())
        projection = _refresh_projection_after_state_change(root)
    except (OSError, ValueError, CheckpointError) as exc:
        print(
            json.dumps(
                {
                    "status": "committed-repair-required",
                    "state_changed": True,
                    "revision": result["revision"],
                    "failed_gate": "checkpoint_projection",
                    "next_action": "continuity checkpoint create --root PROJECT_ROOT",
                    "error": str(exc),
                }
            )
        )
        return 2
    print(
        json.dumps(
            {
                "status": "added",
                "state_changed": True,
                "revision": result["revision"],
                "event_head": result["event_head"],
                "checkpoint_ref": ref.to_document(),
                "changed_sources": changed_sources,
                **projection,
            }
        )
    )
    return 0


def _inbox(args: argparse.Namespace) -> int:
    from .collaboration_inbox import (
        acknowledge,
        acknowledge_many,
        list_archived,
        list_messages,
        retention_warnings,
        send_message,
    )

    common = {"project_id": args.project_id, "recipient": args.recipient}
    if args.inbox_command == "send":
        value = send_message(
            args.data_root,
            **common,
            message_id=args.message_id,
            sender=args.sender,
            body=args.body,
            task_id=args.task_id,
        )
    elif args.inbox_command == "ack":
        value = (
            acknowledge(args.data_root, **common, message_id=args.message_id)
            if args.message_id
            else acknowledge_many(
                args.data_root,
                **common,
                before=args.before,
                all_messages=args.all,
                limit=args.limit,
            )
        )
    elif args.inbox_command == "archive":
        from .collaboration_inbox import archive

        value = archive(args.data_root, **common, limit=args.limit, before=args.before)
    elif args.inbox_command == "unread":
        from .collaboration_inbox import unread_summary

        value = unread_summary(
            args.data_root, project_id=args.project_id, recipient=args.recipient
        )
    elif args.inbox_command == "wait":
        from .collaboration_stream import inbox_messages, parse_cursor_map

        timeout = args.timeout_seconds
        if timeout is None and not args.follow:
            timeout = 300
        try:
            for value in inbox_messages(
                args.data_root,
                project_id=args.project_id,
                recipient=args.recipient,
                since_cursor=(
                    0 if args.include_unread else
                    parse_cursor_map(str(args.since_cursor), [args.project_id])[args.project_id]
                    if args.since_cursor is not None else None
                ),
                follow=args.follow,
                timeout_seconds=timeout,
                poll_seconds=args.poll_seconds,
            ):
                print(json.dumps(value, ensure_ascii=False, sort_keys=True), flush=True)
                if value.get("timed_out"):
                    return 2
        except KeyboardInterrupt:
            return 0
        return 0
    else:
        read = list_archived if args.archived else list_messages
        value = read(args.data_root, **common, limit=args.limit)
    if args.inbox_command == "unread":
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return 0
    payload = (
        {"status": "ok", "archive": value, "provider_execution": False}
        if args.inbox_command == "archive"
        else {"status": "ok", "messages": value, "provider_execution": False}
    )
    if args.inbox_command == "list":
        warnings = retention_warnings(args.data_root, **common)
        if warnings:
            payload["retention_warnings"] = warnings
        try:
            from .controller_wake import unacknowledged_job_ends

            job_ends = unacknowledged_job_ends(args.data_root, args.project_id)
        except (OSError, ValueError):
            job_ends = []
        if job_ends:
            payload["unacknowledged_job_ends"] = job_ends
            payload["unacknowledged_job_ends_count"] = len(job_ends)
    if args.inbox_command == "send":
        payload["message_id"] = value["message_id"]
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _record_parser(parent: Any, kind: str) -> None:
    add = parent.add_parser(
        "add",
        help="preview a source-bound typed planning record; --apply commits through State MCP",
    )
    add.add_argument("--root", default=".")
    add.add_argument("--source-file", required=True)
    add.add_argument("--actor-ref", default="local-user")
    add.add_argument("--expected-revision", type=int)
    add.add_argument("--apply", action="store_true")
    add.add_argument(
        "--refresh-source",
        action="store_true",
        help="include canonical source rebind in the same State event; requires active owner when claimed",
    )
    if kind == "work":
        add.add_argument("--work-id", required=True)
        add.add_argument("--title", required=True)
        add.add_argument(
            "--kind", choices=("campaign", "goal", "work", "experiment"), default="work"
        )
        add.add_argument("--parent-work-id")
        add.add_argument("--dependency", action="append")
        add.add_argument(
            "--scope",
            action="append",
            help="capability name; does not grant effect authority",
        )
    else:
        add.add_argument(f"--{kind}-id", required=True)
        add.add_argument("--statement", required=True)
        add.add_argument(
            "--work-id",
            required=True,
            **({"action": "append"} if kind == "constraint" else {}),
        )
        if kind == "decision":
            add.add_argument(
                "--record-status", choices=("proposed", "accepted"), default="proposed"
            )
    add.set_defaults(handler=_state_add_record, record_kind=kind)


class _PrunedFallback(Exception):
    """A pruned parse cannot answer; the full parser must produce the result."""


class _Sink:
    """Absorbs parser-building calls for commands the current argv cannot reach."""

    def __getattr__(self, name):
        return self

    def __call__(self, *args, **kwargs):
        return self

    def __iter__(self):
        return iter(())

    def __getitem__(self, key):
        return self

    @property
    def _actions(self):
        return [_SinkSubparsers(option_strings=[], prog="", parser_class=_Sink)]


class _SinkSubparsers(argparse._SubParsersAction):
    def add_parser(self, name, **kwargs):
        return _Sink()


class _Choices(dict):
    def __missing__(self, key):
        return _Sink()


class _PrunedCommands:
    """Registers only subcommands named in argv; every other branch is a sink."""

    def __init__(self, action, wanted):
        self._action = action
        self._wanted = wanted

    def add_parser(self, name, **kwargs):
        if {name, *kwargs.get("aliases", ())} & self._wanted:
            return self._action.add_parser(name, **kwargs)
        return _Sink()

    @property
    def choices(self):
        return _Choices(self._action.choices)

    def __getattr__(self, name):
        return getattr(self._action, name)


class _PrunedParser(argparse.ArgumentParser):
    _wanted: frozenset = frozenset()

    def add_subparsers(self, **kwargs):
        return _PrunedCommands(super().add_subparsers(**kwargs), self._wanted)

    def error(self, message):
        raise _PrunedFallback(message)


def _pruned_parser_class(words):
    # `task <leaf>` aliases are copied from `collaboration task`, and the
    # Gitea hooks amend these leaves, so they are always built.
    wanted = {*words, "add", "update", "claim", "list", "memory", "goal"}
    if "task" in wanted:
        wanted.add("collaboration")
    return type("_Pruned", (_PrunedParser,), {"_wanted": frozenset(wanted)})


def _parse_args(words):
    """Parse with only the subcommand branches that argv names, else the full parser.

    Building every branch costs tens of milliseconds per invocation. Anything the
    pruned parser cannot answer (help, version, errors, unexpected structure) is
    reparsed by the full parser so its output is unchanged.
    """
    try:
        if not any(w.startswith(("-h", "--h", "-v", "--v")) for w in words):
            return build_parser(parser_class=_pruned_parser_class(words)).parse_args(words)
    except Exception:
        pass
    return build_parser().parse_args(words)


def build_branch_parser(words):
    """The parser with only the named command branches built, else the full one.

    An MCP tool handler maps parameter names to the flags of one branch;
    building every branch of the CLI for that costs tens of milliseconds per
    tool call. The full parser answers whenever the pruned one cannot be built.
    """
    try:
        return build_parser(parser_class=_pruned_parser_class(tuple(words)))
    except Exception:
        return build_parser()


class _SafeParser(argparse.ArgumentParser):
    def error(self, message):
        message = re.sub(r"(--[\w-]+=)\S+", r"\1[redacted]", message)
        message = re.sub(r"(--(?:controller-)?token(?:=|\s+))\S+", r"\1[redacted]", message)
        super().error(message)


def build_parser(parser_class=_SafeParser) -> argparse.ArgumentParser:
    parser = parser_class(prog="continuity")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument(
        "--remote", help="SSH alias for an explicit remote collaboration CLI call"
    )
    parser.add_argument(
        "--remote-root", help="Registered absolute root on the state host"
    )
    parser.add_argument("--remote-endpoint", default="continuity-remote-cli")
    parser.add_argument("--remote-timeout", type=float, default=30)
    commands = parser.add_subparsers(dest="command", required=True)
    from .reference_library import register_cli

    register_cli(commands)
    from .remote_hook import register_cli as register_bridge_cli

    register_bridge_cli(commands)
    from .rules_delivery import register_cli as register_rules_cli

    register_rules_cli(commands)
    from .commit_identity import register_cli as register_identity_cli

    register_identity_cli(commands)
    from .worktree_setup import register_cli as register_worktree_cli

    register_worktree_cli(commands)
    check = commands.add_parser(
        "check", help="run policy-registered checks and print diagnostics"
    )
    check.add_argument("--root", default=".")
    check.add_argument("--data-root", default=None)
    check.add_argument("--project-id", default=None)
    check.add_argument("--task", default=None)
    scope = check.add_mutually_exclusive_group()
    scope.add_argument("--changed-only", dest="all_checks", action="store_false")
    scope.add_argument("--all", dest="all_checks", action="store_true")
    check.set_defaults(all_checks=False, format="text", handler=_check_run)
    check.add_argument("--format", choices=("text", "json"), default="text")
    check_commands = check.add_subparsers(dest="check_command")
    stats = check_commands.add_parser("stats", help="aggregate task.diagnostics events")
    stats.add_argument("--data-root", default=None)
    stats.add_argument("--project-id", required=True)
    stats.add_argument("--since", default="30d")
    stats.add_argument("--format", choices=("text", "json"), default="text")
    stats.set_defaults(handler=_check_stats)
    from .worker_dispatch import register_cli as register_worker_cli

    register_worker_cli(commands)
    from .subscription_quota import register_cli as register_quota_cli

    register_quota_cli(commands)
    from .account_pool import register_cli as register_account_cli

    register_account_cli(commands)
    from .agy_probe import register_cli as register_agy_cli

    register_agy_cli(commands)
    from .persistent_storage import register_cli as register_storage_cli

    register_storage_cli(commands)
    from .task_shortcuts import register_cli as register_task_shortcuts

    register_task_shortcuts(commands)
    from .diff_hygiene import register_cli as register_diff_hygiene_cli

    register_diff_hygiene_cli(commands)
    parser.add_argument(
        "--root",
        dest="global_root",
        help="project root (also accepted on project subcommands)",
    )
    init = commands.add_parser("init", help="initialize a local project profile")
    init.add_argument("--root", default=".")
    init.add_argument("--project-id", required=True)
    init.add_argument("--display-name")
    init.set_defaults(handler=_init)
    verify = commands.add_parser("verify", help="verify the local project profile")
    verify.add_argument("--root", default=".")
    verify.set_defaults(handler=_verify)
    doctor = commands.add_parser("doctor", help="check local runtime prerequisites")
    doctor.add_argument("--root", default=".")
    doctor.add_argument("--codex-home", default=None)
    doctor.add_argument("--agy", action="store_true", help="Check Antigravity plugin, hooks and MCP")
    doctor.add_argument("--agy-executable", default="agy")
    doctor.set_defaults(handler=_doctor)
    self_update = commands.add_parser(
        "self-update", help="upgrade this install to the latest release (explicit only)"
    )
    self_update.add_argument("--force", action="store_true", help="upgrade even while workers run on this host")
    self_update.add_argument("--dry-run", action="store_true", help="print the upgrade command without running it")
    self_update.set_defaults(handler=_self_update)
    state = commands.add_parser("state", help="read local authoritative state")
    state_commands = state.add_subparsers(dest="state_command", required=True)
    show = state_commands.add_parser("show", help="show the current typed snapshot")
    show.add_argument("--root", default=".")
    show.set_defaults(handler=_state_show)
    status = commands.add_parser("status", help="render current status projections")
    status.add_argument("--root", default=".")
    status.set_defaults(handler=_status_render)
    status_commands = status.add_subparsers(dest="status_command")
    status_render = status_commands.add_parser(
        "render", help="render current bilingual STATUS"
    )
    status_render.add_argument("--root", default=".")
    status_render.set_defaults(handler=_status_render)
    context = commands.add_parser(
        "context", help="query bounded current repository evidence"
    )
    context_commands = context.add_subparsers(dest="context_command", required=True)
    context_search = context_commands.add_parser(
        "search", help="search tracked current-worktree text within an output budget"
    )
    context_search.add_argument("--root", default=".")
    context_search.add_argument("--query", required=True)
    context_search.add_argument(
        "--max-results",
        type=int,
        default=None,
        help="Automatic bounded default; explicit values are preserved",
    )
    context_search.add_argument(
        "--max-output-bytes",
        type=int,
        default=None,
        help="Automatic brief budget; negative local retrieval estimates reduce it",
    )
    context_search.add_argument("--path-prefix", default=None)
    context_search.add_argument("--extension", action="append")
    context_search.add_argument("--format", choices=("json", "brief"), default="brief")
    context_search.add_argument("--data-root")
    context_search.set_defaults(handler=_context_search)
    context_index = context_commands.add_parser(
        "index", help="incrementally index tracked code symbols into user-local cache"
    )
    context_index.add_argument("--root", default=".")
    context_index.add_argument("--cache-path", default=None)
    context_index.add_argument("--max-files", type=int, default=50_000)
    context_index.add_argument("--data-root")
    context_index.set_defaults(handler=_context_index)
    context_lookup = context_commands.add_parser(
        "lookup",
        help="return bounded symbol and path references from the local code index",
    )
    context_lookup.add_argument("--root", default=".")
    context_lookup.add_argument("--cache-path", default=None)
    context_lookup.add_argument("--query", required=True)
    context_lookup.add_argument(
        "--max-results",
        type=int,
        default=None,
        help="Automatic bounded default; explicit values are preserved",
    )
    context_lookup.add_argument(
        "--max-output-bytes",
        type=int,
        default=None,
        help="Automatic brief budget; negative local retrieval estimates reduce it",
    )
    context_lookup.add_argument("--format", choices=("json", "brief"), default="brief")
    context_lookup.add_argument("--data-root")
    context_lookup.add_argument("--path-prefix")
    context_lookup.add_argument("--extension", action="append")
    context_lookup.set_defaults(handler=_context_lookup)
    context_dependents = context_commands.add_parser(
        "dependents", help="find reverse source/build references"
    )
    context_dependents.add_argument("--root", default=".")
    context_dependents.add_argument("--query", required=True)
    context_dependents.add_argument("--max-results", type=int, default=None)
    context_dependents.add_argument(
        "--format", choices=("brief", "json"), default="brief"
    )
    context_dependents.add_argument("--max-output-bytes", type=int, default=None)
    context_dependents.add_argument("--data-root")
    context_dependents.set_defaults(handler=_context_dependents)
    for leaf in context_commands.choices.values():
        leaf.add_argument("--project-id")
    attach = commands.add_parser("attach", help="attach existing governance documents")
    attach_commands = attach.add_subparsers(dest="attach_command", required=True)
    plan = attach_commands.add_parser("plan", help="create a candidate import proposal")
    plan.add_argument("--root", default=".")
    plan.add_argument("--master", required=True)
    plan.add_argument("--status", required=True)
    plan.add_argument("--work-id", required=True)
    plan.add_argument("--work-title", required=True)
    plan.add_argument("--owner-ref", required=True)
    plan.add_argument("--scope", action="append", required=True)
    plan.set_defaults(handler=_attach_plan)
    refresh = attach_commands.add_parser(
        "refresh", help="rebind a proposal to current governance sources"
    )
    refresh.add_argument("--root", default=".")
    refresh.add_argument("--proposal", default=".continuity/attach-proposal.json")
    refresh.set_defaults(handler=_attach_refresh)
    approve = attach_commands.add_parser(
        "approve", help="approve and activate a proposal"
    )
    approve.add_argument("--root", default=".")
    approve.add_argument("--proposal", default=".continuity/attach-proposal.json")
    approve.add_argument("--actor-ref", required=True)
    approve.add_argument("--claim-id", required=True)
    approve.set_defaults(handler=_attach_approve)
    resume = commands.add_parser(
        "resume", help="compose the current bounded resume packet"
    )
    resume.add_argument("--root", default=".")
    resume.add_argument("--interaction-cursor", default=None)
    resume.add_argument("--skill-lock", default=None)
    resume.add_argument(
        "task_id",
        nargs="?",
        help="Optional collaboration task to resume; without it this remains the State recovery command",
    )
    resume.add_argument("continuation_text", nargs="?")
    for flag in ("data-root", "project-id", "model", "assignee"):
        resume.add_argument("--" + flag)
    resume.add_argument(
        "--effort",
        help="Provider effort forwarded unchanged; omit to retain recorded effort",
    )
    resume.add_argument(
        "--timeout-seconds", type=float, help="Override recorded total attempt budget"
    )
    resume.add_argument(
        "--idle-timeout-seconds", type=float, help="Override recorded no-output budget"
    )
    resume.add_argument("--controller")
    add_controller_token(resume)
    resume.add_argument("--resume-job")
    resume.add_argument(
        "--force",
        action="store_true",
        help="Resume although the last two attempts produced no commits or new evidence; requires --force-reason",
    )
    resume.add_argument(
        "--force-reason",
        help="Why a forced resume is expected to differ; recorded in the change feed",
    )
    resume.add_argument("--retry", type=int, default=0)
    resume.add_argument("--dry-run", action="store_true")
    resume.add_argument("--background", action="store_true")
    resume.set_defaults(handler=_resume)
    inspect = commands.add_parser(
        "inspect", help="read the bounded packet without binding or writing projections"
    )
    inspect.add_argument("--root", default=".")
    inspect.set_defaults(handler=_inspect)
    autorun = commands.add_parser(
        "autorun", help="continue the current Work from a verified checkpoint"
    )
    autorun.add_argument("--root", default=".")
    autorun.add_argument("--session-id", default="local-cli")
    autorun.add_argument("--actor-ref", default=None)
    autorun.add_argument("--claim-id", default=None)
    autorun.add_argument("--heartbeat-window-ms", type=int, default=120_000)
    autorun.add_argument("--max-attempts", type=int, default=3)
    autorun.set_defaults(handler=_autorun)
    checkpoint = commands.add_parser(
        "checkpoint", help="create or verify an immutable local checkpoint"
    )
    checkpoint_commands = checkpoint.add_subparsers(
        dest="checkpoint_command", required=True
    )
    checkpoint_create = checkpoint_commands.add_parser(
        "create", help="publish the current State as immutable artifacts"
    )
    checkpoint_create.add_argument("--root", default=".")
    checkpoint_create.set_defaults(handler=_checkpoint_create)
    checkpoint_verify = checkpoint_commands.add_parser(
        "verify", help="verify the latest checkpoint against current authority"
    )
    checkpoint_verify.add_argument("--root", default=".")
    checkpoint_verify.set_defaults(handler=_checkpoint_verify)
    workspace = commands.add_parser(
        "workspace",
        help="register external delivery workspaces",
    )
    workspace_commands = workspace.add_subparsers(
        dest="workspace_command",
        required=True,
    )
    workspace_register = workspace_commands.add_parser(
        "register",
        help="bind one external Git repository to this governance project",
    )
    workspace_register.add_argument("--root", default=".")
    workspace_register.add_argument("--workspace-id", required=True)
    workspace_register.add_argument("--workspace-root", required=True)
    workspace_register.add_argument("--allow-effect", action="append", required=True)
    workspace_register.set_defaults(handler=_workspace_register)
    work = commands.add_parser("work", help="transition claimed Work")
    work_commands = work.add_subparsers(dest="work_command", required=True)
    _record_parser(work_commands, "work")
    for record_kind in ("decision", "constraint"):
        record = commands.add_parser(
            record_kind, help="record explicit source-bound planning metadata"
        )
        _record_parser(
            record.add_subparsers(dest=f"{record_kind}_command", required=True),
            record_kind,
        )
    work_complete = work_commands.add_parser(
        "complete", help="atomically complete Work and release its claim"
    )
    work_complete.add_argument("--root", default=".")
    work_complete.add_argument("--work-id", required=True)
    work_complete.add_argument("--claim-id", required=True)
    work_complete.add_argument("--actor-ref", required=True)
    work_complete.add_argument("--evidence-file", action="append", required=True)
    work_complete.set_defaults(handler=_work_complete)
    work_transition = work_commands.add_parser(
        "transition",
        help="atomically complete a dependency and claim its declared return point",
    )
    work_transition.add_argument("--root", default=".")
    work_transition.add_argument("--work-id", required=True)
    work_transition.add_argument("--claim-id", required=True)
    work_transition.add_argument("--actor-ref", required=True)
    work_transition.add_argument("--return-work-id", required=True)
    work_transition.add_argument("--successor-claim-id", required=True)
    work_transition.add_argument("--successor-scope", action="append", required=True)
    work_transition.add_argument("--resolved-blocker-id", required=True)
    work_transition.add_argument("--remaining-blocker-id", default=None)
    work_transition.add_argument("--remaining-blocker-reason", default=None)
    work_transition.add_argument("--workspace-root", required=True)
    work_transition.add_argument("--expected-head", required=True)
    work_transition.add_argument("--expected-ref", default=None)
    work_transition.add_argument("--evidence-file", action="append", required=True)
    work_transition.set_defaults(handler=_work_transition)
    work_suspend_dependency = work_commands.add_parser(
        "suspend-dependency",
        help="suspend incomplete Work and activate a checkpoint-bound prerequisite",
    )
    work_suspend_dependency.add_argument("--root", default=".")
    work_suspend_dependency.add_argument("--work-id", required=True)
    work_suspend_dependency.add_argument("--claim-id", required=True)
    work_suspend_dependency.add_argument("--actor-ref", required=True)
    work_suspend_dependency.add_argument("--dependency-work-id", required=True)
    work_suspend_dependency.add_argument("--dependency-work-title", required=True)
    work_suspend_dependency.add_argument(
        "--dependency-scope", action="append", required=True
    )
    work_suspend_dependency.add_argument("--reason", required=True)
    work_suspend_dependency.set_defaults(handler=_work_suspend_dependency)
    work_activate = work_commands.add_parser(
        "activate", help="add and claim the next source-bound Work"
    )
    work_activate.add_argument("--root", default=".")
    work_activate.add_argument("--work-id", required=True)
    work_activate.add_argument("--work-title", required=True)
    work_activate.add_argument("--owner-ref", required=True)
    work_activate.add_argument("--claim-id", required=True)
    work_activate.add_argument("--scope", action="append", required=True)
    work_activate.add_argument(
        "--execution-class", choices=("standard", "delivery"), default="standard"
    )
    work_activate.add_argument("--source-ref", default=None)
    work_activate.add_argument("--predecessor-work-id", default=None)
    work_activate.add_argument("--implementation-evidence-id", action="append")
    work_activate.add_argument("--workspace-id", default=None)
    work_activate.add_argument("--workspace-root", default=None)
    work_activate.add_argument("--expected-head", default=None)
    work_activate.add_argument("--expected-ref", default=None)
    work_activate.add_argument("--allow-effect", action="append")
    work_activate.set_defaults(handler=_work_activate_atomic)
    work_recover = work_commands.add_parser(
        "recover", help="heartbeat or reclaim a local legacy claim"
    )
    work_recover.add_argument("action", choices=("heartbeat", "reclaim"))
    work_recover.add_argument("--root", default=".")
    work_recover.add_argument("--claim-id", required=True)
    work_recover.add_argument("--actor-ref", required=True)
    work_recover.add_argument("--new-claim-id", default=None)
    work_recover.add_argument("--lease-ttl-ms", type=int, default=8 * 60 * 60 * 1000)
    work_recover.set_defaults(handler=_work_recover)
    export = commands.add_parser("export", help="export local-embedded State")
    export.add_argument("--root", default=".")
    export.add_argument("--output", required=True)
    export.set_defaults(handler=_export_state)
    import_command = commands.add_parser(
        "import", help="import a verified local-embedded State bundle"
    )
    import_command.add_argument("--root", default=".")
    import_command.add_argument("--bundle", required=True)
    import_command.add_argument("--replace", action="store_true")
    import_command.set_defaults(handler=_import_state)
    rollback = commands.add_parser(
        "rollback", help="swap to the previous verified local State bundle"
    )
    rollback.add_argument("--root", default=".")
    rollback.set_defaults(handler=_rollback_state)
    observe = commands.add_parser(
        "observe", help="inspect lightweight local observations"
    )
    observe_commands = observe.add_subparsers(dest="observe_command", required=True)
    from .provider_usage import register_cli as register_usage_cli

    register_usage_cli(observe_commands)
    from .adoption import register_cli as register_adoption_cli

    register_adoption_cli(observe_commands)
    observe_report = observe_commands.add_parser(
        "report", help="build a bounded offline tuning report"
    )
    observe_report.add_argument("--root", default=".")
    observe_report.add_argument("--data-root", default=None)
    observe_report.add_argument("--project-id", default=None)
    observe_report.add_argument("--session-limit", type=int, default=20)
    observe_report.set_defaults(handler=_observe_report)
    collaboration = commands.add_parser(
        "collaboration",
        help="manage generic project and task collaboration metadata",
    )
    collaboration_commands = collaboration.add_subparsers(
        dest="collaboration_command", required=True
    )
    from .collaboration_workflow import register_cli as register_workflow_cli

    register_workflow_cli(collaboration_commands)
    from .project_context import register_cli as register_context_cli

    register_context_cli(commands, collaboration_commands)
    from .controller_lease import register_cli as register_controller_cli

    register_controller_cli(commands)
    from .batch_projection import register_cli as register_batch_projection

    register_batch_projection(collaboration_commands)
    from .execution_outbox import command as replay_outbox

    outbox_parser = collaboration_commands.add_parser(
        "outbox-replay", help="Replay local execution facts after registry I/O recovers"
    )
    outbox_parser.add_argument("--root", default=".")
    outbox_parser.add_argument("--project-id")
    outbox_parser.add_argument("--data-root")
    outbox_parser.set_defaults(handler=replay_outbox)
    from .event_repair import command as repair_events

    repair_parser = collaboration_commands.add_parser(
        "repair-events",
        help="Inspect legacy duplicate cursors; --apply retains an exact backup and requires consumer cursor reset",
    )
    repair_parser.add_argument("--root", default=".")
    repair_parser.add_argument("--project-id")
    repair_parser.add_argument("--data-root")
    repair_parser.add_argument("--apply", action="store_true")
    repair_parser.set_defaults(handler=repair_events)
    collaboration_register = collaboration_commands.add_parser(
        "register", help="register a project and its repository roots"
    )
    collaboration_register.add_argument("--data-root", default=None)
    collaboration_register.add_argument("--project-id", required=True)
    collaboration_register.add_argument("--control-root", required=True)
    collaboration_register.add_argument("--repository-root", action="append")
    collaboration_register.set_defaults(handler=_collaboration_register)
    collaboration_list = collaboration_commands.add_parser(
        "list", help="list registered collaboration projects"
    )
    collaboration_list.add_argument("--data-root", default=None)
    collaboration_list.set_defaults(handler=_collaboration_list)
    collaboration_resolve = collaboration_commands.add_parser(
        "resolve", help="resolve a registered control or repository root"
    )
    collaboration_resolve.add_argument("--root", default=".")
    collaboration_resolve.add_argument("--data-root", default=None)
    collaboration_resolve.set_defaults(handler=_collaboration_resolve)
    collaboration_packet = collaboration_commands.add_parser(
        "packet", help="read one bounded task and vocabulary packet"
    )
    collaboration_packet.add_argument("--data-root", default=None)
    collaboration_packet.add_argument("--project-id", required=True)
    collaboration_packet.add_argument("--query", default="")
    collaboration_packet.add_argument("--assignee", default=None)
    collaboration_packet.add_argument("--max-entities", type=int, default=3)
    collaboration_packet.add_argument("--strict", action="store_true")
    collaboration_packet.set_defaults(handler=_collaboration_packet)
    goal = commands.add_parser("goal", help="manage the structured project goal and milestones")
    goal_commands = goal.add_subparsers(dest="goal_action", required=True)
    goal_show = goal_commands.add_parser("show", help="show the project goal")
    goal_show.add_argument("--data-root", default=None)
    goal_show.add_argument("--project-id", required=True)
    goal_show.add_argument("--format", choices=("brief", "json"), default="json")
    goal_show.set_defaults(handler=_goal_command)
    goal_set = goal_commands.add_parser("set", help="set the project goal")
    goal_set.add_argument("--data-root", default=None)
    goal_set.add_argument("--project-id", required=True)
    goal_set.add_argument("--title", required=True)
    goal_set.add_argument("--description", default="")
    goal_set.add_argument("--success-criterion", action="append")
    goal_set.add_argument("--status", choices=("active", "achieved", "dropped"), default="active")
    goal_set.add_argument("--actor", default=None)
    add_controller_token(goal_set)
    goal_set.add_argument("--expected-revision", type=int, default=None)
    goal_set.add_argument("--format", choices=("brief", "json"), default="json")
    goal_set.set_defaults(handler=_goal_command)
    goal_progress = goal_commands.add_parser("progress", help="calculate milestone progress from task cards")
    goal_progress.add_argument("--data-root", default=None)
    goal_progress.add_argument("--project-id", required=True)
    goal_progress.add_argument("--format", choices=("brief", "json"), default="brief")
    goal_progress.set_defaults(handler=_goal_command)
    goal_milestone = goal_commands.add_parser("milestone", help="manage a milestone")
    milestone_commands = goal_milestone.add_subparsers(dest="milestone_action", required=True)
    milestone_add = milestone_commands.add_parser("add", help="add a milestone")
    milestone_add.add_argument("--data-root", default=None)
    milestone_add.add_argument("--project-id", required=True)
    milestone_add.add_argument("--milestone-id", required=True)
    milestone_add.add_argument("--title", required=True)
    milestone_add.add_argument("--description", default="")
    milestone_add.add_argument("--order", type=int, default=None)
    milestone_add.add_argument("--status", choices=("planned", "active", "done", "dropped"), default="planned")
    milestone_add.add_argument("--target-date", default=None)
    milestone_add.add_argument("--actor", default=None)
    add_controller_token(milestone_add)
    milestone_add.add_argument("--expected-revision", type=int, default=None)
    milestone_add.add_argument("--format", choices=("brief", "json"), default="json")
    milestone_add.set_defaults(handler=_goal_command, goal_action="milestone-add")
    milestone_update = milestone_commands.add_parser("update", help="update a milestone")
    milestone_update.add_argument("--data-root", default=None)
    milestone_update.add_argument("--project-id", required=True)
    milestone_update.add_argument("--milestone-id", required=True)
    milestone_update.add_argument("--title", default=None)
    milestone_update.add_argument("--description", default=None)
    milestone_update.add_argument("--order", type=int, default=None)
    milestone_update.add_argument("--status", choices=("planned", "active", "done", "dropped"), default=None)
    milestone_update.add_argument("--target-date", default=None)
    milestone_update.add_argument("--actor", default=None)
    add_controller_token(milestone_update)
    milestone_update.add_argument("--expected-revision", type=int, default=None)
    milestone_update.add_argument("--format", choices=("brief", "json"), default="json")
    milestone_update.set_defaults(handler=_goal_command, goal_action="milestone-update")
    goal_import = goal_commands.add_parser("import-master", help="preview or import goals from MASTER.md")
    goal_import.add_argument("--data-root", default=None)
    goal_import.add_argument("--project-id", default=None)
    goal_import.add_argument("--file", required=True)
    import_mode = goal_import.add_mutually_exclusive_group(required=True)
    import_mode.add_argument("--dry-run", action="store_true")
    import_mode.add_argument("--apply", action="store_true")
    goal_import.add_argument("--actor", default=None)
    add_controller_token(goal_import)
    goal_import.add_argument("--expected-revision", type=int, default=None)
    goal_import.add_argument("--format", choices=("brief", "json"), default="json")
    goal_import.set_defaults(handler=_goal_command)
    collaboration_task = collaboration_commands.add_parser(
        "task", help="manage bounded task cards"
    )
    collaboration_task_commands = collaboration_task.add_subparsers(
        dest="collaboration_task_command", required=True
    )
    collaboration_task_add = collaboration_task_commands.add_parser(
        "add", help="add a task card without granting execution authority"
    )
    collaboration_task_add.add_argument("--data-root", default=None)
    collaboration_task_add.add_argument("--project-id", required=True)
    collaboration_task_add.add_argument("--task-id", required=True)
    collaboration_task_add.add_argument("--lane-id", required=True)
    collaboration_task_add.add_argument(
        "--mode",
        choices=(
            "scout",
            "review",
            "patch",
            "integration",
            "cleanup",
            "infra",
            "decision",
        ),
        required=True,
    )
    collaboration_task_add.add_argument(
        "--priority", choices=("p0", "p1", "p2"), required=True
    )
    collaboration_task_add.add_argument("--title", required=True)
    collaboration_task_add.add_argument("--objective", required=True)
    collaboration_task_add.add_argument("--next-action", required=True)
    collaboration_task_add.add_argument(
        "--exit-criterion", action="append", required=True
    )
    collaboration_task_add.add_argument("--worktree", default=None)
    collaboration_task_add.add_argument("--allowed-file", action="append")
    collaboration_task_add.add_argument(
        "--dependency",
        action="append",
        help="Stable task ID that must be completed, merged or superseded before this card may become active",
    )
    collaboration_task_add.add_argument("--preauthorized-effect", action="append")
    collaboration_task_add.add_argument("--queued-effect", action="append")
    collaboration_task_add.add_argument("--assignee", default=None)
    collaboration_task_add.add_argument(
        "--milestone", default=None, help="Milestone ID to attach, or none to clear"
    )
    collaboration_task_add.add_argument(
        "--domain", action="append", help="Rule context domain; repeatable"
    )
    collaboration_task_add.add_argument(
        "--actor",
        help="Stable creator identity; defaults to CONTINUITY_ASSIGNEE, not the target assignee",
    )
    collaboration_task_add.add_argument("--branch", default=None)
    collaboration_task_add.add_argument("--commit", default=None)
    collaboration_task_add.add_argument("--verification", default=None)
    collaboration_task_add.add_argument("--landed-commit", default=None)
    collaboration_task_add.add_argument("--released-in", default=None)
    collaboration_task_add.add_argument(
        "--body", help="Bounded instructions used by executor prompt assembly"
    )
    collaboration_task_add.add_argument(
        "--report-policy",
        choices=("silent_until_stage_complete", "on_blocker", "on_decision", "verbose"),
        default="silent_until_stage_complete",
    )
    collaboration_task_add.set_defaults(handler=_collaboration_task_add)
    collaboration_task_update = collaboration_task_commands.add_parser(
        "update", help="update task progress; acceptance remains a review action"
    )
    collaboration_task_update.add_argument("--data-root", default=None)
    collaboration_task_update.add_argument("--project-id", required=True)
    collaboration_task_update.add_argument("--task-id")
    collaboration_task_update.add_argument(
        "--batch",
        help=(
            "with --task-id: the card's batch label, shared by cards dispatched "
            "for one goal; without --task-id: UTF-8 JSON file with 1..50 "
            "updates, or - for stdin"
        ),
    )
    collaboration_task_update.add_argument(
        "--status",
        choices=(
            "queued",
            "active",
            "blocked",
            "ready-for-review",
            "rejected",
            "superseded",
            "dispatched",
            "completed",
            "merged",
        ),
        required=False,
        help="Omit to preserve the current task status atomically",
    )
    collaboration_task_update.add_argument("--next-action", default=None)
    collaboration_task_update.add_argument("--blocked-reason", default=None)
    collaboration_task_update.add_argument("--result", default=None)
    collaboration_task_update.add_argument("--assignee", default=None)
    collaboration_task_update.add_argument(
        "--milestone", default=None, help="Milestone ID to attach, or none to clear"
    )
    collaboration_task_update.add_argument(
        "--domain", action="append", help="Rule context domain; repeatable"
    )
    add_controller_token(collaboration_task_update)
    collaboration_task_update.add_argument(
        "--unassign",
        action="store_true",
        help="Explicitly clear the assignee; changing status to queued preserves it",
    )
    collaboration_task_update.add_argument(
        "--actor",
        help="Stable caller identity for reassignment, distinct from --assignee; defaults to CONTINUITY_ASSIGNEE",
    )
    collaboration_task_update.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and show the resulting card without writing it",
    )
    collaboration_task_update.add_argument("--branch", default=None)
    collaboration_task_update.add_argument("--commit", default=None)
    collaboration_task_update.add_argument(
        "--clear-commit",
        action="store_true",
        help="Clear the card's recorded commit so a stale card can start fresh; recorded as an event",
    )
    collaboration_task_update.add_argument("--verification", default=None)
    collaboration_task_update.add_argument("--landed-commit", default=None)
    collaboration_task_update.add_argument("--released-in", default=None)
    collaboration_task_update.add_argument(
        "--worktree",
        default=None,
        help="update planned checkout path; does not create a worktree",
    )
    collaboration_task_update.add_argument(
        "--allowed-file", action="append", help="replace planned file scope"
    )
    collaboration_task_update.add_argument(
        "--dependency",
        action="append",
        help="Replace dependency task IDs; omit to preserve them",
    )
    collaboration_task_update.add_argument(
        "--clear-dependencies",
        action="store_true",
        help="Explicitly remove every dependency from this card",
    )
    collaboration_task_update.add_argument(
        "--report-file", help="Attach a UTF-8 report, max 64 KiB, stored outside Git"
    )
    collaboration_task_update.add_argument(
        "--verification-json",
        help="Commit-bound {commit,actor,checks:[{name,command,result,status,required}],unverified:[]}",
    )
    collaboration_task_update.add_argument(
        "--body", help="Bounded task instructions used by prompt assembly"
    )
    collaboration_task_update.add_argument(
        "--force",
        action="store_true",
        help="Override local planning conflicts with an audit reason; grants no external-operation authority",
    )
    collaboration_task_update.add_argument(
        "--force-reason", "--reason", help="Required justification for --force"
    )
    collaboration_task_update.add_argument(
        "--accept-check-changes",
        metavar="REASON",
        help="Controller: accept that this work changed guarded checks (tests, CI, agent rules), with the reason",
    )
    collaboration_task_update.add_argument(
        "--unverified-reason",
        metavar="REASON",
        help="Controller: complete although the verification gate (enforce) has gaps, recording why",
    )
    collaboration_task_update.set_defaults(handler=_collaboration_task_update)
    for task_parser in (collaboration_task_add, collaboration_task_update):
        task_parser.add_argument("--body-file")
        task_parser.add_argument("--expected-body-sha256")
        task_parser.add_argument(
            "--min-tier",
            choices=("strong", "standard", "light"),
            help="Refuse workers below this adapter tier (set with worker configure --tier)",
        )
        task_parser.add_argument(
            "--only-family",
            action="append",
            help="Allow only these model families (gpt, glm, gemini, claude, deepseek, grok, other); repeatable. Cards in the ui domain default to gemini and claude",
        )
        task_parser.add_argument(
            "--deny-model",
            action="append",
            help="Refuse this adapter/model for the card; repeatable",
        )
        from .runtime_env import REQUIREMENTS as RUNTIME_REQUIREMENTS

        task_parser.add_argument(
            "--requires",
            action="append",
            choices=tuple(RUNTIME_REQUIREMENTS),
            help=(
                "Runtime the worker needs; repeatable, replaces the card's list. "
                "normal-sched: not SCHED_IDLE (ananicy demotion); netns: can create a "
                "network namespace; cap-net-admin: holds CAP_NET_ADMIN. Dispatch warns when "
                "the launch does not meet them (--requires-policy reject refuses)"
            ),
        )
        task_parser.add_argument(
            "--worker-kill-guard",
            choices=("on", "off", "inherit"),
            help=(
                "Whether this card's workers may signal only their own processes (off keeps "
                "sudo and FUSE usable); inherit follows the project's --worker-kill-guard"
            ),
        )
        task_parser.add_argument(
            "--requires-policy",
            choices=("warn", "reject"),
            help=(
                "What dispatch does when a --requires is unmet for this card; default is "
                "the project's --worker-requirements-policy (warn)"
            ),
        )
    collaboration_task_update.add_argument(
        "--clear-model-constraints",
        action="store_true",
        help="Remove the card's --min-tier/--deny-model constraints",
    )
    collaboration_task_update.add_argument(
        "--clear-requires",
        action="store_true",
        help="Remove the card's --requires list and --requires-policy",
    )
    collaboration_task_close = collaboration_task_commands.add_parser(
        "close", help="close a card with a lifecycle reason"
    )
    collaboration_task_close.add_argument("--data-root", default=None)
    collaboration_task_close.add_argument("--project-id", required=True)
    collaboration_task_close.add_argument("--task-id", required=True)
    collaboration_task_close.add_argument(
        "--kind", choices=("stale", "duplicate", "wont-do", "obsolete"), required=True
    )
    collaboration_task_close.add_argument("--reason", required=True)
    collaboration_task_close.add_argument("--actor")
    add_controller_token(collaboration_task_close)
    collaboration_task_close.set_defaults(handler=_collaboration_task_close)
    collaboration_task_reopen = collaboration_task_commands.add_parser(
        "reopen", help="reopen a superseded or rejected card"
    )
    collaboration_task_reopen.add_argument("--data-root", default=None)
    collaboration_task_reopen.add_argument("--project-id", required=True)
    collaboration_task_reopen.add_argument("--task-id", required=True)
    collaboration_task_reopen.add_argument("--reason", required=True)
    collaboration_task_reopen.add_argument("--actor")
    add_controller_token(collaboration_task_reopen)
    collaboration_task_reopen.set_defaults(handler=_collaboration_task_reopen)
    collaboration_task_archive = collaboration_task_commands.add_parser(
        "archive", help="preview or archive ended cards"
    )
    collaboration_task_archive.add_argument("--data-root", default=None)
    collaboration_task_archive.add_argument("--project-id", required=True)
    collaboration_task_archive.add_argument("--task-id", action="append")
    collaboration_task_archive.add_argument("--ended-before")
    collaboration_task_archive.add_argument("--apply", action="store_true")
    collaboration_task_archive.add_argument("--actor")
    add_controller_token(collaboration_task_archive)
    collaboration_task_archive.set_defaults(handler=_collaboration_task_archive)
    collaboration_task_bulk_close = collaboration_task_commands.add_parser(
        "bulk-close", help="preview or close cards selected by filters"
    )
    collaboration_task_bulk_close.add_argument("--data-root", default=None)
    collaboration_task_bulk_close.add_argument("--project-id", required=True)
    collaboration_task_bulk_close.add_argument("--status")
    collaboration_task_bulk_close.add_argument("--assignee")
    collaboration_task_bulk_close.add_argument("--lane-id")
    collaboration_task_bulk_close.add_argument("--updated-before")
    collaboration_task_bulk_close.add_argument("--query")
    collaboration_task_bulk_close.add_argument(
        "--kind", choices=("stale", "duplicate", "wont-do", "obsolete"), required=True
    )
    collaboration_task_bulk_close.add_argument("--reason", required=True)
    collaboration_task_bulk_close.add_argument("--apply", action="store_true")
    collaboration_task_bulk_close.add_argument("--actor")
    add_controller_token(collaboration_task_bulk_close)
    collaboration_task_bulk_close.set_defaults(handler=_collaboration_task_bulk_close)
    collaboration_task_next = collaboration_task_commands.add_parser(
        "next", help="read one active or queued task card"
    )
    collaboration_task_next.add_argument("--data-root", default=None)
    collaboration_task_next.add_argument("--project-id", required=True)
    collaboration_task_next.add_argument("--assignee", default=None)
    collaboration_task_next.set_defaults(handler=_collaboration_task_next)
    collaboration_task_show = collaboration_task_commands.add_parser(
        "show", help="read one collaboration card"
    )
    collaboration_task_show.add_argument("--data-root", default=None)
    collaboration_task_show.add_argument("--project-id", required=True)
    collaboration_task_show.add_argument("--task-id", required=True)
    collaboration_task_show.add_argument(
        "--include-report",
        action="store_true",
        help="Expand stored report content within the output budget",
    )
    collaboration_task_show.add_argument(
        "--format", choices=("brief", "json"), default="json"
    )
    collaboration_task_show.add_argument("--max-output-bytes", type=int, default=65536)
    collaboration_task_show.set_defaults(handler=_collaboration_task_show)
    collaboration_task_claim = collaboration_task_commands.add_parser(
        "claim", help="claim one queued card"
    )
    collaboration_task_claim.add_argument("--data-root", default=None)
    collaboration_task_claim.add_argument("--project-id", required=True)
    collaboration_task_claim.add_argument("--task-id", required=True)
    collaboration_task_claim.add_argument("--assignee", required=True)
    collaboration_task_claim.add_argument("--worktree", default=None)
    collaboration_task_claim.set_defaults(handler=_collaboration_task_claim)
    collaboration_task_list = collaboration_task_commands.add_parser(
        "list", help="list task cards"
    )
    collaboration_task_list.add_argument("--data-root", default=None)
    collaboration_task_list.add_argument("--project-id", required=True)
    collaboration_task_list.add_argument("--status", choices=sorted(_TASK_STATUS))
    collaboration_task_list.add_argument("--assignee", default=None)
    collaboration_task_list.add_argument("--lane-id", default=None)
    collaboration_task_list.add_argument("--updated-after", default=None)
    collaboration_task_list.add_argument("--query", default=None)
    collaboration_task_list.add_argument(
        "--dependencies-ready",
        action="store_true",
        help="Only cards whose dependency cards are completed, merged or superseded",
    )
    collaboration_task_list.add_argument("--summary", action="store_true", default=True)
    collaboration_task_list.add_argument("--full", dest="summary", action="store_false")
    collaboration_task_list.add_argument("--max-results", type=int, default=None)
    collaboration_task_list.add_argument(
        "--cursor",
        help="Continue the immutable list snapshot with the same filters; snapshots expire after one hour",
    )
    collaboration_task_list.add_argument("--max-output-bytes", type=int, default=8192)
    collaboration_task_list.add_argument("--all", action="store_true")
    collaboration_task_list.add_argument(
        "--archived", action="store_true", help="read the compact archived-task index"
    )
    collaboration_task_list.add_argument(
        "--format", choices=("brief", "json"), default="json"
    )
    collaboration_task_list.add_argument(
        "--evidence-gaps",
        action="store_true",
        help="Only cards with recorded evidence gaps; use --all to include closed cards",
    )
    collaboration_task_list.set_defaults(handler=_collaboration_task_list)
    collaboration_changes = collaboration_commands.add_parser(
        "changes", help="read bounded collaboration changes since a cursor"
    )
    collaboration_changes.add_argument("--data-root", default=None)
    collaboration_changes.add_argument("--project-id", required=True)
    collaboration_changes.add_argument("--since", type=int, default=None)
    collaboration_changes.add_argument(
        "--consumer",
        help="Persisted project-scoped at-least-once consumer; reads replay until --ack",
    )
    collaboration_changes.add_argument(
        "--ack",
        type=int,
        help="Acknowledge a previously returned cursor, then read the next page",
    )
    collaboration_changes.add_argument(
        "--reset-consumer",
        action="store_true",
        help="Explicitly reset this consumer to --since; does not delete events",
    )
    collaboration_changes.add_argument("--max-results", type=int, default=50)
    collaboration_changes.add_argument("--max-output-bytes", type=int, default=4096)
    collaboration_changes.set_defaults(handler=_collaboration_changes)
    collaboration_wait = collaboration_commands.add_parser(
        "wait", help="wait quietly for matching collaboration events"
    )
    collaboration_wait.add_argument("--data-root", default=None)
    collaboration_wait.add_argument("--project-id")
    collaboration_wait.add_argument("--root", default=".")
    collaboration_wait.add_argument("--since", type=int, default=0)
    collaboration_wait.add_argument(
        "--event",
        action="append",
        default=None,
        help="Repeat for OR matching; omit for any event",
    )
    collaboration_wait.add_argument("--task-id", default=None)
    collaboration_wait.add_argument("--assignee", default=None)
    collaboration_wait.add_argument("--timeout-seconds", type=float, default=300)
    collaboration_wait.add_argument("--max-output-bytes", type=int, default=4096)
    collaboration_wait.set_defaults(handler=_collaboration_wait)
    collaboration_run = collaboration_commands.add_parser(
        "run", help="run one executor command with start/end ledger events"
    )
    collaboration_run.add_argument("--data-root", default=None)
    collaboration_run.add_argument("--project-id", required=True)
    collaboration_run.add_argument("--task-id", required=True)
    collaboration_run.add_argument("--assignee", required=True)
    collaboration_run.add_argument("--model")
    collaboration_run.add_argument("--timeout-seconds", type=float, default=86400)
    collaboration_run.add_argument("--idle-timeout-seconds", type=float, default=86400)
    collaboration_run.add_argument("--heartbeat-seconds", type=float, default=10)
    collaboration_run.add_argument("commandline", nargs=argparse.REMAINDER)
    collaboration_run.set_defaults(handler=_collaboration_run)
    for name, help_text in (
        ("rule-add", "add a project rule"),
        ("rule-list", "list project rules"),
        ("commitment-add", "record an unresolved commitment"),
        ("commitment-list", "list unresolved commitments"),
        ("commitment-close", "close a commitment"),
    ):
        leaf = collaboration_commands.add_parser(name, help=help_text)
        leaf.add_argument("--data-root", default=None)
        leaf.add_argument("--project-id", required=True)
        leaf.set_defaults(handler=_collaboration_context_command, context_command=name)
        if name == "rule-add":
            leaf.add_argument("--rule-id", required=True)
            leaf.add_argument("--text", required=True)
            leaf.add_argument("--audience", default="all")
            leaf.add_argument("--attachment-file")
            leaf.add_argument(
                "--scope", choices=("project", "global"), default="project"
            )
        elif name == "rule-list":
            leaf.add_argument("--audience", default="all")
        elif name == "commitment-add":
            leaf.add_argument("--commitment-id", required=True)
            leaf.add_argument("--text", required=True)
        elif name in {"commitment-close"}:
            leaf.add_argument("--commitment-id", required=True)
    collaboration_integrity = collaboration_commands.add_parser(
        "integrity-scan",
        help="run read-only test/check integrity scan on a task diff (WARN only)",
    )
    collaboration_integrity.add_argument("--data-root", default=None)
    collaboration_integrity.add_argument("--project-id", required=True)
    collaboration_integrity.add_argument("--task-id", required=True)
    collaboration_integrity.add_argument("--base", default=None)
    collaboration_integrity.add_argument("--commit", default=None)
    collaboration_integrity.add_argument(
        "--format", choices=("json", "text"), default="json"
    )
    collaboration_integrity.set_defaults(handler=_collaboration_integrity_scan)
    supervisor = commands.add_parser(
        "supervisor", help="run provider-neutral executor supervision"
    )
    supervisor_commands = supervisor.add_subparsers(
        dest="supervisor_command", required=True
    )
    supervisor_run = supervisor_commands.add_parser(
        "run", help="run one executor command with attempts and heartbeats"
    )
    supervisor_run.add_argument("--data-root", default=None)
    supervisor_run.add_argument("--project-id", required=True)
    supervisor_run.add_argument("--task-id", required=True)
    supervisor_run.add_argument("--assignee", required=True)
    supervisor_run.add_argument("--attempt-id", default=None)
    supervisor_run.add_argument("--timeout-seconds", type=float, default=3600)
    supervisor_run.add_argument("--idle-timeout-seconds", type=float, default=600)
    supervisor_run.add_argument("--heartbeat-seconds", type=float, default=10)
    supervisor_run.add_argument("--retry", type=int, default=0)
    supervisor_run.add_argument("commandline", nargs=argparse.REMAINDER)
    supervisor_run.add_argument("--retry-delay-seconds", type=float, default=1)
    supervisor_run.add_argument("--max-retry-wait-seconds", type=float, default=300)
    supervisor_run.add_argument(
        "--resume-argv-json",
        help='JSON argv with {thread_id}; e.g. ["codex","exec","resume","{thread_id}","Continue the assigned task"]',
    )
    supervisor_run.add_argument(
        "--thread-file",
        help="File containing the existing session id; never silently restart if missing",
    )
    supervisor_run.add_argument(
        "--restart-on-retry",
        action="store_true",
        help="Explicitly permit re-running the original command on transient failure",
    )
    supervisor_run.add_argument(
        "--model",
        help="Model identity for actual-run accounting, distinct from assignee",
    )
    supervisor_run.add_argument(
        "--report-file",
        help="Worker writes its final report here; attach only a file written during this attempt",
    )
    supervisor_run.set_defaults(handler=_supervisor_run)
    supervisor_daemon = supervisor_commands.add_parser(
        "daemon", help="reconcile dead executor processes once"
    )
    supervisor_daemon.add_argument("--data-root", default=None)
    supervisor_daemon.add_argument("--project-id", required=True)
    supervisor_daemon.set_defaults(handler=_supervisor_daemon)
    route = collaboration_commands.add_parser(
        "recommend", help="suggest an executor without dispatching it"
    )
    route.add_argument("--complexity", choices=("normal", "high"), default=None)
    route.add_argument("--urgency", choices=("normal", "high", "low"), default=None)
    route.add_argument("--blocked-model")
    route.add_argument(
        "--purpose",
        choices=("general", "security", "independent-review", "adversarial-review"),
        default=None,
    )
    from .executor_routing import SCENARIOS

    route.add_argument(
        "--scenario",
        choices=tuple(SCENARIOS),
        help="advisory preset; explicit options override it",
    )
    route.add_argument(
        "--busy-model",
        action="append",
        default=[],
        help="deprioritize a congested alias; repeatable",
    )
    route.add_argument(
        "--unavailable-model",
        action="append",
        default=[],
        help="exclude an unavailable alias; repeatable",
    )
    route.add_argument(
        "--eligible-model",
        action="append",
        default=None,
        help="restrict to models suitable for this task; repeatable",
    )
    route.add_argument(
        "--thinking",
        choices=("high", "max"),
        default="high",
        help="preferred effort for Sol/Sonnet/Grok; GLM stays max, Astra/Opus high; adapter must validate support",
    )
    route.add_argument("--domain")
    route.add_argument("--parallel-safe", action="store_true")
    route.add_argument("--data-root")
    route.add_argument("--project-id")
    route.add_argument("--task-id")
    route.add_argument("--save", action="store_true")
    route.set_defaults(handler=_executor_recommendation)
    scenarios = collaboration_commands.add_parser(
        "scenarios", help="list advisory executor-routing scenarios"
    )
    scenarios.set_defaults(handler=_executor_scenarios)
    scenarios.add_argument(
        "--include-legacy",
        action="store_true",
        help="Include older scenario aliases; new clients should use independent-review and boundary-validation",
    )
    scenarios.add_argument(
        "--project-id",
        default=None,
        help="optional context; scenarios do not require project registration",
    )
    scenarios.add_argument("--data-root", default=None)
    scenarios.add_argument("--root", default=".")
    collaboration_drift = collaboration_commands.add_parser(
        "drift", help="find stale or contradictory collaboration metadata"
    )
    collaboration_drift.add_argument("--data-root", default=None)
    collaboration_drift.add_argument("--project-id", required=True)
    collaboration_drift.add_argument("--stale-hours", type=float, default=6.0)
    collaboration_drift.set_defaults(handler=_collaboration_drift)
    collaboration_reconcile = collaboration_commands.add_parser(
        "reconcile",
        help="suggest card transitions that git and jobs already prove (read-only unless --apply)",
    )
    collaboration_reconcile.add_argument("--data-root", default=None)
    collaboration_reconcile.add_argument("--project-id", required=True)
    collaboration_reconcile.add_argument(
        "--root", default=None, help="checkout holding the integration ref; default: the project's integration root"
    )
    collaboration_reconcile.add_argument(
        "--integration-ref", default=None, help="default: the project's integration ref (refs/heads/main)"
    )
    collaboration_reconcile.add_argument("--stale-days", type=float, default=3.0)
    collaboration_reconcile.add_argument(
        "--apply", action="store_true", help="record the cards git proves merged; the rest stay suggestions"
    )
    collaboration_reconcile.add_argument("--actor", help="who records the change; required with --apply")
    collaboration_reconcile.add_argument("--reason", help="recorded with --apply; default: the evidence")
    collaboration_reconcile.add_argument(
        "--task-id", action="append", help="with --apply, only these cards; repeatable"
    )
    collaboration_reconcile.add_argument("--format", choices=("json", "brief"), default="json")
    collaboration_reconcile.set_defaults(handler=_collaboration_reconcile)
    collaboration_doctor = collaboration_commands.add_parser(
        "doctor", help="show ledger writer and CLI versions"
    )
    collaboration_doctor.add_argument("--data-root", default=None)
    collaboration_doctor.add_argument("--project-id", required=True)
    collaboration_doctor.set_defaults(handler=_collaboration_doctor)
    collaboration_effect = collaboration_commands.add_parser(
        "effect", help="queue and inspect external effect requests"
    )
    collaboration_effect_commands = collaboration_effect.add_subparsers(
        dest="collaboration_effect_command", required=True
    )
    collaboration_effect_request = collaboration_effect_commands.add_parser(
        "request", help="queue an effect without executing it"
    )
    collaboration_effect_request.add_argument("--data-root", default=None)
    collaboration_effect_request.add_argument("--project-id", required=True)
    collaboration_effect_request.add_argument("--effect-id", required=True)
    collaboration_effect_request.add_argument("--task-id", required=True)
    collaboration_effect_request.add_argument("--requested-by", required=True)
    collaboration_effect_request.add_argument("--effect", required=True)
    collaboration_effect_request.add_argument("--target", required=True)
    collaboration_effect_request.add_argument("--reason", required=True)
    collaboration_effect_request.add_argument("--evidence-ref", action="append")
    collaboration_effect_request.set_defaults(handler=_collaboration_effect_request)
    collaboration_effect_list = collaboration_effect_commands.add_parser(
        "list", help="list effect requests"
    )
    collaboration_effect_list.add_argument("--data-root", default=None)
    collaboration_effect_list.add_argument("--project-id", required=True)
    collaboration_effect_list.set_defaults(handler=_collaboration_effect_list)
    collaboration_effect_update = collaboration_effect_commands.add_parser(
        "update", help="record an effect request receipt"
    )
    collaboration_effect_update.add_argument("--data-root", default=None)
    collaboration_effect_update.add_argument("--project-id", required=True)
    collaboration_effect_update.add_argument("--effect-id", required=True)
    collaboration_effect_update.add_argument(
        "--status",
        choices=("queued", "approved", "rejected", "executed"),
        required=True,
    )
    collaboration_effect_update.set_defaults(handler=_collaboration_effect_update)
    memory = commands.add_parser("memory", help="manage scoped vocabulary memory")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    memory_add = memory_commands.add_parser("add", help="add a scoped alias")
    memory_add.add_argument("--data-root", default=None)
    memory_add.add_argument("--entity-id", required=True)
    memory_add.add_argument("--alias", action="append", required=True)
    memory_add.add_argument("--statement", required=True)
    memory_add.add_argument("--scope", choices=("global", "project"), required=True)
    memory_add.add_argument("--project-id")
    memory_add.add_argument(
        "--confidence", choices=("candidate", "confirmed"), default="candidate"
    )
    memory_add.add_argument("--source", required=True)
    memory_add.set_defaults(handler=_memory_add)
    memory_list = memory_commands.add_parser("list", help="list active aliases")
    memory_list.add_argument("--data-root", default=None)
    memory_list.add_argument("--project-id")
    memory_list.set_defaults(handler=_memory_list)
    memory_resolve = memory_commands.add_parser(
        "resolve", help="resolve aliases in a short prompt"
    )
    memory_resolve.add_argument("--data-root", default=None)
    memory_resolve.add_argument("--query", required=True)
    memory_resolve.add_argument("--project-id")
    memory_resolve.set_defaults(handler=_memory_resolve)
    todo = commands.add_parser("todo", help="manage an intent-derived local todo queue")
    todo_commands = todo.add_subparsers(dest="todo_command", required=True)
    todo_compile = todo_commands.add_parser(
        "compile", help="compile a multi-item prompt"
    )
    todo_compile.add_argument("--root", default=".")
    todo_compile.add_argument("--data-root", default=None)
    todo_compile.add_argument("--prompt", required=True)
    todo_compile.add_argument("--master-path", default=None)
    todo_compile.add_argument("--master-section", default=None)
    todo_compile.add_argument(
        "--session-id",
        default=None,
        help="recovery owner tag, not a work permission or lease",
    )
    todo_compile.add_argument(
        "--assignee", default=None, help="optional controller identity"
    )
    todo_compile.set_defaults(handler=_todo_compile)
    todo_list = todo_commands.add_parser(
        "list", help="show the current intent todo queue"
    )
    todo_list.add_argument("--root", default=".")
    todo_list.add_argument("--data-root", default=None)
    todo_list.add_argument(
        "--status", choices=("queued", "active", "completed", "blocked")
    )
    todo_list.add_argument("--format", choices=("brief", "json"), default="json")
    todo_list.add_argument("--max-output-bytes", type=int, default=8192)
    todo_list.set_defaults(handler=_todo_list)
    todo_complete = todo_commands.add_parser(
        "complete", help="complete the active todo item"
    )
    todo_complete.add_argument("--root", default=".")
    todo_complete.add_argument("--data-root", default=None)
    todo_complete.add_argument("--item-id", required=True)
    todo_complete.add_argument("--result", default=None)
    todo_complete.set_defaults(handler=_todo_complete)
    todo_link = todo_commands.add_parser(
        "link", help="link a todo item to a collaboration task"
    )
    todo_link.add_argument("--root", default=".")
    todo_link.add_argument("--data-root", default=None)
    todo_link.add_argument("--item-id", required=True)
    todo_link.add_argument("--task-id", required=True)
    todo_link.set_defaults(handler=_todo_link)
    todo_activate = todo_commands.add_parser(
        "activate", help="select an unfinished item without losing earlier progress"
    )
    todo_activate.add_argument("--root", default=".")
    todo_activate.add_argument("--data-root", default=None)
    todo_activate.add_argument("--item-id", required=True)
    todo_activate.add_argument("--reason", required=True)
    todo_activate.add_argument(
        "--assignee",
        help="Stable executor identity; never inferred from an MCP connection ID",
    )
    todo_activate.add_argument(
        "--session-id", default=None, help="tag the current controller for recovery"
    )
    todo_activate.set_defaults(handler=_todo_activate)
    todo_block = todo_commands.add_parser("block", help="block the active todo item")
    todo_block.add_argument("--root", default=".")
    todo_block.add_argument("--data-root", default=None)
    todo_block.add_argument("--item-id", required=True)
    todo_block.add_argument("--reason", required=True)
    todo_block.set_defaults(handler=_todo_block)
    todo_cards = todo_commands.add_parser(
        "from-cards",
        help="Use live task-card statuses as Todo; preserve the old queue for provenance",
    )
    todo_cards.add_argument("--root", default=".")
    todo_cards.add_argument("--data-root")
    todo_cards.add_argument("--assignee")
    todo_cards.add_argument("--lane-id")
    card_states = todo_cards.add_mutually_exclusive_group()
    card_states.add_argument(
        "--status",
        choices=sorted(_TASK_STATUS),
        action="append",
        help="Repeat to select task states; default open, including ready-for-review",
    )
    card_states.add_argument(
        "--all",
        action="store_true",
        help="Include closed cards; prior completion evidence remains stored regardless of view",
    )
    todo_cards.add_argument("--format", choices=("brief", "json"), default="brief")
    todo_cards.add_argument("--max-output-bytes", type=int, default=8192)
    todo_cards.add_argument(
        "--linked-only",
        action="store_true",
        help="Project only cards already linked to the current Todo",
    )
    todo_cards.set_defaults(handler=_todo_from_cards)
    for leaf in todo_commands.choices.values():
        leaf.add_argument(
            "--project-id",
            default=None,
            help="registered project; usable instead of --root",
        )
    planning_help = commands.add_parser(
        "help", help="discover planning operations and full CLI/MCP parameter parity"
    )
    planning_help.add_argument("topic", nargs="?", default="overview")
    planning_help.add_argument("--format", choices=("brief", "json"), default="brief")
    planning_help.add_argument("--max-output-bytes", type=int, default=8192)
    planning_help.set_defaults(handler=_planning_help)
    plan = commands.add_parser(
        "plan", help="read hash-bound MASTER routing without State writes"
    )
    plan_commands = plan.add_subparsers(dest="plan_command", required=True)
    plan_inspect = plan_commands.add_parser(
        "inspect", help="read one bounded MASTER section"
    )
    plan_inspect.add_argument("--root", default=".")
    plan_inspect.add_argument("--master-path", default=None)
    plan_inspect.add_argument("--section", default=None)
    plan_inspect.set_defaults(handler=_plan_inspect)
    worktree_inventory = commands.add_parser(
        "worktree-inventory", help="classify Git worktrees without cleanup"
    )
    worktree_inventory.add_argument("--root", default=".")
    worktree_inventory.add_argument("--stale-days", type=int, default=14)
    worktree_inventory.set_defaults(handler=_worktree_inventory)
    skills_audit = commands.add_parser(
        "skills-audit", help="audit local skills without editing configuration"
    )
    skills_audit.add_argument("--skill-root", action="append")
    skills_audit.add_argument("--description-budget", type=int, default=8000)
    skills_audit.set_defaults(handler=_skills_audit)
    notify = commands.add_parser(
        "notify", help="owner notification channel; no shell or controller authority"
    )
    notify_commands = notify.add_subparsers(dest="notify_command", required=True)
    notify_configure = notify_commands.add_parser(
        "configure", help="set the owner, token file and project scope"
    )
    notify_configure.add_argument("--owner-id", type=int, help="Telegram user ID; `notify bind` finds it")
    notify_configure.add_argument("--token-file", help="private file holding the Telegram bot token")
    notify_configure.add_argument("--project", action="append", required=True)
    notify_configure.add_argument("--recipient", required=True)
    notify_configure.add_argument(
        "--route", action="append", help="project=recipient for replies from that project"
    )
    notify_configure.add_argument(
        "--evidence-root", action="append", help="directory screenshots may be sent from"
    )
    notify_configure.add_argument(
        "--wake",
        action="append",
        help="project=command that starts the agent session; the message arrives on stdin",
    )
    notify_configure.add_argument(
        "--timer", action="append", help="report schedule added on first start, such as 09:00"
    )
    notify_send = notify_commands.add_parser(
        "send", help="send one summary, with optional answer buttons"
    )
    notify_send.add_argument("--text", required=True)
    notify_send.add_argument("--project")
    notify_send.add_argument("--option", action="append")
    notify_action = notify_commands.add_parser(
        "action", help="file a card assigned to the owner and deliver it"
    )
    notify_action.add_argument("--title", required=True)
    notify_action.add_argument("--detail", required=True)
    notify_action.add_argument("--step", action="append")
    notify_action.add_argument("--project")
    notify_action.add_argument("--priority", choices=["p0", "p1", "p2"], default="p1")
    notify_stage = notify_commands.add_parser(
        "stage", help="send an agent-written stage summary with live cards"
    )
    notify_stage.add_argument("--title", required=True)
    notify_stage.add_argument("--summary", required=True)
    notify_stage.add_argument("--next", action="append")
    notify_stage.add_argument(
        "--metric", action="append", help="measured result as label=before->after"
    )
    notify_stage.add_argument(
        "--image",
        action="append",
        help="attachment under an evidence root: jpg, jpeg, png or webp up to 10 MB, gif or mp4 up to 50 MB; repeat up to 20 times",
    )
    notify_stage.add_argument(
        "--file",
        action="append",
        help="file under an evidence root, sent unchanged under its own name: zip, pdf, docx, xlsx, pptx or an original image or video, up to 50 MB; repeat, at most 20 with --image",
    )
    notify_stage.add_argument("--project")
    notify_ask = notify_commands.add_parser("ask", help="file a question for the owner")
    notify_ask.add_argument("--project", required=True)
    notify_ask.add_argument("--asker", required=True)
    notify_ask.add_argument("--question", required=True)
    notify_ask.add_argument("--option", action="append")
    notify_ask.add_argument("--image", action="append", help="question image as PATH=CAPTION[=OPTION]; repeat up to 16 times")
    notify_ask.add_argument("--supersedes", action="append", help="open question ID replaced by this one")
    notify_ask.add_argument("--recommended", help="mark one exact option as recommended")
    notify_ask.add_argument("--urgency", choices=["normal", "urgent"], default="normal")
    notify_ask.add_argument("--expires-hours", type=float, default=24)
    notify_ask.add_argument("--resume", action="store_true", help="wake the asker on answer")
    notify_ask.add_argument("--task-id")
    notify_questions = notify_commands.add_parser("questions", help="list owner questions")
    notify_questions.add_argument("--project", required=True)
    notify_questions.add_argument(
        "--status", choices=["open", "answered", "expired", "all"], default="open"
    )
    notify_answer = notify_commands.add_parser("answer", help="answer an owner question")
    notify_answer.add_argument("--project", required=True)
    notify_answer.add_argument("--question-id", required=True)
    notify_answer.add_argument("--text", required=True)
    notify_answer.add_argument("--answered-by", choices=["owner", "controller"], required=True,
                               help="owner relays the owner's answer; controller records its own decision")
    notify_commands.add_parser("status", help="show channel scope, sinks and health")
    notify_bind = notify_commands.add_parser(
        "bind", help="bind the Telegram account that sends a one-time code to the bot"
    )
    notify_bind.add_argument("--token-file", required=True)
    notify_bind.add_argument("--project", action="append", help="needed on first bind")
    notify_bind.add_argument("--recipient", help="inbox name that receives replies; first bind")
    notify_bind.add_argument("--yes", action="store_true", help="skip the terminal confirmation")
    notify_commands.add_parser("unbind", help="stop using Telegram; sinks stay")
    notify_sink = notify_commands.add_parser(
        "sink", help="webhook copies: Feishu, DingTalk, WeCom, Slack, Discord and more"
    )
    sink_commands = notify_sink.add_subparsers(dest="sink_command", required=True)
    sink_add = sink_commands.add_parser("add", help="add a sink; the URL stays in a private file")
    sink_add.add_argument("--name", required=True)
    sink_add.add_argument("--url-file", required=True)
    sink_remove = sink_commands.add_parser("remove")
    sink_remove.add_argument("--name", required=True)
    sink_test = sink_commands.add_parser("test", help="send one test message")
    sink_test.add_argument("--name")
    for leaf in sink_commands.choices.values():
        leaf.add_argument("--data-root", default=None)
    notify_service = notify_commands.add_parser(
        "service", help="start the channel at login: systemd, launchd or the Windows Run key"
    )
    service_commands = notify_service.add_subparsers(dest="service_command", required=True)
    service_install = service_commands.add_parser("install")
    service_install.add_argument("--no-start", action="store_true")
    service_commands.add_parser("uninstall")
    service_commands.add_parser("status")
    for leaf in service_commands.choices.values():
        leaf.add_argument("--data-root", default=None)
    notify_serve = notify_commands.add_parser("serve", help="run the single channel poller")
    notify_serve.add_argument("--log-file", help="append log lines here instead of stderr")
    for name, leaf in notify_commands.choices.items():
        if name not in {"sink", "service"}:
            leaf.add_argument("--data-root", default=None)
    notify.set_defaults(handler=_notify)
    board = commands.add_parser(
        "board",
        help=(
            "terminal board (needs the tui extra), or post/read the shared "
            "worker board with `board post` and `board read`"
        ),
    )
    board.add_argument("--project-id", default=None)
    board.add_argument("--data-root", default=None)
    from .board import command as _board_command
    from .worker_board import register_cli as register_worker_board_cli

    board.set_defaults(handler=_board_command)
    from .web_board import register_cli as _register_web_cli

    _register_web_cli(commands)
    register_worker_board_cli(board)
    whoami = commands.add_parser(
        "whoami", help="show project, executor and controller identity"
    )
    whoami.add_argument("--root", default=".")
    whoami.add_argument("--data-root", default=None)
    whoami.add_argument("--assignee", default=None)
    whoami.add_argument("--controller", default=None)
    whoami.set_defaults(handler=_whoami)
    inbox = collaboration_commands.add_parser(
        "inbox", help="durable local messages; never start another provider process"
    )
    inbox_commands = inbox.add_subparsers(dest="inbox_command", required=True)
    for operation in ("send", "list", "ack", "archive"):
        leaf = inbox_commands.add_parser(operation)
        leaf.add_argument("--data-root", default=None)
        leaf.add_argument("--project-id")
        leaf.add_argument("--root", default=".")
        leaf.add_argument("--recipient", required=True)
        if operation == "send":
            leaf.add_argument(
                "--message-id",
                help="Optional idempotency key; generated when omitted",
            )
            leaf.add_argument("--sender", required=True)
            leaf.add_argument("--body", required=True)
            leaf.add_argument("--task-id")
        if operation == "ack":
            mode = leaf.add_mutually_exclusive_group(required=True)
            mode.add_argument("--message-id")
            mode.add_argument(
                "--before",
                help="Acknowledge this recipient's messages created at or before this timezone-bearing ISO-8601 time",
            )
            mode.add_argument(
                "--all",
                action="store_true",
                help="Acknowledge all unconfirmed messages for this recipient, bounded by --limit",
            )
            leaf.add_argument("--limit", type=int, default=1000)
        if operation in {"list", "archive"}:
            leaf.add_argument(
                "--limit", type=int, default=100 if operation == "archive" else 3
            )
        if operation == "list":
            leaf.add_argument(
                "--archived",
                action="store_true",
                help="Show this recipient's newest archived messages instead of unread ones",
            )
        if operation == "archive":
            leaf.add_argument(
                "--before",
                help="Archive messages acknowledged at or before this timezone-bearing ISO-8601 time",
            )
        leaf.set_defaults(handler=_inbox)
    inbox_unread = inbox_commands.add_parser(
        "unread", help="count unacknowledged messages without expanding their bodies"
    )
    inbox_unread.add_argument("--data-root", default=None)
    inbox_unread.add_argument("--project-id")
    inbox_unread.add_argument("--root", default=".")
    inbox_unread.add_argument("--recipient")
    inbox_unread.add_argument("--count", action="store_true")
    inbox_unread.set_defaults(handler=_inbox)
    inbox_wait = inbox_commands.add_parser(
        "wait", help="wait for one new recipient message using a resumable cursor"
    )
    inbox_wait.add_argument("--data-root", default=None)
    inbox_wait.add_argument("--project-id")
    inbox_wait.add_argument("--root", default=".")
    inbox_wait.add_argument("--recipient", required=True)
    inbox_wait.add_argument("--since-cursor", help="Integer or returned project:cursor")
    inbox_wait.add_argument("--include-unread", action="store_true")
    inbox_wait.add_argument("--follow", action="store_true")
    inbox_wait.add_argument("--timeout-seconds", type=float)
    inbox_wait.add_argument("--poll-seconds", type=float, default=0.5)
    inbox_wait.set_defaults(handler=_inbox)
    for group in (collaboration_task_commands, collaboration_effect_commands):
        for leaf in group.choices.values():
            leaf.add_argument("--root", default=".")
            for action in leaf._actions:
                if action.dest == "project_id":
                    action.required = False
    from .gitea_cli import add_parsers as add_gitea_parsers

    add_gitea_parsers(collaboration_commands, collaboration_task_commands)
    # Both entrypoints share the exact parser and handler, including future flags.
    from .controller_memory_cli import register_cli as register_controller_memory

    register_controller_memory(commands)
    from .dispatch_health import register_cli as register_dispatch_health

    register_dispatch_health(commands)
    task_group = commands.choices.get("task")
    if task_group is not None:
        aliases = next(
            a for a in task_group._actions if isinstance(a, argparse._SubParsersAction)
        )
        for name, leaf in collaboration_task_commands.choices.items():
            aliases.add_parser(
                name,
                parents=[leaf],
                add_help=False,
                help=f"Alias of collaboration task {name}",
            )
    return parser


def _unregistered_project(args) -> None:
    """Refuse a card or goal command for a project this data root does not know.

    Without this the command ran against an empty ledger: lists came back
    empty and every card was "missing", which reads like data loss when the
    project's state simply lives on another host.
    """
    from .collaboration_registry import CollaborationRegistryError, default_data_root

    root = Path(args.data_root) if args.data_root else default_data_root()
    known = sorted(p["project_id"] for p in list_projects(args.data_root))
    raise CollaborationRegistryError(
        f"project {args.project_id} is not registered in the Continuity data root on this host "
        f"({root}); registered here: {', '.join(known) or 'none'}. If the project's state lives "
        "on another host, run the command there or add --remote HOST (see continuity --help).",
        failed_gate="project_not_registered",
        data_root=str(root),
        registered=known,
    )


def main(argv: list[str] | None = None, *, controller_token=None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(words)
    token = resolve_cli_token(args, controller_token, process_cli=argv is None)
    if args.remote:
        from .remote_cli import forward

        result = forward(
            words,
            controller_token=token,
            host=args.remote,
            root=args.remote_root,
            endpoint=args.remote_endpoint,
            timeout=args.remote_timeout,
        )
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result.get("stderr", ""))
        return result["return_code"]
    if args.global_root is not None:
        if not hasattr(args, "root"):
            raise ValueError(
                "this command has no project root; use its --project-id/--scope options"
            )
        if (
            args.root != "."
            and Path(args.root).resolve() != Path(args.global_root).resolve()
        ):
            raise ValueError("global and subcommand --root refer to different projects")
        args.root = args.global_root
    if (
        args.command in {"todo", "observe", "context"}
        and getattr(args, "project_id", None) is not None
    ):
        project = next(
            (
                p
                for p in list_projects(args.data_root)
                if p["project_id"] == args.project_id
            ),
            None,
        )
        if project is None:
            raise ValueError("project_id is not registered")
        if args.root == ".":
            current = (
                resolve_project(".", args.data_root)
                if args.command == "context"
                else None
            )
            args.root = (
                str(Path.cwd())
                if current and current["project_id"] == args.project_id
                else project["control_root"]
            )
        else:
            actual = resolve_project(args.root, args.data_root)
            if actual is None or actual["project_id"] != args.project_id:
                raise ValueError("root and project_id refer to different projects")
    if (
        getattr(args, "project_id", None) is not None
        and (
            args.command in {"task", "goal"}
            or (
                args.command == "collaboration"
                and getattr(args, "collaboration_command", None) == "task"
            )
        )
        and not any(p["project_id"] == args.project_id for p in list_projects(args.data_root))
    ):
        _unregistered_project(args)
    routing_preview = (
        getattr(args, "handler", None) is _executor_recommendation and not args.save
    ) or getattr(args, "handler", None) is _executor_scenarios
    if (
        (
            getattr(args, "command", None) == "collaboration"
            or (
                getattr(args, "command", None) == "task"
                and getattr(args, "task_action", None) != "merged"
            )
        )
        and hasattr(args, "project_id")
        and args.project_id is None
        and not routing_preview
    ):
        project = resolve_project(
            getattr(args, "root", None) or ".", getattr(args, "data_root", None)
        )
        if project is None:
            raise ValueError(
                "project is not registered; specify --project-id or register --control-root first"
            )
        args.project_id = project["project_id"]
    if (
        hasattr(args, "root")
        and getattr(args, "command", None)
        not in {
            "context",
            "observe",
            "reference",
            "worker",
            "dispatch",
            "task",
            "rules",
            "session",
            "lesson",
            "handoff",
            "controller",
            "memory",
            "profile",
            "check",
            "lint-diff",
            "report",
        }
        and not (args.command == "resume" and getattr(args, "task_id", None))
        # An optional --root left unset means "use the registered project".
        and getattr(args, "root", ".") is not None
        and not (
            args.command == "collaboration"
            and getattr(args, "collaboration_command", None)
            in {"context-set", "context-show"}
        )
    ):
        from .workspace_binding import WorkspaceBindingError, resolve_control_root

        try:
            args.root = str(resolve_control_root(args.root))
        except WorkspaceBindingError as exc:
            raise ValueError(str(exc)) from exc
    from .gitea_cli import maybe_route

    shared_result = maybe_route(args)
    result = int(args.handler(args) if shared_result is None else shared_result)
    if result == 0 and getattr(args, "command", None) == "init":
        from .workspace_binding import register_control_root

        register_control_root(args.root)
    return result


def entrypoint(argv: list[str] | None = None) -> int:
    """Keep expected user errors concise while preserving main() as a test API."""
    import time

    from .adoption import operation, record_cli

    words = list(sys.argv[1:] if argv is None else argv)
    agy_install_preview = "--dry-run" in words and operation(words) in {"agy.install", "agy.mcp-install"}
    started = time.monotonic()
    code = 2
    try:
        code = main(argv)
        if code == 0 and not agy_install_preview:
            from .update_check import cli_notice

            cli_notice(words, sys.stderr)
        return code
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        raise
    except (ValueError, OSError, StateStoreError, CheckpointError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "failed_gate": "invalid_input_or_local_io",
                    "message": str(exc),
                    **getattr(exc, "details", {}),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if not agy_install_preview:
            record_cli(words, code, time.monotonic() - started)


if __name__ == "__main__":
    raise SystemExit(entrypoint())
