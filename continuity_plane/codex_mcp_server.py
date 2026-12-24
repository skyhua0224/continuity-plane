#!/usr/bin/env python3
"""Small stdio MCP adapter exposing the bounded local resume packet."""

from __future__ import annotations

import atexit
import json
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

from .adoption import CallTracker
from .light_observability import (
    PolicyConfigError,
    SessionProbe,
    load_policy,
    resolve_policy,
)
from .workspace_binding import WorkspaceBindingError, resolve_control_root
from .collaboration_packet import compose_safe_collaboration_packet
from .collaboration_inbox import (
    acknowledge,
    acknowledge_many,
    list_messages,
    retention_warnings,
    send_message,
)
from .collaboration_registry import resolve_project, list_changes, list_tasks
from .context_mcp_server import lookup_in_child, lookup_tool
from .collaboration_context import list_rules, list_commitments
from .controller_memory import is_worker_process
from .intent_todo import (
    IntentTodoError,
    block_item,
    compile_queue,
    complete_item,
    load_queue,
)
from .release_version import VERSION, runtime_version_issue
from .planning_api import ALIASES as _PLAN_ALIASES, extend_tools, handle_tool
from . import answer_ui
from .agent_tools import (
    BY_NAME as AGENT_TOOLS,
    INSTRUCTIONS as AGENT_INSTRUCTIONS,
    definitions as agent_tool_definitions,
    result as agent_result,
)


# Advanced State tools and the per-operation Todo/collaboration aliases stay
# callable by name but are listed only on request: many hosts send every listed
# schema with each model request. continuity_start, the first-class task tools
# and continuity_plan(action="todo.*") cover the same operations.
_STATE_TOOLS = {
    "continuity_todo_compile",
    "continuity_todo_list",
    "continuity_todo_complete",
    "continuity_todo_block",
    "continuity_todo_link",
    "continuity_todo_activate",
    "continuity_collaboration",
    "continuity_collaboration_packet",
    "continuity_inspect",
    "continuity_resume",
    "continuity_autorun",
    "continuity_checkpoint",
    "continuity_work_complete",
    "continuity_work_transition",
    "continuity_work_activate",
    "continuity_claim_recover",
    "continuity_worker_handoff",
    # continuity_ask_owner is listed (12-18): the instructions name it, and a
    # host shows the owner panel only for a tool it was given.
    "continuity_owner_questions",
}


def _listed_tools(tools: list[dict]) -> list[dict]:
    if os.environ.get("CONTINUITY_MCP_TOOLSET", "agent") == "full":
        return tools
    hidden = set(_STATE_TOOLS)
    if is_worker_process():
        hidden.add("continuity_remember")  # controllers only; saves worker tokens
    return [tool for tool in tools if tool["name"] not in hidden]


def _cli_command(*arguments: str) -> list[str]:
    test_executable = os.environ.get("CONTINUITY_TEST_CLI_EXECUTABLE")
    if test_executable:
        return [test_executable, *arguments]
    return [sys.executable, "-m", "continuity_plane.cli", *arguments]


def _runtime_version_issue() -> str | None:
    return runtime_version_issue()


def _effect_policy() -> str:
    value = os.environ.get("CONTINUITY_EFFECT_POLICY", "auto").lower()
    return value if value in {"observe", "auto", "strict"} else "observe"


def _load_session_probe(root: Path) -> SessionProbe:
    try:
        return SessionProbe(root, load_policy(root))
    except PolicyConfigError:
        if _effect_policy() == "strict":
            raise
        policy = resolve_policy(None, environment={})
        policy["observability"]["probes_enabled"] = False
        probe = SessionProbe(root, policy)
        probe.boundary(
            "policy_degraded",
            success=False,
            extra={"observation_degraded": True},
        )
        probe.degraded = True
        return probe


_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "openWorldHint": False,
    "destructiveHint": False,
}
_LOCAL_WRITE_ANNOTATIONS = {
    "readOnlyHint": False,
    "openWorldHint": False,
    "destructiveHint": False,
}
_READ_ONLY_SCOPE_NOTE = "; ordinary project work remains allowed"
_STATE_SYNC_PENDING_ACTIONS = {
    "inspect-current-state-before-continue",
    "remain-read-only",
    "continue-project-work-state-sync-pending",
}


_CALLS = CallTracker('continuity')


def _reply(request_id: object, result: dict) -> None:
    tool_call = repr(request_id) in _CALLS._pending
    _CALLS.finish(request_id, not result.get("isError"))
    print(
        json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}), flush=True
    )
    if tool_call:
        from .json_stream import trim_process_memory

        trim_process_memory()


def _error(request_id: object, code: int, message: str) -> None:
    _CALLS.finish(request_id, False)
    print(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }
        ),
        flush=True,
    )


def _tool_error(
    request_id: object,
    message: object,
    *,
    failed_gate: str = "invalid_input",
    error_type: str | None = None,
) -> None:
    """Return an MCP tool result instead of leaking a Python exception.

    A CollaborationRegistryError carries machine-readable details (its own
    failed_gate, the command that fixes the problem); the CLI error JSON merges
    the same fields.
    """
    details = getattr(message, "details", {})
    value = {
        "status": "error",
        "failed_gate": details.get("failed_gate", failed_gate),
        "message": str(message)[:2048],
    }
    if error_type:
        value["error_type"] = error_type
    value.update({key: item for key, item in details.items() if key != "failed_gate"})
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    _reply(
        request_id,
        {
            "content": [{"type": "text", "text": encoded}],
            "structuredContent": value,
            "isError": True,
        },
    )


