"""First-class MCP tools shaped around what agents actually do.

Before Alpha36 the planning MCP exposed most operations through one
``continuity_plan`` tool with a 117-value ``action`` enum and an untyped
``parameters`` object. Agents could not see which operations existed or what
they needed, so they used the CLI or nothing. This module exposes the
operations a controller or worker uses every hour as separate tools with typed
schemas generated from the CLI parser, descriptions that say when to call
them, and defaults so ``root``/``project_id`` can usually be omitted.

Every tool runs through the same CLI implementation and guards as before
(``planning_api.execute`` or the CLI ``main``), so MCP and CLI cannot drift.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

INSTRUCTIONS = """Continuity keeps task cards, worker runs, messages and handoffs durable. Prefer these tools over the CLI.

Start or resume with continuity_start. Plan multi-step work with continuity_task_add, continuity_task_update, continuity_task_list and continuity_task_show.
Dispatch with continuity_worker_dispatch (preview, then launch=true). Wait outside the model: run `continuity worker wait --project-id P --task-id T` as a background shell task, then read continuity_worker_report. continuity_events_wait checks once; never call it in a loop, each call re-reads your whole context.
Use continuity_progress during work, continuity_report_final when done, continuity_review_request for review, and continuity_inbox for messages. Ask owner decisions with continuity_ask_owner.
Before handoff or compaction use continuity_handoff_write, then continuity_handoff_show. Find code with grep or continuity_context_lookup.
project_id and identity default from the environment. Every tool returns `next` with the usual follow-up call."""


@dataclass
class AgentTool:
    name: str
    description: str
    operation: str | None = None
    defaults: dict = field(default_factory=dict)
    required: tuple[str, ...] | None = None
    hidden: tuple[str, ...] = ()
    # Parameters shown in the schema. Tool definitions are sent with every
    # model request on many hosts, so only everyday parameters are listed;
    # rarer ones remain reachable through continuity_plan.
    params: tuple[str, ...] | None = None
    read_only: bool = False
    roles: tuple[str, ...] = ("controller", "worker")
    title: str | None = None
    meta: dict | None = None


_SCOPE_KEYS = {"help", "root", "project_id", "data_root", "format", "max_output_bytes"}

TOOLS: list[AgentTool] = [
    AgentTool(
        "continuity_start",
        "Use at the start of a session, after compaction, or when you receive an assignment: returns your cards, unread messages for you, and recent changes in one call.",
        read_only=True,
    ),
    AgentTool(
        "continuity_task_add",
        "Use for multi-step work, another agent, or work that must outlive this session: creates a task card. `body` (or state-host `body_file`) = what to do, scope, how to check it.",
        "task.add",
        params=("task_id", "title", "body", "body_file", "assignee", "priority", "lane_id", "mode", "objective", "next_action", "exit_criterion", "dependency", "allowed_file", "worktree", "branch"),
        defaults={
            "lane_id": "main",
            "mode": "patch",
            "priority": "p1",
            "next_action": "Read the card body and start",
            "exit_criterion": [
                "Report what changed, how it was checked, and what was not checked"
            ],
        },
        required=("task_id", "title"),
        hidden=("operation_id", "expected_remote_revision", "pr"),
    ),
    AgentTool(
        "continuity_task_update",
        "Use to update a card. Omit status to keep it.",
        "task.update",
        params=("task_id", "status", "next_action", "assignee", "body", "title", "priority", "blocked_reason", "result", "branch", "commit", "report_file", "dependency", "worktree", "unassign"),
        required=("task_id",),
        hidden=("operation_id", "expected_remote_revision", "batch"),
    ),
    AgentTool(
        "continuity_task_close",
        "Use to close one card with a stale, duplicate, wont-do, or obsolete reason. Stop running cards first.",
        "task.close",
        params=("task_id", "kind", "reason"),
        required=("task_id", "kind", "reason"),
    ),
    AgentTool(
        "continuity_task_show",
        "Use to read a card. Set include_report for its report.",
        "task.show",
        required=("task_id",),
        read_only=True,
    ),
    AgentTool(
        "continuity_task_list",
        "Use to filter cards. Open only unless all=true.",
        "task.list",
        params=("status", "assignee", "lane_id", "query", "all", "dependencies_ready", "max_results", "cursor"),
        defaults={"summary": True},
        read_only=True,
    ),
    AgentTool(
        "continuity_handoff_write",
        "Use before compaction, before you stop, or when you hand the project to another controller: records the plan, next action and open decisions.",
        "handoff.write",
        params=("plan", "next_action", "pending", "batch_id"),
        required=("plan", "next_action"),
        hidden=("capture_member",),
    ),
    AgentTool(
        "continuity_handoff_show",
        "Use when you take over a project or resume after compaction: shows the controller plan, pending decisions and what changed since.",
        "handoff.show",
        read_only=True,
    ),
    AgentTool(
        "continuity_worker_dispatch",
        "Use to send a card to a worker; title+body create the card first. Previews unless launch=true (starts it in the background).",
        "worker.dispatch",
        params=("task_id", "title", "body", "model", "effort", "assignee", "reassign", "batch", "fallback_model", "timeout_seconds", "idle_timeout_seconds", "continuation", "enqueue", "priority"),
        required=("task_id",),
        hidden=(
            "dry_run",
            "background",
            "resume_job",
        ),
    ),
    AgentTool(
        "continuity_worker_handoff",
        "Use to move a card to another model (resume cannot change model): the new worker gets the checkout, branch/HEAD, uncommitted changes and last report. Previews unless launch=true.",
        "worker.handoff",
        params=("task_id", "to_model", "continuation", "reason"),
        required=("task_id", "to_model"),
        hidden=("dry_run", "background"),
        roles=("controller",),
    ),
    AgentTool(
        "continuity_worker_jobs",
        "Use to list worker runs that are running or have ended (status=running|ended|failed…).",
        "worker.jobs",
        read_only=True,
    ),
    AgentTool(
        "continuity_worker_report",
        "Use after a worker ends to read its report for a card. Returns the first 2 KB, the headings with their offsets, the total size and next_offset_chars; pass offset to read further, or full=true for everything.",
        "worker.report",
        required=("task_id",),
        read_only=True,
    ),
    AgentTool(
        "continuity_events_wait",
        "Use once to read worker status changes from a cursor; wait up to 50 seconds for new changes and persist the consumer cursor across restarts. Long waits use worker wait.",
        read_only=True,
        roles=("controller",),
    ),
    AgentTool(
        "continuity_progress",
        "Use at milestones while working on a card: records the next step so a dispatcher or successor can see where you are.",
        roles=("worker",),
    ),
    AgentTool(
        "continuity_report_final",
        "Use when you finish a card: saves your report, records commits and checks, marks the card ready for review and messages the dispatcher. Call this instead of writing report files by hand.",
        roles=("worker",),
    ),
    AgentTool(
        "continuity_ask_owner",
        "Ask the owner; worker questions route to the controller by default. Answers require question_id, answer and answered_by.",
        params=("question", "options", "recommended", "resume_on_answer", "task_id", "assignee", "images", "supersedes", "question_id", "answer", "answered_by"),
        # The owner sees the question in the panel at once, not only when a
        # controller remembers to open it.
        meta={"ui": {"resourceUri": "ui://continuity/status-panel.html", "visibility": ["model", "app"]}},
    ),
    AgentTool(
        "continuity_panel_data",
        "Read-only data for the Continuity owner panel. Use view=home, job, or registered question image.",
        read_only=True,
        meta={"ui": {"visibility": ["app"]}},
    ),
    AgentTool(
        "continuity_panel_answer",
        "Answer an open owner question in the panel; the host must confirm the action.",
        title="Send this answer",
        meta={"ui": {"visibility": ["app"]}},
    ),
    AgentTool(
        "continuity_owner_questions",
        "Use to see questions waiting for the owner, or past answers.",
        read_only=True,
    ),
    AgentTool(
        "continuity_remember",
        "Use to record (id revises) the owner's decisions, designs, promises and facts. quote = their exact words.",
        roles=("controller",),
    ),
    AgentTool(
        "continuity_review_request",
        "Use to ask for a review of a finished card: opens a review card bound to its current commit; once per commit unless force_new.",
    ),
    AgentTool(
        "continuity_status_panel",
        "Use when the owner asks how things stand: opens a page with open questions, work and quota for all projects.",
        read_only=True,
        title="Status Panel",
        meta={
            "ui": {
                "resourceUri": "ui://continuity/status-panel.html",
                "visibility": ["model", "app"],
            },
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Continuity"},
                    {"type": "global", "title": "Continuity"},
                ]
            },
        },
    ),
]
BY_NAME = {tool.name: tool for tool in TOOLS}

# Operations outside the planning allowlist that these tools may run, with argv.
CLI_OPERATIONS = {
    "worker.dispatch": ("dispatch",),
    "worker.handoff": ("worker", "handoff"),
    "worker.jobs": ("worker", "jobs"),
    "worker.report": ("worker", "report"),
}


# --- Schemas ----------------------------------------------------------------


def _parser(operation: str) -> argparse.ArgumentParser:
    from .cli import build_branch_parser
    from .planning_api import OPERATIONS

    argv = CLI_OPERATIONS.get(operation) or OPERATIONS[operation]
    parser = build_branch_parser(argv)
    for part in argv:
        group = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        parser = group.choices[part]
    return parser


def _property(action: argparse.Action) -> dict:
    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        schema: dict = {"type": "boolean"}
    elif action.type is int:
        schema = {"type": "integer"}
    elif action.type is float:
        schema = {"type": "number"}
    else:
        schema = {"type": "string"}
    if action.choices is not None:
        schema["enum"] = list(action.choices)
    if isinstance(action, argparse._AppendAction):
        schema = {"type": "array", "items": schema}
    if action.help and action.help != argparse.SUPPRESS and len(action.help) <= 90:
        schema["description"] = action.help
    return schema


_COMMON = {
    "project_id": {"type": "string"},
}
# JSON output matters only where callers post-process results.
_FORMAT_TOOLS = {"continuity_task_show", "continuity_task_list", "continuity_worker_jobs"}

_COMPOSITE_SCHEMAS = {
    "continuity_start": {
        "assignee": {"type": "string", "description": "Your stable name; defaults to CONTINUITY_ASSIGNEE."},
        "task_id": {"type": "string", "description": "Your current card; defaults to CONTINUITY_TASK_ID."},
    },
    "continuity_events_wait": {
        "project_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Projects to watch; defaults to every registered project.",
        },
        "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": 50, "default": 30},
        "wait": {"type": "number", "minimum": 0, "maximum": 50},
        "max_events": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        "since": {"type": "string"},
        "consumer": {"type": "string"},
        "include_progress": {"type": "boolean", "default": False, "description": "Also return heartbeats."},
        "member": {"type": "string", "description": "Whose read position to use; defaults to CONTINUITY_ASSIGNEE or 'controller'."},
        "restart_from_now": {"type": "boolean", "default": False, "description": "Forget the saved position and only wait for new events."},
    },
    "continuity_progress": {
        "task_id": {"type": "string", "description": "Defaults to CONTINUITY_TASK_ID."},
        "assignee": {"type": "string", "description": "Your stable name when CONTINUITY_ASSIGNEE is not set."},
        "note": {"type": "string", "maxLength": 2000, "description": "Where you are and what comes next."},
    },
    "continuity_report_final": {
        "task_id": {"type": "string", "description": "Defaults to CONTINUITY_TASK_ID."},
        "summary": {"type": "string", "maxLength": 60000, "description": "What changed, why, surprises."},
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "command": {"type": "string"},
                    "status": {"enum": ["pass", "fail", "not-run"]},
                    "result": {"type": "string"},
                    "required": {"type": "boolean", "default": True},
                },
                "required": ["name", "command", "status", "result"],
            },
            "description": "Checks run and results.",
        },
        "unverified": {"type": "array", "items": {"type": "string"}, "description": "Not checked."},
        "branch": {"type": "string"},
        "commit": {"type": "string", "description": "Final commit SHA for the card."},
        "base": {"type": "string", "description": "Starting commit."},
        "status": {"enum": ["ready-for-review", "blocked", "completed"], "default": "ready-for-review"},
        "notify": {"type": "string", "description": "Who to message; defaults to CONTINUITY_CONTROLLER. Empty string to skip."},
        "assignee": {"type": "string", "description": "Your stable name when CONTINUITY_ASSIGNEE is not set."},
    },
    "continuity_ask_owner": {
        "question": {"type": "string", "maxLength": 1000, "description": "Enough context to answer from a phone."},
        "options": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 6},
        "recommended": {"type": "string", "maxLength": 60, "description": "One of the options."},
        "resume_on_answer": {"type": "boolean", "description": "The answer should wake you."},
        "task_id": {"type": "string"},
        "assignee": {"type": "string", "description": "If CONTINUITY_ASSIGNEE is unset."},
        "images": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["path", "caption"], "properties": {"path": {"type": "string"}, "caption": {"type": "string", "maxLength": 120}, "option": {"type": "string"}}}},
        "supersedes": {"type": "array", "items": {"type": "string"}, "description": "Open question IDs this replaces."},
        "question_id": {"type": "string"},
        "answer": {"type": "string", "maxLength": 1500, "description": "With question_id."},
        "answered_by": {"enum": ["owner", "controller"], "description": "Required with an answer: owner=owner's words; controller=your decision."},
    },
    "continuity_panel_data": {
        "view": {"enum": ["home", "job", "image"], "default": "home"},
        "project_id": {"type": "string"},
        "timezone": {"type": "string", "description": "IANA name that decides when today starts."},
        "job_id": {"type": "string"},
        "question_id": {"type": "string"},
        "image_index": {"type": "integer", "minimum": 0},
    },
    "continuity_panel_answer": {
        "project_id": {"type": "string"},
        "question_id": {"type": "string"},
        "question": {"type": "string", "description": "The question text, shown in the host's confirmation."},
        "answer": {"type": "string", "maxLength": 1500},
    },
    "continuity_owner_questions": {
        "status": {"enum": ["open", "answered", "expired", "all"], "default": "open"},
        "question_id": {"type": "string"},
    },
    "continuity_remember": {
        # Other fields of a kind are accepted but not listed; errors name them.
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "kind": {"enum": ["decision", "design", "promise", "fact"]},
                    "text": {"type": "string"},
                    "quote": {"type": "string"},
                    "scope": {"type": "array", "items": {"type": "string"}},
                    "replaces": {"type": "array", "items": {"type": "string"}},
                    "state": {"enum": ["active", "unclear", "done", "expired"]},
                    "said_by": {"enum": ["owner", "controller-for-owner", "inferred"]},
                    "expires_at": {"type": "string"},
                },
            },
        },
    },
    "continuity_review_request": {
        # Hosts send every listed schema with each model request; the review binding
        # switches fit only with terse descriptions (see the tool-list size test).
        "task_id": {"type": "string", "description": "Card to review; default CONTINUITY_TASK_ID."},
        "assignee": {"type": "string"},
        "brief": {"type": "string", "maxLength": 20000, "description": "What to review and what matters."},
        "reviewer": {"type": "string", "description": "Who reviews."},
        "priority": {"enum": ["p0", "p1", "p2"], "default": "p1"},
        "allow_no_commit": {"type": "boolean", "default": False},
        "force_new": {"type": "boolean", "default": False},
    },
}

_COMPOSITE_REQUIRED = {
    "continuity_report_final": ["summary"],
    "continuity_progress": ["note"],
    "continuity_remember": ["items"],
    "continuity_review_request": ["brief"],
    "continuity_ask_owner": [],
}


def definitions() -> list[dict]:
    tools = []
    for tool in TOOLS:
        properties = dict(_COMMON)
        required: list[str] = []
        if tool.operation:
            for action in _parser(tool.operation)._actions:
                if action.dest in _SCOPE_KEYS or action.dest in tool.hidden or action.dest == "controller_token_file":
                    continue
                if action.dest == "controller_token":
                    properties[action.dest] = {"type": "string", "writeOnly": True}
                    continue
                if tool.params is not None and action.dest not in tool.params:
                    continue
                properties[action.dest] = _property(action)
                if action.dest in tool.defaults:
                    properties[action.dest]["default"] = tool.defaults[action.dest]
                elif action.required:
                    required.append(action.dest)
            if tool.operation in {"worker.dispatch", "worker.handoff"}:
                properties["launch"] = {
                    "type": "boolean",
                    "default": False,
                    "description": "true starts in background. Default previews.",
                }
            if tool.required is not None:
                required = list(tool.required)
            if tool.operation == "task.add":
                # One criterion may be a plain string.
                properties["exit_criterion"]["type"] = ["array", "string"]
        else:
            properties.update(_COMPOSITE_SCHEMAS.get(tool.name, {}))
            required = _COMPOSITE_REQUIRED.get(tool.name, [])
        if tool.name in _FORMAT_TOOLS:
            properties["format"] = {"enum": ["brief", "json"]}
        entry = {
            "name": tool.name,
            "description": tool.description,
            "annotations": {
                "readOnlyHint": tool.read_only,
                "destructiveHint": False,
                "openWorldHint": tool.name == "continuity_worker_dispatch",
            },
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": required,
                "properties": properties,
            },
        }
        if tool.title:
            entry["title"] = tool.title
        if tool.meta:
            entry["_meta"] = tool.meta
        tools.append(entry)
    return tools


# --- Project and identity defaults -----------------------------------------


def _registered(data_root=None) -> list[dict]:
    from .collaboration_registry import list_projects

    return list_projects(data_root)


def resolve_scope(arguments: dict) -> tuple[str | None, str | None]:
    """Fill project_id when the caller omitted both root and project_id."""
    root, project_id = arguments.get("root"), arguments.get("project_id")
    if root or project_id:
        return root, project_id
    env = os.environ.get("CONTINUITY_PROJECT_ID")
    if env:
        return None, env
    from .mcp_roots import default_project_id

    client = default_project_id()
    if client:
        # The MCP client's workspace root; a remote server has no useful cwd.
        return None, client
    from .collaboration_registry import resolve_project

    for candidate in (os.environ.get("PWD"), os.getcwd()):
        if candidate:
            registration = resolve_project(candidate)
            if registration:
                return None, registration["project_id"]
    projects = [p["project_id"] for p in _registered()]
    if len(projects) == 1:
        return None, projects[0]
    raise ValueError(
        "pass project_id; registered projects: " + ", ".join(projects[:20])
        if projects
        else "no project is registered; run continuity collaboration register first"
    )


def _assignee(arguments: dict, key: str = "assignee") -> str | None:
    return arguments.get(key) or os.environ.get("CONTINUITY_ASSIGNEE")


def _task_add_inputs(parameters: dict) -> dict:
    """Accept the CLI forms: list options as one string, and body_file."""
    parameters = dict(parameters)
    for key in ("exit_criterion", "dependency", "allowed_file"):
        if isinstance(parameters.get(key), str):
            parameters[key] = [parameters[key]]
    body_file = parameters.pop("body_file", None)
    if body_file:
        if str(parameters.get("body") or "").strip():
            raise ValueError("pass body or body_file, not both")
        from .delivery_records import read_report

        parameters["body"] = read_report(body_file)["text"]
    if not str(parameters.get("body") or "").strip():
        raise ValueError(
            "body is required (or body_file): say what to do, the scope, and how to check it"
        )
    return parameters


def _task_id(arguments: dict) -> str:
    task_id = arguments.get("task_id") or os.environ.get("CONTINUITY_TASK_ID")
    if not task_id:
        raise ValueError("task_id is required (no CONTINUITY_TASK_ID in this session)")
    return task_id


# --- Execution --------------------------------------------------------------


def _run_cli(operation: str, parameters: dict, project_id: str | None, root: str | None):
    """Run an allowlisted CLI-only operation in-process; returns JSON or text."""
    from .cli import main

    parser = _parser(operation)
    actions = {a.dest: a for a in parser._actions if a.dest != "help"}
    argv = list(CLI_OPERATIONS[operation])
    if project_id and "project_id" in actions:
        argv.append(f"--project-id={project_id}")
    if root and "root" in actions:
        argv.append(f"--root={root}")
    for key, value in parameters.items():
        action = actions.get(key)
        if action is None or value is None:
            raise ValueError(f"unsupported parameter {key} for {operation}")
        flag = next(f for f in action.option_strings if f.startswith("--"))
        if isinstance(action, argparse._StoreTrueAction):
            if value is True:
                argv.append(flag)
        elif isinstance(value, list):
            argv += [f"{flag}={v}" for v in value]
        else:
            argv.append(f"{flag}={value}")
    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        try:
            code = main(argv)
        except SystemExit as exc:
            raise ValueError(error.getvalue().strip() or f"invalid parameters for {operation}") from exc
    text = output.getvalue().strip()
    if code not in {0, 2}:
        raise ValueError(error.getvalue().strip()[:2000] or f"{operation} failed with code {code}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}


def _plan(
    operation: str,
    parameters: dict,
    project_id: str | None,
    root: str | None,
    *,
    identity: bool = True,
):
    from .planning_api import apply_identity, execute

    parameters = dict(parameters)
    if identity:
        apply_identity(
            operation,
            parameters,
            None,
            os.environ.get("CONTINUITY_ASSIGNEE"),
            None,
            project_id,
            root,
        )
    return execute(operation, parameters, root=root, project_id=project_id)


def _next(tool: str, value, project_id: str | None, arguments: dict) -> list[str]:
    pid = f"project_id={project_id!r}, " if project_id else ""
    task = arguments.get("task_id")
    hints = {
        "continuity_task_add": [f"continuity_worker_dispatch({pid}task_id={task!r})"],
        "continuity_worker_dispatch": (
            [f"continuity_events_wait({pid.rstrip(', ')})"]
            if arguments.get("launch")
            else [f"continuity_worker_dispatch({pid}task_id={task!r}, launch=true)"]
        ),
        "continuity_worker_jobs": [f"continuity_worker_report({pid}task_id=…)"],
        "continuity_worker_report": [
            f"continuity_task_update({pid}task_id={task!r}, status='completed'|'merged'|'blocked')",
            f"continuity_review_request({pid}task_id={task!r}, brief=…)",
        ],
        "continuity_handoff_show": ["continuity_task_list(status='active')"],
        "continuity_progress": ["continuity_report_final(summary=…) when done"],
        "continuity_report_final": ["stop, or continuity_start for the next card"],
    }
    return hints.get(tool, [])


def _configured_models() -> list[str]:
    from .collaboration_registry import default_data_root

    path = default_data_root() / "executor-adapters.json"
    try:
        return sorted(json.loads(path.read_text()))
    except (OSError, ValueError):
        return []


def _check_dispatch_model(parameters: dict, project_id: str | None) -> None:
    """Fail with the choices instead of a bare CLI error the agent cannot act on."""
    models = _configured_models()
    model = parameters.get("model")
    recommend = (
        f"continuity_plan(action='recommend', project_id={project_id!r}, "
        "parameters={'scenario': 'quick-triage'})"
    )
    if not models:
        raise ValueError(
            "no worker models are configured on this host; a person must run "
            "`continuity worker configure --model NAME --provider codex|claude …` once"
        )
    if not model:
        raise ValueError(
            "choose model: one of " + ", ".join(models) + f"; or ask {recommend}"
        )
    if model not in models:
        raise ValueError(
            f"model {model!r} is not configured; choose one of " + ", ".join(models)
        )


_PANEL_TOOLS = frozenset(
    {"continuity_status_panel", "continuity_panel_data", "continuity_panel_answer"}
)


def handle(name: str, arguments: dict) -> dict:
    """Run one first-class tool; returns a JSON-serialisable value."""
    tool = BY_NAME[name]
    arguments = dict(arguments)
    controller_token = arguments.get("controller_token") or os.environ.get(
        "CONTINUITY_CONTROLLER_TOKEN"
    )
    arguments.pop("format", None)
    if name == "continuity_events_wait" or name in _PANEL_TOOLS:
        # Watching spans projects and the status panel defaults to the best
        # registered project on empty {} entrypoint calls.
        root, project_id = arguments.get("root"), arguments.get("project_id")
    else:
        root, project_id = resolve_scope(arguments)
    arguments.pop("root", None)
    arguments.pop("project_id", None)
    if name in _PANEL_TOOLS:
        # The owner's page is not a worker: it takes no worker messages or hints.
        return globals()["_" + name.removeprefix("continuity_")](arguments, project_id, root)
    if tool.operation:
        parameters = {**tool.defaults, **arguments}
        if tool.operation == "task.add":
            parameters = _task_add_inputs(parameters)
        if tool.operation == "task.add":
            parameters.setdefault("objective", parameters.get("title"))
            if os.environ.get("CONTINUITY_ASSIGNEE"):
                parameters.setdefault("actor", os.environ["CONTINUITY_ASSIGNEE"])
        if tool.operation in {"worker.dispatch", "worker.handoff"}:
            from .planning_api import bind_controller

            bind_controller(tool.operation, parameters, None, project_id, root)
            if tool.operation == "worker.dispatch":
                _check_dispatch_model(parameters, project_id)
            launch = parameters.pop("launch", False)
            parameters["background" if launch else "dry_run"] = True
        if tool.operation in CLI_OPERATIONS:
            value = _run_cli(tool.operation, parameters, project_id, root)
        else:
            value = _plan(tool.operation, parameters, project_id, root)
    else:
        value = globals()["_" + name.removeprefix("continuity_")](
            arguments, project_id, root
        )
    from .worker_amendments import deliver_from_environment

    value = deliver_from_environment(value, project_id)
    from .secret_redaction import redact_secret

    value = redact_secret(value, controller_token)
    if tool.operation == "worker.report" and isinstance(value, dict):
        # Surface final/job_status as fields so a caller need not parse the header.
        header = str(value.get("text", "")).split("\n", 1)[0]
        state = dict(re.findall(r"\b(final|job_status)=(\S+)", header))
        if "final" in state:
            value = {
                "final": state["final"] == "true",
                "job_status": None if state["job_status"] == "none" else state["job_status"],
                **value,
            }
        # The verification stamp (VI-6) is a header line of the worker report.
        stamp = re.search(r"^verification: (.*)$", str(value.get("text", "")), re.M)
        if stamp:
            value = {"verification": stamp.group(1), **value}
        try:
            from .collaboration_registry import default_data_root
            from .delivery_records import detail_view

            stored = detail_view(default_data_root(), project_id, arguments.get("task_id"))
            warnings = stored.get("writing_warnings") or (stored.get("report") or {}).get("writing_warnings")
            if warnings:
                value = {"writing_warnings": warnings, **value}
        except Exception:
            # Advisory warning lookup must never fail worker.report.
            pass
    hints = _next(name, value, project_id, arguments)
    link = _board_link(name, tool, project_id, arguments)
    if link and isinstance(value, dict):
        value = {**value, "board_link": link}
    if isinstance(value, dict):
        value = {**value, **({"next": hints} if hints else {})}
    else:
        value = {"result": value, **({"next": hints} if hints else {})}
    return value


_PREVIEWED = {"continuity_worker_dispatch", "continuity_worker_handoff"}


def _board_link(name, tool, project_id, arguments):
    """A link to the running web board after a controller changes Continuity state.

    Read-only calls, previews and worker calls get none, and nothing is added
    unless `continuity web` is running (its recorded process is alive). The
    owner can turn it off with `"reply_link": false` in owner-panel-settings.json.
    """
    if tool.read_only or not project_id or name == "continuity_remember":
        return None
    if os.environ.get("CONTINUITY_ROLE") == "worker" or os.environ.get("CONTINUITY_JOB_ID"):
        return None
    if name in _PREVIEWED and not arguments.get("launch"):
        return None
    if name == "continuity_plan":
        from .planning_api import READ_ACTIONS

        if arguments.get("action") in READ_ACTIONS:
            return None
    from urllib.parse import quote

    from .collaboration_registry import default_data_root
    from .owner_panel import reply_link_enabled
    from .web_server_info import current_url

    if not reply_link_enabled(default_data_root()):
        return None
    try:
        url = current_url()
    except (OSError, ValueError):
        return None
    if not url:
        return None
    link = f"{url}/#/projects/{quote(project_id, safe='')}"
    task_id = arguments.get("task_id")
    if task_id:
        link += f"/cards/{quote(str(task_id), safe='')}"
    return {
        "url": link,
        "instruction": "Continuity state changed. End your reply to the user with this link to the board "
        "(for example: 查看看板 " + link + ").",
    }


# --- Composite tools ---------------------------------------------------------


def _start(arguments: dict, project_id, root):
    assignee = _assignee(arguments)
    result: dict = {"project_id": project_id, "assignee": assignee}
    params = {"assignee": assignee} if assignee else {}
    result["packet"] = _plan("packet", params, project_id, root)
    if assignee:
        result["inbox"] = _plan(
            "inbox.list", {"recipient": assignee}, project_id, root
        )
    task_id = arguments.get("task_id") or os.environ.get("CONTINUITY_TASK_ID")
    if task_id:
        result["task"] = _plan("task.show", {"task_id": task_id}, project_id, root)
    role = os.environ.get("CONTINUITY_ROLE") or ("worker" if task_id else "controller")
    result["role"] = role
    if role == "controller":
        from .collaboration_registry import default_data_root
        from .controller_wake import unacknowledged_job_ends
        from .worker_dispatch import waiting_for_workers

        data_root = default_data_root()
        try:
            result["waiting_for_workers"] = waiting_for_workers(data_root, project_id)
        except (OSError, ValueError):
            result["waiting_for_workers"] = 0
        try:
            job_ends = unacknowledged_job_ends(data_root, project_id)
        except (OSError, ValueError):
            job_ends = []
        if job_ends:
            result["unacknowledged_job_ends"] = job_ends
    if role == "worker" and task_id:
        result["ownership"] = (
            f"You are the only worker on card {task_id}; no other executor is assigned. "
            "created_by, reviewer, reassignment and earlier-run fields are history."
        )
    from .update_check import start_field

    if (update := start_field()) is not None:
        result["update_available"] = update
    result["next"] = (
        ["work on the card; continuity_progress at milestones; continuity_report_final when done"]
        if role == "worker"
        else ["continuity_handoff_show()", "continuity_task_list(status='active')", "continuity_events_wait()"]
    )
    return result


def _remember(arguments: dict, project_id, root):
    from .collaboration_registry import default_data_root, resolve_project
    from .controller_memory import record_entries

    if not project_id:
        project_id = (resolve_project(root) or {}).get("project_id")
    if not project_id:
        raise ValueError("pass project_id of a registered project")
    return {
        "view": "project-memory",
        **record_entries(default_data_root(), project_id, arguments.get("items")),
    }


def _progress(arguments: dict, project_id, root):
    task_id = _task_id(arguments)
    note = str(arguments.get("note") or "").strip()
    if not note:
        raise ValueError("note is required")
    return _plan(
        "task.update",
        {"task_id": task_id, "next_action": note[:2000]},
        project_id,
        root,
    )


def _report_dir() -> Path:
    from .collaboration_registry import default_data_root

    base = os.environ.get("CONTINUITY_WORK_ROOT")
    return (Path(base) if base else default_data_root()) / "agent-reports"


NOTIFY_EXCERPT_CHARS = 300


def _report_final(arguments: dict, project_id, root):
    task_id = _task_id(arguments)
    summary = str(arguments.get("summary") or "").strip()
    if not summary:
        raise ValueError("summary is required")
    from .collaboration_registry import default_data_root
    from .review_binding import check_review_verdict_for_report

    actor = os.environ.get("CONTINUITY_ASSIGNEE") or arguments.get("assignee")
    requested_status = arguments.get("status") or "ready-for-review"
    verdict_check = check_review_verdict_for_report(
        default_data_root(),
        project_id,
        task_id,
        summary,
        status=requested_status,
        actor=actor,
    )
    if not verdict_check.get("valid") and verdict_check.get("action") == "correct":
        return {
            "status": "correction-needed",
            "accepted": False,
            "task_id": task_id,
            "correction": verdict_check["correction"],
            "max_corrections": verdict_check["max_corrections"],
            "remaining_corrections": verdict_check["remaining_corrections"],
            "reason": verdict_check["reason"],
            "next_action": (
                f"Do not redo the review. Fix the JSON verdict block ({verdict_check['reason']}) "
                "and call continuity_report_final again."
            ),
            "next": [
                f"fix the JSON verdict block and call continuity_report_final(project_id={project_id!r}, task_id={task_id!r}, summary=...)"
            ],
        }
    blocked_by_verdict = (
        not verdict_check.get("valid") and verdict_check.get("action") == "block"
    )
    checks = arguments.get("checks") or []
    unverified = arguments.get("unverified") or []
    lines = [f"# Report: {task_id}", "", summary, ""]
    if checks:
        lines += ["## Checks", ""]
        lines += [
            f"- {c.get('status', 'not-run')}: {c.get('name')} — `{c.get('command')}` → {c.get('result')}"
            for c in checks
        ]
        lines.append("")
    if unverified:
        lines += ["## Not verified", ""] + [f"- {item}" for item in unverified] + [""]
    from .report_facts import inspect
    from .commit_fetch_back import worker_checkout

    workdir = worker_checkout(default_data_root(), project_id, task_id)
    facts, problems, section = inspect(
        workdir,
        data_root=default_data_root(),
        project_id=project_id,
        branch=arguments.get("branch"),
        commit=arguments.get("commit"),
        base=arguments.get("base"),
        text=summary,
    )
    lines += section
    writing_warnings: list[dict] = []
    try:
        from .report_writing import (
            lint as lint_writing,
            load_rules as load_writing_rules,
            load_task_body as load_writing_task_body,
            markdown_section as writing_markdown_section,
        )

        data_root = default_data_root()
        writing_warnings = lint_writing(
            f"# Report: {task_id}\n\n{summary}\n",
            task_body=load_writing_task_body(data_root, project_id, task_id),
            rules=load_writing_rules(
                data_root=data_root,
                project_id=project_id,
                root=workdir or root,
            ),
        )
        lines += writing_markdown_section(writing_warnings)
    except Exception:
        # Writing checks are strictly advisory; any error must leave report_final unblocked.
        writing_warnings = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
    path = _report_dir() / (project_id or "project") / f"{safe}-{stamp}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    update: dict = {
        "task_id": task_id,
        "status": "blocked" if blocked_by_verdict else requested_status,
        "report_file": str(path),
    }
    if blocked_by_verdict:
        update["blocked_reason"] = verdict_check["reason"]
    for key in ("branch", "commit"):
        value = arguments.get(key) or (facts or {}).get(key if key == "branch" else "head")
        if value:
            update[key] = value
    if checks and update.get("commit") and actor:
        update["verification_json"] = json.dumps(
            {
                "commit": update["commit"],
                "actor": actor,
                "checks": [
                    {
                        "name": c.get("name"),
                        "command": c.get("command"),
                        "status": c.get("status"),
                        "result": c.get("result"),
                        "required": c.get("required", True),
                    }
                    for c in checks
                ],
                "unverified": unverified,
            },
            ensure_ascii=False,
        )
    result = {"report_file": str(path), "card": _plan("task.update", update, project_id, root)}
    if writing_warnings:
        result["writing_warnings"] = writing_warnings
    if blocked_by_verdict:
        result["status"] = "blocked"
        result["accepted"] = False
        result["blocked_reason"] = verdict_check["reason"]
        result["corrections"] = verdict_check["correction"]
    elif verdict_check.get("verdict"):
        result["verdict"] = verdict_check["verdict"]
    if facts:
        result["git"] = {k: facts[k] for k in ("branch", "head", "merge_base", "dirty")}
    if problems:
        result["mismatch"] = problems
    notify = arguments.get("notify")
    if notify is None:
        notify = os.environ.get("CONTINUITY_CONTROLLER")
    if notify:
        first = (
            verdict_check["reason"][:NOTIFY_EXCERPT_CHARS]
            if blocked_by_verdict
            else summary.splitlines()[0][:NOTIFY_EXCERPT_CHARS]
        )
        result["notified"] = _plan(
            "inbox.send",
            {
                "sender": actor or "worker",
                "recipient": notify,
                "task_id": task_id,
                "body": f"{task_id} → {update['status']}: {first}",
            },
            project_id,
            root,
        )
    return result


def _ask_owner(arguments: dict, project_id, root):
    from .owner_questions import DEFAULT_EXPIRY_HOURS, LOOK_RE, ask

    if arguments.get("answer") is not None or arguments.get("question_id"):
        from .owner_questions import answer

        if not arguments.get("question_id") or not str(arguments.get("answer") or "").strip():
            raise ValueError("pass question_id, answer, and answered_by=owner|controller")
        answered_by = arguments.get("answered_by")
        if answered_by not in {"owner", "controller"}:
            raise ValueError("answered_by is required with question_id+answer; use owner or controller")
        if os.environ.get("CONTINUITY_ROLE") in {"worker", "reviewer"} or os.environ.get("CONTINUITY_TASK_ID"):
            raise ValueError("only the controller the owner talks to records a chat answer")
        if len(str(arguments["answer"])) > 1500:
            raise ValueError("answer exceeds 1500 characters")
        done = answer(None, project_id=project_id, question_id=arguments["question_id"], text=arguments["answer"], via="chat", answered_by=answered_by)
        return {key: done.get(key) for key in ("question_id", "status", "answer", "accepted", "expires_at", "answered_by", "answer_label")}
    asker = _assignee(arguments) or os.environ.get("CONTINUITY_CONTROLLER")
    if not asker:
        raise ValueError("assignee is required when CONTINUITY_ASSIGNEE is not set")
    task_id = arguments.get("task_id") or os.environ.get("CONTINUITY_TASK_ID")
    from .project_context import worker_owner_questions

    is_worker = os.environ.get("CONTINUITY_ROLE") in {"worker", "reviewer"} or bool(os.environ.get("CONTINUITY_TASK_ID"))
    if is_worker and worker_owner_questions(None, project_id)["mode"] == "controller-first":
        from .controller_lease import active_owner
        from .collaboration_inbox import send_message

        recipient = active_owner(None, project_id)
        if not recipient and task_id:
            from .collaboration_registry import load_task_record

            task = load_task_record(None, project_id=project_id, task_id=task_id) or {}
            recipient = (task.get("details") or {}).get("created_by") or task.get("created_by")
        recipient = recipient or os.environ.get("CONTINUITY_CONTROLLER")
        if not str(arguments.get("question") or "").strip():
            raise ValueError("question must not be empty")
        if not recipient:
            raise ValueError("no active controller or CONTINUITY_CONTROLLER is available for this question")
        details = [f"Task: {task_id or 'none'}; asker: {asker}"]
        if arguments.get("recommended"):
            details.append("Recommended: " + str(arguments["recommended"]))
        if arguments.get("options"):
            details.append("Options: " + "; ".join(str(option) for option in arguments["options"]))
        details.append("Question: " + str(arguments.get("question") or "").strip())
        body = "\n".join(details).encode("utf-8")[:1800].decode("utf-8", "ignore")
        send_message(None, project_id=project_id, sender=asker, recipient=recipient, body=body, task_id=task_id)
        return {"routed_to": recipient, "owner_question": None, "next": "wait for the controller's reply in your inbox"}
    item = ask(
        None,
        project_id=project_id,
        asker=asker,
        question=str(arguments.get("question") or ""),
        options=arguments.get("options"),
        recommended=arguments.get("recommended"),
        urgency=arguments.get("urgency") or "normal",
        expires_hours=float(arguments.get("expires_hours") or DEFAULT_EXPIRY_HOURS),
        resume_on_answer=bool(arguments.get("resume_on_answer")),
        task_id=task_id,
        images=arguments.get("images"),
        supersedes=arguments.get("supersedes"),
    )
    value = {key: item[key] for key in ("question_id", "status", "expires_at")}
    value["project_id"] = project_id
    if not item.get("images") and LOOK_RE.search(" ".join([item["question"], *(item.get("options") or [])])):
        value["note"] = (
            "If the owner has to look at a screen to choose, ask again with images and "
            f"supersedes=['{item['question_id']}']."
        )
    return value


def _owner_questions(arguments: dict, project_id, root):
    from .owner_questions import get_question, list_questions

    if arguments.get("question_id"):
        item = get_question(None, project_id=project_id, question_id=arguments["question_id"])
        if not item:
            raise ValueError("question not found")
        return {"questions": [item]}
    status = arguments.get("status") or "open"
    return {
        "questions": list_questions(
            None, project_id=project_id, status=None if status == "all" else status
        )
    }


def _review_request(arguments: dict, project_id, root):
    from .collaboration_registry import default_data_root
    from .review_binding import (
        attach,
        body_for,
        card,
        existing_review,
        fresh_review_id,
        prepare_review,
    )
    from .verification_gate import _short

    task_id = _task_id(arguments)
    brief = str(arguments.get("brief") or "").strip()
    if not brief:
        raise ValueError("brief is required")
    data_root = default_data_root()
    subject = card(data_root, project_id, task_id)
    if subject is None:
        raise ValueError(f"task_id {task_id} does not exist in project {project_id}")
    # A card without a commit (research, a decision, a document) still gets a
    # review; it binds to no commit and goes stale once the card records one.
    commit = subject["task"].get("commit")
    existing = existing_review(data_root, project_id, task_id, commit)
    from .execution_lifecycle import mark_execution_submitted

    submitter = os.environ.get("CONTINUITY_ASSIGNEE") or arguments.get("assignee")
    if existing and not arguments.get("force_new"):
        # Asking for review of an already-reviewed commit is still a submission.
        mark_execution_submitted(
            data_root, project_id=project_id, task_id=task_id, assignee=submitter
        )
        return {
            **existing,
            "existing": True,
            "next": [
                "this commit already has a review; read it with continuity_task_show("
                f"project_id={project_id!r}, task_id={existing['review_task_id']!r}), "
                "or pass force_new=true to open another"
            ],
        }
    binding = prepare_review(data_root, project_id, task_id, commit)
    review_id = fresh_review_id(data_root, project_id, task_id)
    short = _short(commit) or "no commit"
    params = {
        "task_id": review_id,
        "lane_id": "review",
        "mode": "scout",
        "priority": arguments.get("priority") or "p1",
        "title": f"Review {task_id}",
        "objective": f"Review card {task_id}",
        "next_action": (
            f"Review card {task_id} at {short}; start the report with "
            "Verdict: accept|changes-needed"
        ),
        "exit_criterion": [
            "Report starts with `Verdict: accept` or `Verdict: changes-needed`; "
            "findings ranked by severity"
        ],
        "body": body_for(binding, brief),
    }
    if arguments.get("reviewer"):
        params["assignee"] = arguments["reviewer"]
    if os.environ.get("CONTINUITY_ASSIGNEE") or arguments.get("assignee"):
        params["actor"] = os.environ.get("CONTINUITY_ASSIGNEE") or arguments["assignee"]
    # A review card is meant for someone else, so the worker identity guard
    # (cards assigned to the caller only) does not apply; actor keeps the audit.
    card_value = _plan("task.add", params, project_id, root, identity=False)
    mark_execution_submitted(
        data_root, project_id=project_id, task_id=task_id, assignee=submitter
    )
    attach(
        data_root,
        project_id,
        review_id,
        {key: binding[key] for key in ("subject_task", "subject_commit", "diff_base")},
    )
    return {
        "review_task_id": review_id,
        "card": card_value,
        "subject_commit": commit,
        "diff_base": binding["diff_base"],
        "checklist": binding["checklist"],
        "checklist_more": max(0, binding["checklist_matched"] - len(binding["checklist"])),
        **({"note": binding["note"]} if binding.get("note") else {}),
    }


# --- Waiting -----------------------------------------------------------------

_TERMINAL_KINDS = {
    "completed",
    "failed",
    "interrupted",
    "timeout",
    "rate-limited",
    "blocked",
    "finished",
    "started",
}


def _cursor_path(member: str) -> Path:
    from .collaboration_registry import default_data_root

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", member)[:128]
    return default_data_root() / "agent-cursors" / f"{safe}.json"


def _high_water(project_id: str) -> int:
    from .collaboration_registry import default_data_root

    path = default_data_root() / "projects" / project_id / "changes.jsonl"
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 65536))
            lines = stream.read().splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        try:
            return int(json.loads(line)["cursor"])
        except (ValueError, KeyError, TypeError):
            continue
    return 0


def _events_wait(arguments: dict, project_id, root):
    from .collaboration_stream import (
        clamp_to_heads,
        resolve_since,
        worker_status_changes,
    )
    from .collaboration_registry import _atomic_write, _locked

    if project_id is None and root:
        from .collaboration_registry import resolve_project

        project_id = (resolve_project(root) or {}).get("project_id")
    projects = arguments.get("project_ids") or (
        [project_id] if project_id else [p["project_id"] for p in _registered()]
    )
    unknown = sorted(set(projects) - {p["project_id"] for p in _registered()})
    if unknown:
        raise ValueError("unknown project_ids: " + ", ".join(unknown))
    member = (
        arguments.get("consumer")
        or arguments.get("member")
        or os.environ.get("CONTINUITY_ASSIGNEE")
        or "controller"
    )
    requested_wait = arguments.get(
        "wait_seconds",
        arguments.get("wait", arguments.get("timeout_seconds", 30)),
    )
    try:
        timeout = min(max(float(requested_wait), 0), 50)
    except (TypeError, ValueError):
        raise ValueError("wait_seconds must be a nonnegative number")
    limit = min(max(int(arguments.get("max_events", 20)), 1), 50)
    path = _cursor_path(member)
    try:
        saved = json.loads(path.read_text()) if not arguments.get("restart_from_now") else {}
    except (OSError, ValueError):
        saved = {}
    explicit_since = arguments.get("since", arguments.get("since_cursor"))
    cursor_reset = {}
    if explicit_since is not None:
        cursors = resolve_since(None, explicit_since, projects)
    else:
        cursors = {p: int(saved[p]) if p in saved else _high_water(p) for p in projects}
        cursor_reset = clamp_to_heads(None, cursors)
    events, cursors, timed_out = worker_status_changes(
        None,
        project_ids=projects,
        since_cursors=cursors,
        wait_seconds=timeout,
        poll_seconds=0.5,
        max_events=limit,
        include_progress=bool(arguments.get("include_progress")),
    )
    with _locked(path):
        try:
            current = json.loads(path.read_text())
        except (FileNotFoundError, OSError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        persisted = {}
        for project, cursor in cursors.items():
            previous = current.get(project, 0)
            if type(previous) is not int or previous < 0 or project in cursor_reset:
                previous = 0
            persisted[project] = max(int(cursor), previous)
        persisted.update(
            {
                project: int(cursor)
                for project, cursor in current.items()
                if project not in persisted and type(cursor) is int and cursor >= 0
            }
        )
        _atomic_write(path, persisted)
    hints = []
    for event in events:
        if event["kind"] in {"completed", "failed", "interrupted", "timeout", "finished", "lost"}:
            hints.append(
                f"continuity_worker_report(project_id={event['project_id']!r}, task_id={event.get('task_id')!r})"
            )
    return {
        "member": member,
        **({"cursor_reset": cursor_reset} if cursor_reset else {}),
        "events": events,
        "next_cursor": cursors[projects[0]] if len(projects) == 1 else ",".join(
            f"{project}:{cursors[project]}" for project in projects
        ),
        "timed_out": timed_out or not events,
        "watching": projects,
        "next": hints or ["continuity_events_wait() again, or continue other work"],
    }


def _status_panel(arguments: dict, project_id, root):
    from .owner_panel import home

    return home(root, project_id=project_id)


def _panel_data(arguments: dict, project_id, root):
    from .owner_panel import data

    return data(arguments, project_id, root)


def _panel_answer(arguments: dict, project_id, root):
    """Record the answer the owner confirmed in the host's dialog."""
    from . import owner_questions

    question_id = arguments.get("question_id")
    item = project_id and question_id and owner_questions.get_question(
        root, project_id=project_id, question_id=question_id
    )
    if not item:
        raise ValueError("question not found")
    # The dialog shows these arguments, so the text must be the stored question.
    if arguments.get("question") != item["question"]:
        raise ValueError("question text does not match the stored question")
    if len(str(arguments.get("answer") or "")) > 1500:
        raise ValueError("answer exceeds 1500 characters")
    done = owner_questions.answer(
        root,
        project_id=project_id,
        question_id=question_id,
        text=arguments.get("answer"),
        via="panel",
        answered_by="owner",
    )
    return {key: done.get(key) for key in ("question_id", "status", "answer", "accepted", "answered_via", "answered_by", "answer_label")}