def _scoped_state_result_text(value: str) -> str:
    try:
        packet = json.loads(value)
    except json.JSONDecodeError:
        return value
    if not isinstance(packet, dict) or packet.get("read_only") is not True:
        return value
    return json.dumps(
        {
            "continuity_state": packet,
            "continuity_state_writes_ready": False,
            "ordinary_project_work_allowed": True,
            "project_next_action": "continue-ordinary-project-work",
            "read_only_scope": "continuity-state",
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _binding_from_output(output: str) -> dict | None:
    try:
        envelope = json.loads(output)
    except json.JSONDecodeError:
        return None
    if not isinstance(envelope, dict) or envelope.get("schema_version") not in {
        "context.recovery-envelope/v1alpha1",
        "context.resume-packet/v1alpha1",
    }:
        return None
    active_work = envelope.get("active_work")
    claim = envelope.get("claim")
    idle = active_work is None and claim is None
    if not idle and (not isinstance(active_work, dict) or not isinstance(claim, dict)):
        return None
    if idle:
        next_action = envelope.get("next_action")
        fresh_activation = (
            next_action == "activate-next-work"
            and envelope.get("source_fresh") is True
            and envelope.get("read_only") is False
            and envelope.get("checkpoint_verified") is True
            and envelope.get("lease_valid") is True
        )
        stale_rebind = (
            next_action == "rebind-source-and-activate-next-work"
            and envelope.get("source_fresh") is False
            and envelope.get("read_only") is True
            and envelope.get("checkpoint_verified") is True
            and envelope.get("lease_valid") is True
        )
        pending_sync = (
            next_action in _STATE_SYNC_PENDING_ACTIONS
            and envelope.get("read_only") is True
        )
        if not fresh_activation and not stale_rebind and not pending_sync:
            return None
    return {
        "project_id": envelope.get("project_id"),
        "mode": "idle" if idle else "active",
        "work_id": None if idle else active_work.get("work_id"),
        "claim_id": None if idle else claim.get("claim_id"),
        "actor_ref": None if idle else claim.get("actor_ref"),
        "read_only": envelope.get("read_only") is not False,
        "source_fresh": envelope.get("source_fresh") is True,
        "checkpoint_verified": envelope.get("checkpoint_verified") is True,
        "lease_valid": envelope.get("lease_valid") is True,
        "next_action": envelope.get("next_action"),
    }


def _binding(root: Path) -> dict | None:
    try:
        result = subprocess.run(
            _cli_command("resume", "--root", str(root)),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _binding_from_output(result.stdout)


def _binding_is_writable(binding: dict) -> bool:
    return (
        not binding["read_only"]
        and binding["source_fresh"]
        and binding["checkpoint_verified"]
        and binding["lease_valid"]
    )


def _requested_root(value: object, active_root: Path | None) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        path = Path(value)
        if path.is_absolute():
            resolved = path.resolve()
        else:
            if active_root is None:
                return None
            resolved = (active_root / path).resolve()
    except OSError:
        return None
    # A delivery/worktree path may carry a copied profile, but its authoritative
    # State belongs to the registered control root for the Git common dir.  Use
    # the same binding resolver as the lifecycle hook so MCP and shell paths do
    # not disagree about the project identity.
    try:
        resolved = resolve_control_root(resolved)
    except (OSError, WorkspaceBindingError):
        pass
    if not (resolved / ".continuity/project.yaml").is_file():
        return None
    return resolved


def _run_cli_with_retry(
    command: list[str], root: Path
) -> subprocess.CompletedProcess[str]:
    last = subprocess.CompletedProcess(command, 1, "", "operation failed")
    for attempt in range(3):
        try:
            last = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last = subprocess.CompletedProcess(command, 1, "", str(exc))
        if last.returncode == 0:
            return last
        message = f"{last.stdout}\n{last.stderr}".lower()
        transient = any(
            marker in message
            for marker in (
                "transport closed",
                "connection reset",
                "broken pipe",
                "timed out",
                "temporarily unavailable",
            )
        )
        if not transient or attempt == 2:
            break
        if _binding(root) is None:
            break
    return last


def _write_binding_error(
    request_id: object,
    *,
    binding: dict | None,
    actor_ref: object | None = None,
    claim_id: object | None = None,
    work_id: object | None = None,
) -> bool:
    if binding is None:
        _error(
            request_id,
            -32001,
            "session binding is unavailable; write tools are disabled",
        )
        return True
    if not _binding_is_writable(binding):
        _error(
            request_id,
            -32002,
            "Continuity State writes are not ready" + _READ_ONLY_SCOPE_NOTE,
        )
        return True
    if actor_ref is not None and actor_ref != binding["actor_ref"]:
        _error(request_id, -32003, "actor binding does not match the session claim")
        return True
    if claim_id is not None and claim_id != binding["claim_id"]:
        _error(request_id, -32003, "claim binding does not match the session claim")
        return True
    if work_id is not None and work_id != binding["work_id"]:
        _error(request_id, -32003, "Work binding does not match the session claim")
        return True
    return False


def _write_transition_binding_error(
    request_id: object,
    *,
    binding: dict | None,
    actor_ref: object,
    work_id: object,
    claim_id: object,
    return_work_id: object,
    successor_claim_id: object,
) -> bool:
    if binding is None:
        _error(
            request_id,
            -32001,
            "session binding is unavailable; write tools are disabled",
        )
        return True
    if not _binding_is_writable(binding):
        _error(
            request_id,
            -32002,
            "Continuity State writes are not ready" + _READ_ONLY_SCOPE_NOTE,
        )
        return True
    if actor_ref != binding["actor_ref"]:
        _error(request_id, -32003, "actor binding does not match the session claim")
        return True
    current_path = work_id == binding["work_id"] and claim_id == binding["claim_id"]
    replay_path = (
        return_work_id == binding["work_id"]
        and successor_claim_id == binding["claim_id"]
    )
    if not current_path and not replay_path:
        _error(
            request_id,
            -32003,
            "transition binding does not match the active or returned claim",
        )
        return True
    return False


def _write_activation_binding_error(
    request_id: object,
    *,
    binding: dict | None,
) -> bool:
    if binding is None:
        _error(
            request_id,
            -32001,
            "session binding is unavailable; write tools are disabled",
        )
        return True
    if binding["mode"] != "idle":
        _error(
            request_id, -32003, "successor activation requires an idle session binding"
        )
        return True
    stale_source_rebind = (
        binding["read_only"]
        and not binding["source_fresh"]
        and binding["checkpoint_verified"]
        and binding["lease_valid"]
        and binding["next_action"] == "rebind-source-and-activate-next-work"
    )
    if not _binding_is_writable(binding) and not stale_source_rebind:
        _error(
            request_id,
            -32002,
            "Continuity State writes are not ready" + _READ_ONLY_SCOPE_NOTE,
        )
        return True
    return False


def _claim_recovery_binding_error(
    request_id: object,
    *,
    binding: dict | None,
    action: str,
    actor_ref: str,
    claim_id: str,
    new_claim_id: str | None,
) -> bool:
    if binding is None:
        _error(
            request_id,
            -32001,
            "session binding is unavailable; write tools are disabled",
        )
        return True
    if binding["mode"] != "active":
        _error(request_id, -32003, "claim recovery requires an active session binding")
        return True
    if actor_ref != binding["actor_ref"]:
        _error(request_id, -32003, "actor binding does not match the session claim")
        return True
    if action == "heartbeat":
        if claim_id != binding["claim_id"]:
            _error(request_id, -32003, "claim binding does not match the session claim")
            return True
        if binding["read_only"]:
            stale_source_recovery = (
                not binding["source_fresh"]
                and binding["checkpoint_verified"]
                and binding["lease_valid"]
                and binding["next_action"] in _STATE_SYNC_PENDING_ACTIONS
            )
            if not stale_source_recovery:
                _error(
                    request_id,
                    -32002,
                    "State writes are not ready; heartbeat recovery requires a stale canonical source with a valid bound claim and verified checkpoint"
                    + _READ_ONLY_SCOPE_NOTE,
                )
                return True
        return False
    if binding["read_only"]:
        expired_reclaim = (
            claim_id == binding["claim_id"]
            and new_claim_id != claim_id
            and binding["checkpoint_verified"]
            and not binding["lease_valid"]
            and binding["next_action"] in _STATE_SYNC_PENDING_ACTIONS
        )
        if not expired_reclaim:
            _error(
                request_id,
                -32002,
                "State writes are not ready; only the expired bound claim can be recovered"
                + _READ_ONLY_SCOPE_NOTE,
            )
            return True
        return False
    replay = claim_id != binding["claim_id"] and new_claim_id == binding["claim_id"]
    if not replay:
        _error(
            request_id,
            -32003,
            "reclaim binding does not match an expired claim or its active successor",
        )
        return True
    return False


# Hosts that keep app-only tools from the model without declaring MCP Apps.
# Measured with Claude Code 2.1.346: the model's tool list omits them, while the
# host application can still list and call them.
_HOSTS_HIDING_APP_TOOLS = frozenset({"claude-code"})


def _app_only(meta) -> bool:
    return ((meta or {}).get("ui") or {}).get("visibility") == ["app"]


def _offered(tool: dict, offers_app_tools: bool) -> bool:
    """Page tools, and the view tool, are listed only where a page can exist."""
    return offers_app_tools or not (
        _app_only(tool.get("_meta")) or tool["name"] == answer_ui.PRESENT_TOOL
    )


_OWNER_VIEW_TOOLS = {"continuity_status_panel", "continuity_ask_owner"}


def _owner_text(tool_name: str, arguments: dict, reply: dict) -> dict:
    """Spell the owner's questions out when the client cannot show the panel."""
    from .owner_panel import home, text_view

    structured = reply.get("structuredContent") or {}
    if reply.get("isError") or (tool_name == "continuity_ask_owner" and "accepted" in (structured.get("question") or {})):
        return reply
    try:
        if tool_name == "continuity_ask_owner":
            asked = structured.get("question") or {}
            # Only the asker's project: question IDs are not unique across projects.
            view = home(arguments.get("root"), project_id=asked["project_id"])
            extra = text_view(view, only=asked["question_id"])
        else:
            view = home(arguments.get("root"), project_id=arguments.get("project_id"))
            if not view["questions"]:
                return reply
            extra = text_view(view)
    except Exception:  # the answer stands without the text view
        return reply
    content = list(reply.get("content") or [])
    content.append({"type": "text", "text": extra})
    return {**reply, "content": content}


def _offers_app_tools(initialize_params) -> bool:
    """Whether this session may list and call ``visibility: ["app"]`` tools.

    The client must keep them away from the model; it may claim that falsely. A
    worker never has the owner in front of it, so a worker session gets none.
    """
    if os.environ.get("CONTINUITY_ROLE") == "worker" or os.environ.get("CONTINUITY_JOB_ID"):
        return False
    params = initialize_params if isinstance(initialize_params, dict) else {}
    extensions = (params.get("capabilities") or {}).get("extensions") or {}
    client = (params.get("clientInfo") or {}).get("name")
    return "io.modelcontextprotocol/ui" in extensions or client in _HOSTS_HIDING_APP_TOOLS


def main() -> int:
    if any(a == "--proxy" or a.startswith("--proxy=") for a in sys.argv[1:]):
        from .mcp_proxy import proxy_main

        return proxy_main("continuity-mcp", sys.argv[1:])
    from .worker_environment import inherit as inherit_worker_environment

    inherit_worker_environment()
    import itertools

    from . import mcp_live_upgrade as live

    resumed = live.resume_state()
    carried = (resumed or {}).get("session") or {}
    session_roots: dict[str, Path] = {
        key: Path(value) for key, value in (carried.get("roots") or {}).items()
    }
    session_bindings: dict[str, dict] = dict(carried.get("bindings") or {})
    active_root: Path | None = (
        Path(carried["active_root"]) if carried.get("active_root") else None
    )
    initialize_params = (resumed or {}).get("initialize")
    offers_app_tools = _offers_app_tools(initialize_params)
    from .mcp_roots import ClientRoots, is_response

    client_roots = ClientRoots(
        lambda text: print(text, flush=True), carried.get("client_roots")
    )
    probes: dict[str, SessionProbe] = {}

    def close_probes() -> None:
        for probe in probes.values():
            probe.close()

    atexit.register(close_probes)
    reader = live.lines(resumed)
    if resumed and initialize_params is not None:
        # Replaced in place by a newer Continuity: let the host refetch tools.
        print(live.list_changed_notification(), flush=True)
        # The carried roots stay usable; ask again so the new code sees the
        # client's current roots.
        client_roots.request()
    for line in itertools.chain((resumed or {}).get("pending") or [], reader):
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict):
            _error(None, -32600, "request must be an object")
            continue
        if is_response(request):
            # The answer to a request this server sent (roots/list); a JSON-RPC
            # response is never answered.
            client_roots.response(request)
            continue
        _CALLS.observe_request(request)
        method = request.get("method")
        request_id = request.get("id")
        if request_id is not None:
            issue = _runtime_version_issue()
            if issue and initialize_params is not None and live.can_reexec(resumed, reader):
                # Become the installed version in place; the host keeps its
                # connection and this request is answered by the new code.
                close_probes()
                live.reexec(
                    "continuity_plane.codex_mcp_server:main",
                    previous=resumed,
                    initialize_params=initialize_params,
                    pending=[line],
                    reader=reader,
                    session={
                        "roots": {k: str(v) for k, v in session_roots.items()},
                        "bindings": session_bindings,
                        "active_root": str(active_root) if active_root else None,
                        "client_roots": client_roots.state(),
                    },
                )
            if issue:
                # The agent cannot restart this process itself; answer once and
                # exit so the host reconnects to the installed version.
                _error(
                    request_id,
                    -32000,
                    issue + " This MCP process exits now so the host reconnects to the installed version.",
                )
                return 0
        if method == "initialize":
            initialize_params = request.get("params")
            if not isinstance(initialize_params, dict):
                _error(request_id, -32602, "initialize params must be an object")
                continue
            client_roots.initialize(initialize_params)
            offers_app_tools = _offers_app_tools(initialize_params)
            _reply(
                request_id,
                {
                    "protocolVersion": initialize_params.get(
                        "protocolVersion", "2024-11-05"
                    ),
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "continuity", "version": VERSION},
                    "instructions": AGENT_INSTRUCTIONS,
                },
            )
        elif client_roots.notification(method):
            # notifications/initialized and notifications/roots/list_changed
            # ask the client for its roots when it declared the capability.
            continue
        elif method == "ping":
            _reply(request_id, {})
        elif method == "resources/list":
            from .status_panel import resource_descriptor

            _reply(request_id, {"resources": [resource_descriptor(), answer_ui.resource_descriptor()]})
        elif method == "resources/read":
            from .status_panel import read_resource

            params = request.get("params", {})
            if not isinstance(params, dict):
                _error(request_id, -32602, "params must be an object")
                continue
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                _error(request_id, -32602, "uri is required")
                continue
            payload = read_resource(uri) or answer_ui.read_resource(uri)
            if payload is None:
                _error(request_id, -32002, f"resource not found: {uri}")
                continue
            _reply(request_id, payload)
        elif method == "tools/list":
            _reply(
                request_id,
                {
                    "tools": [tool for tool in _listed_tools(agent_tool_definitions()
                    + answer_ui.definitions()
                    + extend_tools(
                        [
                            {
                                "name": "continuity_inspect",
                                "description": "只读检查当前有界恢复状态，不建立写绑定或刷新投影 / Read bounded continuity state without binding writes or refreshing projections.",
                                "annotations": _READ_ONLY_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1}
                                    },
                                },
                            },
                            {
                                "name": "continuity_inbox",
                                "description": "Use to message another agent or the controller, or to read and acknowledge your messages (send / list / ack / archive). send generates message_id when omitted.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "action", "recipient"],
                                    "properties": {
                                        "root": {"type": "string"},
                                        "action": {
                                            "enum": ["send", "list", "ack", "archive"]
                                        },
                                        "recipient": {"type": "string"},
                                        "sender": {"type": "string"},
                                        "message_id": {
                                            "type": "string",
                                            "description": "Optional for send; generated when omitted. Required for single-message ack.",
                                        },
                                        "body": {"type": "string", "maxLength": 2048},
                                        "task_id": {"type": "string"},
                                        "before": {
                                            "type": "string",
                                            "description": "Timezone-bearing ISO-8601 cutoff for bulk ack or archive.",
                                        },
                                        "all": {
                                            "type": "boolean",
                                            "description": "For bulk ack, select all unconfirmed messages for the recipient up to limit.",
                                        },
                                        "limit": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "maximum": 1000,
                                        },
                                    },
                                    "allOf": [
                                        {
                                            "if": {
                                                "properties": {
                                                    "action": {"const": "send"}
                                                },
                                                "required": ["action"],
                                            },
                                            "then": {"required": ["sender", "body"]},
                                        },
                                        {
                                            "if": {
                                                "properties": {
                                                    "action": {"const": "ack"}
                                                },
                                                "required": ["action"],
                                            },
                                            "then": {
                                                "oneOf": [
                                                    {"required": ["message_id"]},
                                                    {"required": ["before"]},
                                                    {
                                                        "properties": {
                                                            "all": {"const": True}
                                                        },
                                                        "required": ["all"],
                                                    },
                                                ]
                                            },
                                        },
                                    ],
                                },
                            },
                            {
                                "name": "continuity_collaboration_packet",
                                "description": "读取当前项目的一张有界任务与词汇提示卡；只读、非阻塞，不授予任何 State 或外部效果权限 / Read one bounded task and vocabulary hint packet; read-only and non-blocking.",
                                "annotations": _READ_ONLY_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "query": {"type": "string", "maxLength": 4096},
                                        "assignee": {
                                            "type": "string",
                                            "maxLength": 256,
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_collaboration",
                                "description": "Read bounded collaboration packet, changes, rules or commitments from the registered project. No State claim or provider launch.",
                                "annotations": _READ_ONLY_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "action"],
                                    "properties": {
                                        "root": {"type": "string"},
                                        "action": {
                                            "enum": [
                                                "packet",
                                                "changes",
                                                "rules",
                                                "commitments",
                                                "tasks",
                                            ]
                                        },
                                        "assignee": {"type": "string"},
                                        "since": {"type": "integer"},
                                        "max_results": {"type": "integer"},
                                        "query": {"type": "string"},
                                    },
                                },
                            },
                            {
                                "name": "continuity_resume",
                                "description": "读取有界恢复包并绑定本 MCP Session 的项目根；全局插件首次调用需传绝对路径 / Read the bounded packet and bind this MCP session to the project root; use an absolute path for the first global-plugin call.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1}
                                    },
                                },
                            },
                            {
                                "name": "continuity_todo_compile",
                                "description": "将多事项用户意图编译为有序本地 TodoQueue；不写 State、不授予外部效果权限 / Compile a multi-item intent into an ordered local TodoQueue without State or external-effect authority.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "prompt"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "prompt": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 12000,
                                        },
                                        "master_path": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "master_section": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_todo_list",
                                "description": "读取当前项目 TodoQueue；只读 State 仍允许使用 / Read the current project TodoQueue; independent of read-only State.",
                                "annotations": _READ_ONLY_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1}
                                    },
                                },
                            },
                            {
                                "name": "continuity_todo_complete",
                                "description": "完成当前 TodoQueue 项并自动激活下一项；只写本地侧车 / Complete the active TodoQueue item and advance locally.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "item_id"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "item_id": {"type": "string", "minLength": 1},
                                        "result": {"type": "string", "maxLength": 2048},
                                    },
                                },
                            },
                            {
                                "name": "continuity_todo_block",
                                "description": "记录 TodoQueue 当前项的真实 blocker；只写本地侧车 / Record a real TodoQueue blocker locally.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "item_id", "reason"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "item_id": {"type": "string", "minLength": 1},
                                        "reason": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 2048,
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_autorun",
                                "description": "从已验证 checkpoint 继续当前 Work；同一 checkpoint 幂等，lease 临近或过期时按受控路径续租或换签 / Continue the current Work from a verified checkpoint; idempotent per checkpoint with controlled heartbeat or reclaim.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1}
                                    },
                                },
                            },
                            {
                                "name": "continuity_checkpoint",
                                "description": "创建或验证 immutable checkpoint；本 MCP Session 须先调用 continuity_resume / Create or verify a checkpoint after continuity_resume binds this MCP session.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["root", "action"],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "action": {"enum": ["create", "verify"]},
                                    },
                                },
                            },
                            {
                                "name": "continuity_work_complete",
                                "description": "用 checkpoint-bound evidence 完成 Work 并释放 claim；须先调用 continuity_resume / Complete Work and release its claim after continuity_resume binds this MCP session.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": [
                                        "root",
                                        "work_id",
                                        "claim_id",
                                        "actor_ref",
                                        "evidence_files",
                                    ],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "work_id": {"type": "string", "minLength": 1},
                                        "claim_id": {"type": "string", "minLength": 1},
                                        "actor_ref": {"type": "string", "minLength": 1},
                                        "evidence_files": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 32,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_work_transition",
                                "description": "完成当前依赖 Work，并在单一 State 事件中释放 claim、解析依赖 blocker、激活预声明 return point、签发新 claim 和刷新 checkpoint / Complete the active dependency and atomically return to its predeclared Work with a fresh claim and checkpoint.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": [
                                        "root",
                                        "work_id",
                                        "claim_id",
                                        "actor_ref",
                                        "return_work_id",
                                        "successor_claim_id",
                                        "successor_scope",
                                        "resolved_blocker_id",
                                        "workspace_root",
                                        "expected_head",
                                        "evidence_files",
                                    ],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "work_id": {"type": "string", "minLength": 1},
                                        "claim_id": {"type": "string", "minLength": 1},
                                        "actor_ref": {"type": "string", "minLength": 1},
                                        "return_work_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "successor_claim_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "successor_scope": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 128,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                        "resolved_blocker_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "remaining_blocker_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "remaining_blocker_reason": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "workspace_root": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "expected_head": {
                                            "type": "string",
                                            "pattern": "^[0-9a-f]{40}$",
                                        },
                                        "expected_ref": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "evidence_files": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 32,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_work_activate",
                                "description": "添加并认领下一个 source-bound Work；须先调用 continuity_resume / Add and claim the next Work after continuity_resume binds this MCP session.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": [
                                        "root",
                                        "work_id",
                                        "work_title",
                                        "owner_ref",
                                        "claim_id",
                                        "scope",
                                    ],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "work_id": {"type": "string", "minLength": 1},
                                        "work_title": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "owner_ref": {"type": "string", "minLength": 1},
                                        "claim_id": {"type": "string", "minLength": 1},
                                        "scope": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 128,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                        "execution_class": {
                                            "enum": ["standard", "delivery"]
                                        },
                                        "source_ref": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "predecessor_work_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "implementation_evidence_ids": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 32,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                        "workspace_id": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "workspace_root": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "expected_head": {
                                            "type": "string",
                                            "pattern": "^[0-9a-f]{40}$",
                                        },
                                        "expected_ref": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "allow_effects": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 16,
                                            "items": {"type": "string", "minLength": 1},
                                        },
                                    },
                                },
                            },
                            {
                                "name": "continuity_claim_recover",
                                "description": "续租或恢复 claim，并在同一调用内受控刷新已变更的 canonical source 与 checkpoint；失败时仅 State 同步待恢复，普通项目工作继续 / Heartbeat or reclaim and, when narrowly authorized, refresh changed canonical sources and the checkpoint in one call; failure never blocks ordinary project work.",
                                "annotations": _LOCAL_WRITE_ANNOTATIONS,
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": [
                                        "root",
                                        "action",
                                        "claim_id",
                                        "actor_ref",
                                    ],
                                    "properties": {
                                        "root": {"type": "string", "minLength": 1},
                                        "action": {"enum": ["heartbeat", "reclaim"]},
                                        "claim_id": {"type": "string", "minLength": 1},
                                        "new_claim_id": {"type": ["string", "null"]},
                                        "actor_ref": {"type": "string", "minLength": 1},
                                        "lease_ttl_ms": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "maximum": 604800000,
                                        },
                                    },
                                },
                            },
                        ]
                    )) if _offered(tool, offers_app_tools)] + [lookup_tool()]
                },
            )
        elif method == "tools/call":
            params = request.get("params", {})
            if not isinstance(params, dict):
                _error(request_id, -32602, "params must be an object")
                continue
            tool_name = params.get("name")
            if tool_name == "continuity_context_lookup":
                try:
                    answer = lookup_in_child(params.get("arguments", {}))
                except Exception as exc:
                    _tool_error(request_id, exc, error_type=type(exc).__name__)
                    continue
                if "error" in answer:
                    _error(request_id, answer["error"]["code"], answer["error"]["message"])
                else:
                    _reply(request_id, answer["result"])
                continue
            if isinstance(tool_name, str) and tool_name in answer_ui.TOOL_NAMES:
                if tool_name != answer_ui.PRESENT_TOOL and not offers_app_tools:
                    _tool_error(
                        request_id,
                        "only the answer view may call this tool, and only in a client that hides it from the model",
                        failed_gate="apps_capability_required",
                    )
                    continue
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict):
                    _error(request_id, -32602, "arguments must be an object")
                    continue
                try:
                    client = (initialize_params or {}).get("clientInfo")
                    _reply(request_id, answer_ui.call(tool_name, arguments, apps=offers_app_tools, client=client))
                except Exception as exc:  # the page shows its fallback; the server stays up
                    _tool_error(request_id, exc, error_type=type(exc).__name__)
                continue
            if isinstance(tool_name, str) and tool_name in AGENT_TOOLS:
                if _app_only(AGENT_TOOLS[tool_name].meta) and not offers_app_tools:
                    _tool_error(
                        request_id,
                        "only the owner's page may call this tool, and only in a client that hides it from the model",
                        failed_gate="apps_capability_required",
                    )
                    continue
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict):
                    _error(request_id, -32602, "arguments must be an object")
                    continue
                try:
                    requested = dict(arguments)
                    reply = agent_result(tool_name, arguments)
                    if not offers_app_tools and tool_name in _OWNER_VIEW_TOOLS:
                        reply = _owner_text(tool_name, requested, reply)
                    _reply(request_id, reply)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    _tool_error(request_id, exc, error_type=type(exc).__name__)
                continue
            if isinstance(tool_name, str) and tool_name in {
                *_PLAN_ALIASES,
                "continuity_plan",
                "continuity_help",
            }:
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict):
                    _error(request_id, -32602, "arguments must be an object")
                    continue
                try:
                    result = handle_tool(tool_name, arguments)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    _tool_error(
                        request_id,
                        exc,
                        error_type=type(exc).__name__,
                    )
                    continue
                _reply(request_id, result)
                continue
            if tool_name not in {
                "continuity_inspect",
                "continuity_collaboration_packet",
                "continuity_collaboration",
                "continuity_inbox",
                "continuity_todo_compile",
                "continuity_todo_list",
                "continuity_todo_complete",
                "continuity_todo_block",
                "continuity_resume",
                "continuity_autorun",
                "continuity_checkpoint",
                "continuity_work_complete",
                "continuity_work_transition",
                "continuity_work_activate",
                "continuity_claim_recover",
            }:
                _error(request_id, -32602, "unknown tool")
                continue
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                _error(request_id, -32602, "arguments must be an object")
                continue
            root = arguments.get("root")
            if not isinstance(root, str) or not root:
                _error(request_id, -32602, "root is required")
                continue
            requested_root = _requested_root(root, active_root)
            if requested_root is None and tool_name in {
                "continuity_collaboration_packet",
                "continuity_collaboration",
                "continuity_inbox",
            }:
                candidate = Path(root).expanduser().resolve()
                if resolve_project(candidate) is not None:
                    requested_root = candidate
            if requested_root is None:
                _error(
                    request_id,
                    -32000,
                    "root does not match this MCP session project",
                )
                continue
            root_key = str(requested_root)
            if (
                tool_name
                not in {
                    "continuity_inspect",
                    "continuity_collaboration_packet",
                    "continuity_collaboration",
                    "continuity_inbox",
                    "continuity_todo_compile",
                    "continuity_todo_list",
                    "continuity_todo_complete",
                    "continuity_todo_block",
                    "continuity_resume",
                }
                and root_key not in session_roots
            ):
                _error(
                    request_id,
                    -32001,
                    "session binding is unavailable; call continuity_resume first",
                )
                continue
            canonical_root = root_key
            if tool_name in {
                "continuity_todo_compile",
                "continuity_todo_list",
                "continuity_todo_complete",
                "continuity_todo_block",
            }:
                try:
                    if tool_name == "continuity_todo_compile":
                        value = compile_queue(
                            requested_root,
                            str(arguments.get("prompt") or ""),
                            master_path=arguments.get("master_path"),
                            master_section=arguments.get("master_section"),
                        )
                        value = value or {"status": "no-multi-item-intent"}
                    elif tool_name == "continuity_todo_list":
                        value = load_queue(requested_root) or {"status": "empty"}
                    elif tool_name == "continuity_todo_complete":
                        value = complete_item(
                            requested_root,
                            str(arguments.get("item_id") or ""),
                            result=arguments.get("result"),
                        )
                    else:
                        value = block_item(
                            requested_root,
                            str(arguments.get("item_id") or ""),
                            str(arguments.get("reason") or ""),
                        )
                except (IntentTodoError, TypeError, ValueError) as exc:
                    _tool_error(
                        request_id,
                        exc,
                        failed_gate="todo_invalid",
                        error_type=type(exc).__name__,
                    )
                    continue
                _reply(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    value, ensure_ascii=False, sort_keys=True
                                ),
                            }
                        ],
                        "structuredContent": value,
                    },
                )
                continue
            try:
                probe = probes.get(root_key)
                if probe is None:
                    probe = _load_session_probe(requested_root)
                    probes[root_key] = probe
            except PolicyConfigError:
                _tool_error(
                    request_id,
                    "Continuity policy is invalid; State tools are unavailable but ordinary project work remains allowed",
                    failed_gate="policy_invalid",
                )
                continue
            binding = (
                None
                if tool_name
                in {
                    "continuity_inspect",
                    "continuity_collaboration_packet",
                    "continuity_resume",
                }
                else session_bindings.get(root_key)
            )
            if tool_name == "continuity_collaboration":
                project = resolve_project(requested_root)
                if project is None:
                    _tool_error(
                        request_id,
                        "project is not registered",
                        failed_gate="project_not_registered",
                    )
                    continue
                action = arguments.get("action")
                try:
                    if action == "packet":
                        value = compose_safe_collaboration_packet(
                            None,
                            project_id=project["project_id"],
                            query=str(arguments.get("query") or "")[:4096],
                            assignee=arguments.get("assignee"),
                        )
                    elif action == "changes":
                        value = list_changes(
                            None,
                            project_id=project["project_id"],
                            since=int(arguments.get("since") or 0),
                            max_results=int(arguments.get("max_results") or 50),
                        )
                    elif action == "rules":
                        value = list_rules(None, project_id=project["project_id"])
                    elif action == "commitments":
                        value = list_commitments(None, project_id=project["project_id"])
                    elif action == "tasks":
                        value = list_tasks(
                            None,
                            project_id=project["project_id"],
                            query=arguments.get("query"),
                            max_results=int(arguments.get("max_results") or 50),
                        )
                    else:
                        raise ValueError("action is unsupported")
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    _tool_error(
                        request_id,
                        exc,
                        failed_gate="collaboration_invalid",
                        error_type=type(exc).__name__,
                    )
                    continue
                _reply(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    value, ensure_ascii=False, sort_keys=True
                                ),
                            }
                        ],
                        "structuredContent": value,
                    },
                )
                continue
            if tool_name == "continuity_inbox":
                project = resolve_project(requested_root)
                if project is None:
                    _tool_error(
                        request_id,
                        "project is not registered",
                        failed_gate="project_not_registered",
                    )
                    continue
                try:
                    recipient = arguments.get("recipient")
                    if not isinstance(recipient, str) or not recipient:
                        raise ValueError("recipient is required")
                    common = {
                        "project_id": project["project_id"],
                        "recipient": recipient,
                    }
                    action = arguments.get("action")
                    if action == "send":
                        sender = arguments.get("sender")
                        body = arguments.get("body")
                        if not isinstance(sender, str) or not sender:
                            raise ValueError("sender is required for send")
                        if not isinstance(body, str) or not body:
                            raise ValueError("body is required for send")
                        value = send_message(
                            None,
                            **common,
                            message_id=arguments.get("message_id"),
                            sender=sender,
                            body=body,
                            task_id=arguments.get("task_id"),
                        )
                    elif action == "list":
                        value = list_messages(
                            None,
                            **common,
                            limit=int(arguments.get("limit") or 3),
                        )
                    elif action == "ack":
                        message_id = arguments.get("message_id")
                        if message_id:
                            value = acknowledge(None, **common, message_id=message_id)
                        else:
                            value = acknowledge_many(
                                None,
                                **common,
                                before=arguments.get("before"),
                                all_messages=arguments.get("all") is True,
                                limit=int(arguments.get("limit") or 1000),
                            )
                    elif action == "archive":
                        from .collaboration_inbox import archive

                        value = archive(
                            None,
                            **common,
                            before=arguments.get("before"),
                            limit=int(arguments.get("limit") or 100),
                        )
                    else:
                        raise ValueError("action must be send, list, ack or archive")
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    _tool_error(
                        request_id,
                        exc,
                        failed_gate="inbox_invalid",
                        error_type=type(exc).__name__,
                    )
                    continue
                payload = {"messages": value, "provider_execution": False}
                if action == "list":
                    warnings = retention_warnings(None, **common)
                    if warnings:
                        payload["retention_warnings"] = warnings
                    try:
                        from .controller_wake import unacknowledged_job_ends

                        job_ends = unacknowledged_job_ends(None, project["project_id"])
                    except (OSError, ValueError):
                        job_ends = []
                    if job_ends:
                        payload["unacknowledged_job_ends"] = job_ends
                        payload["unacknowledged_job_ends_count"] = len(job_ends)
                if action == "send":
                    payload["message_id"] = value["message_id"]
                _reply(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    payload, ensure_ascii=False, sort_keys=True
                                ),
                            }
                        ],
                        "structuredContent": payload,
                    },
                )
                continue
            if tool_name == "continuity_collaboration_packet":
                project = resolve_project(requested_root)
                if project is None:
                    _tool_error(
                        request_id,
                        "project is not registered",
                        failed_gate="project_not_registered",
                    )
                    continue
                try:
                    packet = compose_safe_collaboration_packet(
                        None,
                        project_id=project["project_id"],
                        query=str(arguments.get("query") or "")[:4096],
                        assignee=(
                            str(arguments["assignee"])
                            if arguments.get("assignee") is not None
                            else None
                        ),
                    )
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    _tool_error(
                        request_id,
                        exc,
                        failed_gate="packet_invalid",
                        error_type=type(exc).__name__,
                    )
                    continue
                _reply(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    packet, ensure_ascii=False, sort_keys=True
                                ),
                            }
                        ],
                        "structuredContent": packet,
                    },
                )
                continue
            checkpoint_create = (
                tool_name == "continuity_checkpoint"
                and arguments.get("action") == "create"
            )
            authority_write = tool_name in {
                "continuity_autorun",
                "continuity_work_complete",
                "continuity_work_transition",
                "continuity_work_activate",
                "continuity_claim_recover",
            }
            if checkpoint_create or authority_write:
                refresh_started = time.perf_counter()
                binding = _binding(requested_root)
                probe.record_call(
                    "continuity_binding_refresh",
                    duration_ms=(time.perf_counter() - refresh_started) * 1000,
                    success=binding is not None,
                )
                if binding is None:
                    session_bindings.pop(root_key, None)
                else:
                    session_bindings[root_key] = binding
            command = _cli_command("resume", "--root", canonical_root)
            if tool_name == "continuity_inspect":
                command = _cli_command("inspect", "--root", canonical_root)
            elif tool_name == "continuity_autorun":
                if _write_binding_error(request_id, binding=binding):
                    continue
                command = _cli_command(
                    "autorun",
                    "--root",
                    canonical_root,
                    "--session-id",
                    "mcp-" + hashlib.sha256(canonical_root.encode()).hexdigest()[:32],
                )
            elif tool_name == "continuity_checkpoint":
                action = arguments.get("action")
                if action not in {"create", "verify"}:
                    _error(request_id, -32602, "action must be create or verify")
                    continue
                if action == "create" and _write_binding_error(
                    request_id, binding=binding
                ):
                    continue
                command = _cli_command(
                    "checkpoint",
                    action,
                    "--root",
                    canonical_root,
                )
            elif tool_name == "continuity_work_complete":
                work_id = arguments.get("work_id")
                claim_id = arguments.get("claim_id")
                actor_ref = arguments.get("actor_ref")
                evidence_files = arguments.get("evidence_files")
                if (
                    not all(
                        isinstance(value, str) and value
                        for value in (work_id, claim_id, actor_ref)
                    )
                    or not isinstance(evidence_files, list)
                    or not evidence_files
                    or len(evidence_files) > 32
                    or any(
                        not isinstance(value, str) or not value
                        for value in evidence_files
                    )
                ):
                    _error(request_id, -32602, "completion arguments are invalid")
                    continue
                if _write_binding_error(
                    request_id,
                    binding=binding,
                    actor_ref=actor_ref,
                    claim_id=claim_id,
                    work_id=work_id,
                ):
                    continue
                command = _cli_command(
                    "work",
                    "complete",
                    "--root",
                    canonical_root,
                    "--work-id",
                    work_id,
                    "--claim-id",
                    claim_id,
                    "--actor-ref",
                    actor_ref,
                )
                for evidence_file in evidence_files:
                    command.extend(["--evidence-file", evidence_file])
            elif tool_name == "continuity_work_transition":
                required = (
                    "work_id",
                    "claim_id",
                    "actor_ref",
                    "return_work_id",
                    "successor_claim_id",
                    "resolved_blocker_id",
                    "workspace_root",
                    "expected_head",
                )
                values = {field: arguments.get(field) for field in required}
                scopes = arguments.get("successor_scope")
                evidence_files = arguments.get("evidence_files")
                remaining_id = arguments.get("remaining_blocker_id")
                remaining_reason = arguments.get("remaining_blocker_reason")
                expected_ref = arguments.get("expected_ref")
                if (
                    any(
                        not isinstance(value, str) or not value
                        for value in values.values()
                    )
                    or not isinstance(scopes, list)
                    or not scopes
                    or len(scopes) > 128
                    or any(not isinstance(value, str) or not value for value in scopes)
                    or not isinstance(evidence_files, list)
                    or not evidence_files
                    or len(evidence_files) > 32
                    or any(
                        not isinstance(value, str) or not value
                        for value in evidence_files
                    )
                    or (remaining_id is None) != (remaining_reason is None)
                    or (remaining_id is not None and not isinstance(remaining_id, str))
                    or (
                        remaining_reason is not None
                        and not isinstance(remaining_reason, str)
                    )
                    or (expected_ref is not None and not isinstance(expected_ref, str))
                ):
                    _error(request_id, -32602, "transition arguments are invalid")
                    continue
                if _write_transition_binding_error(
                    request_id,
                    binding=binding,
                    actor_ref=values["actor_ref"],
                    work_id=values["work_id"],
                    claim_id=values["claim_id"],
                    return_work_id=values["return_work_id"],
                    successor_claim_id=values["successor_claim_id"],
                ):
                    continue
                command = _cli_command(
                    "work",
                    "transition",
                    "--root",
                    canonical_root,
                    "--work-id",
                    values["work_id"],
                    "--claim-id",
                    values["claim_id"],
                    "--actor-ref",
                    values["actor_ref"],
                    "--return-work-id",
                    values["return_work_id"],
                    "--successor-claim-id",
                    values["successor_claim_id"],
                    "--resolved-blocker-id",
                    values["resolved_blocker_id"],
                    "--workspace-root",
                    values["workspace_root"],
                    "--expected-head",
                    values["expected_head"],
                )
                for scope_ref in scopes:
                    command.extend(["--successor-scope", scope_ref])
                if remaining_id is not None:
                    command.extend(["--remaining-blocker-id", remaining_id])
                    command.extend(["--remaining-blocker-reason", remaining_reason])
                if expected_ref is not None:
                    command.extend(["--expected-ref", expected_ref])
                for evidence_file in evidence_files:
                    command.extend(["--evidence-file", evidence_file])
            elif tool_name == "continuity_work_activate":
                required = ("work_id", "work_title", "owner_ref", "claim_id")
                values = [arguments.get(field) for field in required]
                scope = arguments.get("scope")
                execution_class = arguments.get("execution_class", "standard")
                source_ref = arguments.get("source_ref")
                predecessor_work_id = arguments.get("predecessor_work_id")
                evidence_ids = arguments.get("implementation_evidence_ids")
                workspace_id = arguments.get("workspace_id")
                workspace_root = arguments.get("workspace_root")
                expected_head = arguments.get("expected_head")
                expected_ref = arguments.get("expected_ref")
                allow_effects = arguments.get("allow_effects")
                allowed_fields = {
                    "root",
                    *required,
                    "scope",
                    "execution_class",
                    "source_ref",
                    "predecessor_work_id",
                    "implementation_evidence_ids",
                    "workspace_id",
                    "workspace_root",
                    "expected_head",
                    "expected_ref",
                    "allow_effects",
                }
                delivery_values = (
                    source_ref,
                    predecessor_work_id,
                    evidence_ids,
                    workspace_id,
                    workspace_root,
                    expected_head,
                    expected_ref,
                    allow_effects,
                )
                activation_diagnostics = []
                unknown_fields = sorted(set(arguments) - allowed_fields)
                if unknown_fields:
                    activation_diagnostics.append(
                        {
                            "field": "arguments",
                            "reason": "unknown_fields",
                            "value": unknown_fields,
                        }
                    )
                missing_base = [
                    field
                    for field, value in zip(required, values)
                    if not isinstance(value, str) or not value
                ]
                if missing_base:
                    activation_diagnostics.extend(
                        {"field": field, "reason": "required_non_empty"}
                        for field in missing_base
                    )
                if not isinstance(scope, list) or not scope:
                    activation_diagnostics.append(
                        {"field": "scope", "reason": "non_empty_array"}
                    )
                elif len(scope) > 128 or any(
                    not isinstance(value, str) or not value for value in scope
                ):
                    activation_diagnostics.append(
                        {
                            "field": "scope",
                            "reason": "array_of_non_empty_strings_max_128",
                        }
                    )
                if execution_class not in {"standard", "delivery"}:
                    activation_diagnostics.append(
                        {"field": "execution_class", "reason": "standard_or_delivery"}
                    )
                elif execution_class == "standard":
                    present = [
                        field
                        for field, value in zip(
                            (
                                "source_ref",
                                "predecessor_work_id",
                                "implementation_evidence_ids",
                                "workspace_id",
                                "workspace_root",
                                "expected_head",
                                "expected_ref",
                                "allow_effects",
                            ),
                            delivery_values,
                        )
                        if value is not None
                    ]
                    if present:
                        activation_diagnostics.append(
                            {
                                "field": "execution_class",
                                "reason": "standard_forbids_delivery_fields",
                                "present": present,
                            }
                        )
                else:
                    for field, value in (
                        ("source_ref", source_ref),
                        ("predecessor_work_id", predecessor_work_id),
                        ("workspace_root", workspace_root),
                        ("expected_head", expected_head),
                        ("allow_effects", allow_effects),
                    ):
                        if value is None or value == "" or value == []:
                            activation_diagnostics.append(
                                {"field": field, "reason": "required_for_delivery"}
                            )
                    if isinstance(expected_head, str) and (
                        len(expected_head) != 40
                        or any(
                            character not in "0123456789abcdef"
                            for character in expected_head
                        )
                    ):
                        activation_diagnostics.append(
                            {
                                "field": "expected_head",
                                "reason": "40_lowercase_hex_characters",
                            }
                        )
                    if evidence_ids is not None and (
                        not isinstance(evidence_ids, list)
                        or not evidence_ids
                        or len(evidence_ids) > 32
                        or any(
                            not isinstance(value, str) or not value
                            for value in evidence_ids
                        )
                    ):
                        activation_diagnostics.append(
                            {
                                "field": "implementation_evidence_ids",
                                "reason": "non_empty_array_max_32",
                            }
                        )
                    if allow_effects is not None and (
                        not isinstance(allow_effects, list)
                        or not allow_effects
                        or len(allow_effects) > 16
                        or any(
                            not isinstance(value, str) or not value
                            for value in allow_effects
                        )
                    ):
                        activation_diagnostics.append(
                            {
                                "field": "allow_effects",
                                "reason": "non_empty_array_max_16",
                            }
                        )
                if (
                    activation_diagnostics
                    or set(arguments) - allowed_fields
                    or any(not isinstance(value, str) or not value for value in values)
                    or not isinstance(scope, list)
                    or not scope
                    or len(scope) > 128
                    or any(not isinstance(value, str) or not value for value in scope)
                    or execution_class not in {"standard", "delivery"}
                    or (
                        execution_class == "standard"
                        and any(value is not None for value in delivery_values)
                    )
                    or (
                        execution_class == "delivery"
                        and (
                            not isinstance(source_ref, str)
                            or not source_ref
                            or not isinstance(predecessor_work_id, str)
                            or not predecessor_work_id
                            or not isinstance(evidence_ids, list)
                            or not evidence_ids
                            or len(evidence_ids) > 32
                            or any(
                                not isinstance(value, str) or not value
                                for value in evidence_ids
                            )
                            or (
                                workspace_id is not None
                                and (
                                    not isinstance(workspace_id, str)
                                    or not workspace_id
                                )
                            )
                            or not isinstance(workspace_root, str)
                            or not workspace_root
                            or not isinstance(expected_head, str)
                            or len(expected_head) != 40
                            or any(
                                character not in "0123456789abcdef"
                                for character in expected_head
                            )
                            or (
                                expected_ref is not None
                                and (
                                    not isinstance(expected_ref, str)
                                    or not expected_ref
                                )
                            )
                            or not isinstance(allow_effects, list)
                            or not allow_effects
                            or len(allow_effects) > 16
                            or any(
                                not isinstance(value, str) or not value
                                for value in allow_effects
                            )
                        )
                    )
                ):
                    _error(
                        request_id,
                        -32602,
                        "activation arguments are invalid: "
                        + json.dumps(
                            {"invalid_fields": activation_diagnostics},
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    )
                    continue
                if _write_activation_binding_error(
                    request_id,
                    binding=binding,
                ):
                    continue
                command = _cli_command(
                    "work",
                    "activate",
                    "--root",
                    canonical_root,
                    "--work-id",
                    arguments["work_id"],
                    "--work-title",
                    arguments["work_title"],
                    "--owner-ref",
                    arguments["owner_ref"],
                    "--claim-id",
                    arguments["claim_id"],
                    "--execution-class",
                    execution_class,
                )
                for scope_ref in scope:
                    command.extend(["--scope", scope_ref])
                if execution_class == "delivery":
                    command.extend(["--source-ref", source_ref])
                    command.extend(["--predecessor-work-id", predecessor_work_id])
                    for evidence_id in evidence_ids:
                        command.extend(["--implementation-evidence-id", evidence_id])
                    if workspace_id is not None:
                        command.extend(["--workspace-id", workspace_id])
                    command.extend(["--workspace-root", workspace_root])
                    command.extend(["--expected-head", expected_head])
                    if expected_ref is not None:
                        command.extend(["--expected-ref", expected_ref])
                    for effect in allow_effects:
                        command.extend(["--allow-effect", effect])
            elif tool_name == "continuity_claim_recover":
                action = arguments.get("action")
                claim_id = arguments.get("claim_id")
                actor_ref = arguments.get("actor_ref")
                new_claim_id = arguments.get("new_claim_id")
                lease_ttl_ms = arguments.get("lease_ttl_ms", 28_800_000)
                if (
                    set(arguments)
                    - {
                        "root",
                        "action",
                        "claim_id",
                        "new_claim_id",
                        "actor_ref",
                        "lease_ttl_ms",
                    }
                    or action not in {"heartbeat", "reclaim"}
                    or not isinstance(claim_id, str)
                    or not claim_id
                    or not isinstance(actor_ref, str)
                    or not actor_ref
                    or type(lease_ttl_ms) is not int
                    or lease_ttl_ms <= 0
                    or lease_ttl_ms > 604_800_000
                    or (
                        action == "reclaim"
                        and (not isinstance(new_claim_id, str) or not new_claim_id)
                    )
                    or (action == "heartbeat" and new_claim_id is not None)
                ):
                    _error(request_id, -32602, "claim recovery arguments are invalid")
                    continue
                if _claim_recovery_binding_error(
                    request_id,
                    binding=binding,
                    action=action,
                    actor_ref=actor_ref,
                    claim_id=claim_id,
                    new_claim_id=new_claim_id,
                ):
                    continue
                command = _cli_command(
                    "work",
                    "recover",
                    action,
                    "--root",
                    canonical_root,
                    "--claim-id",
                    claim_id,
                    "--actor-ref",
                    actor_ref,
                    "--lease-ttl-ms",
                    str(lease_ttl_ms),
                )
                if action == "reclaim":
                    command.extend(["--new-claim-id", new_claim_id])
            started = time.perf_counter()
            result = _run_cli_with_retry(command, requested_root)
            duration_ms = (time.perf_counter() - started) * 1000
            results = [result]
            failed = any(item.returncode != 0 for item in results)
            output = [item.stdout or item.stderr for item in results]
            text = "\n".join(item.rstrip() for item in output if item.strip())
            if not text:
                text = "operation failed" if failed else "operation completed"
            if tool_name == "continuity_resume" and not failed:
                resumed_binding = _binding_from_output(result.stdout)
                if resumed_binding is None:
                    failed = True
                    text = "Continuity resume returned an invalid recovery envelope"
                    session_roots.pop(root_key, None)
                    session_bindings.pop(root_key, None)
                else:
                    session_roots[root_key] = requested_root
                    session_bindings[root_key] = resumed_binding
                    active_root = requested_root
            probe_tool_name = tool_name
            if tool_name == "continuity_checkpoint":
                probe_tool_name = f"{tool_name}:{arguments.get('action')}"
            request_bytes = len(
                json.dumps(
                    arguments,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            response_bytes = len(text.encode("utf-8"))
            probe.record_call(
                probe_tool_name,
                duration_ms=duration_ms,
                success=not failed,
                request_bytes=request_bytes,
                response_bytes=response_bytes,
            )
            if tool_name == "continuity_resume" and probe.enabled:
                probe.boundary(
                    "resume",
                    success=not failed,
                    duration_ms=duration_ms,
                    extra={
                        "packet_bytes": response_bytes if not failed else None,
                        "duplicate_resumes": probe.duplicate_resumes,
                    },
                )
            elif checkpoint_create or authority_write:
                refresh_started = time.perf_counter()
                refreshed_binding = _binding(requested_root)
                probe.record_call(
                    "continuity_binding_refresh",
                    duration_ms=(time.perf_counter() - refresh_started) * 1000,
                    success=refreshed_binding is not None,
                )
                if refreshed_binding is None:
                    session_bindings.pop(root_key, None)
                else:
                    session_bindings[root_key] = refreshed_binding
            structured_content = None
            if not failed and tool_name in {"continuity_inspect", "continuity_resume"}:
                text = _scoped_state_result_text(text)
                try:
                    candidate = json.loads(text)
                except json.JSONDecodeError:
                    candidate = None
                if isinstance(candidate, dict) and "read_only_scope" in candidate:
                    structured_content = candidate
            result_payload = {
                "content": [{"type": "text", "text": text}],
                "isError": failed,
            }
            if structured_content is not None:
                result_payload["structuredContent"] = structured_content
            _reply(
                request_id,
                result_payload,
            )
        elif request_id is not None:
            _error(request_id, -32601, f"method not found: {method}")
    close_probes()
    atexit.unregister(close_probes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