def result(name: str, arguments: dict) -> dict:
    """MCP tools/call result: brief text by default, structured JSON on request."""
    from .planning_api import render
    from .worker_amendments import reply_text

    format = arguments.get("format") or "brief"
    value = handle(name, arguments)
    if name == "continuity_ask_owner" and isinstance(value, dict) and value.get("question_id"):
        from .owner_panel import home, summary

        text = (
            f"Recorded the answer to {value['question_id']}." if value.get("accepted")
            else f"{value['question_id']} was already {value['status']}; nothing changed."
        ) if "accepted" in value else f"Filed {value['question_id']}, expires {str(value['expires_at'])[:16]}Z; the owner sees it in the panel."
        if value.get("note"):
            text += "\n" + value["note"]
        try:
            _text, structured = summary(home(arguments.get("root")))
        except Exception:  # the question is filed; the panel is only a view
            structured = {}
        structured = _with_panel_live_access(structured, arguments)
        return {"content": [{"type": "text", "text": text}], "structuredContent": {**structured, "question": value}}
    if name == "continuity_status_panel":
        from .owner_panel import summary

        # The panel fetches its own data; a model gets only this short text.
        text, structured = summary(value)
        structured = _with_panel_live_access(structured, arguments)
        return {"content": [{"type": "text", "text": text}], "structuredContent": structured}
    if name in _PANEL_TOOLS:
        return {"content": [{"type": "text", "text": "ok"}], "structuredContent": value}
    budget = 65536 if name in {"continuity_task_show", "continuity_worker_report"} else 16384
    text = render(value, format=format, max_output_bytes=budget)
    if format == "brief" and isinstance(value, dict):
        prefix = reply_text(value)
        if prefix:
            text = prefix + text
            if len(text.encode()) > budget:
                text = text.encode()[:budget].decode("utf-8", "ignore")
    link = value.get("board_link") if isinstance(value, dict) else None
    if format == "brief" and isinstance(link, dict) and link.get("url"):
        # The brief text is what the model reads; the link must be in it.
        tail = f"\nBoard: {link['url']} — {link.get('instruction') or ''}".rstrip()
        room = max(0, budget - len(tail.encode()))
        if len(text.encode()) > room:
            text = text.encode()[:room].decode("utf-8", "ignore")
        text = text.rstrip("\n") + tail
    out = {"content": [{"type": "text", "text": text}]}
    if format == "json" and len(json.dumps(value, ensure_ascii=False).encode()) < budget - 256:
        out["structuredContent"] = value
    return out


def _with_panel_live_access(structured: dict, arguments: dict) -> dict:
    """Attach a short-lived read-only URL only for a configured board origin."""
    project_id = arguments.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        return structured
    from urllib.parse import quote

    from . import owner_panel_live, web_server_info
    from .collaboration_registry import default_data_root

    root = arguments.get("root") or default_data_root()
    if owner_panel_live.allowed_origin() is None:
        return structured
    try:
        board_url = web_server_info.current_url(root)
        from urllib.parse import urlsplit

        parsed_board = urlsplit(board_url or "")
        allowed_schemes = {"https"}
        if owner_panel_live.http_trial_enabled():
            allowed_schemes.add("http")
        if parsed_board.scheme not in allowed_schemes or not parsed_board.netloc:
            return structured
        issued = owner_panel_live.issue(root, project_id)
    except (OSError, ValueError):
        return structured
    return {
        **structured,
        "live_api": {
            "url": f"{board_url}/api/owner-panel?project={quote(project_id, safe='')}",
            "token": issued["token"],
            "expires_at": issued["expires_at"],
        },
    }
