"""Interactive answers as an MCP Apps (SEP-1865) view: the resource, tools and actions.

The model calls ``continuity_present_answer_ui``; the page fetches the compiled
view and sends clicks through two app-only tools. IR and data stay on the state
host and never enter a model-visible result. A click may answer an owner
question, change listed fields of a card, or queue another round of the current
card. None of these merges, pushes, deploys, migrates or deletes data.

Contract: docs/plans/answer-ui.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.resources
import json
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import owner_questions
from .answer_ui_check import check_answer_ui_ir
from .answer_ui_compiler import compile_answer_ui
from .answer_ui_eval import Evaluator, buttons, display, drafts, is_number, utf8_length, visible
from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _CONTROL_MULTILINE_RE,
    _CONTROL_RE,
    _ID_RE,
    _ledger_path,
    _load,
    _locked,
    _record_change,
    default_data_root,
    list_projects,
    load_task_record,
    project_data_dir,
    resolve_project,
    update_task,
)
from .vocabulary_memory import _SECRET_RE

ANSWER_UI_URI = "ui://continuity/answer-ui.html"
ANSWER_UI_MIME_TYPE = "text/html;profile=mcp-app"
MAX_HTML_BYTES = 256 * 1024
PRESENT_TOOL = "continuity_present_answer_ui"
GET_TOOL = "continuity_answer_ui_get"
ACT_TOOL = "continuity_answer_ui_act"
TOOL_NAMES = frozenset({PRESENT_TOOL, GET_TOOL, ACT_TOOL})

IR_SCHEMA = "answer-ui/v1"
RECORD_SCHEMA = "context.answer-ui-render/v1"
RENDER_TTL_SECONDS = 86400
MAX_RENDERS = 32  # per project
MAX_RECORD_BYTES = 768 * 1024
MAX_FALLBACK_CHARS = 4096
_RENDER_ID = re.compile(r"aui-[0-9a-f]{32}")
_AUDIT_CHARS = 400
_CLOSED_CARDS = frozenset({"accepted", "completed", "merged", "rejected", "superseded"})
_TASK_FIELDS = ("title", "objective", "body", "next_action", "exit_criteria", "priority")
_FIELD_CHARS = {"question": 64, "answer": 1500, "task": 128, "title": 256,
                "objective": 2048, "body": 8192, "next_action": 2048, "note": 2048}
# What the card store also asks of a value (bytes, control characters it refuses), so that
# such a click is refused before the write. The page applies the same rules (model.ts).
_CARD_TEXT = {"title": (512, _CONTROL_RE), "objective": (4096, _CONTROL_RE), "body": (32768, _CONTROL_MULTILINE_RE),
              "next_action": (4096, _CONTROL_RE), "exit_criteria": (2048, _CONTROL_RE)}
_DEFAULT_CONTINUATION = "A button click in the answer view asked for another round of this card."
_NOTE_LABEL = "Note from the view, written by the model and not the owner's words (it may quote typed values):"

# schemas/answer-ui/v1/model-guide.txt; the schemas are not part of the installed package.
MODEL_GUIDE = """Answer UI: send one JSX root. Missing closing tags at the end are added. Styling is built in; omit optional props.
Components (? optional):
Card title? description? | Stack direction="row"? | Text variant="title|note"? | Badge tone="good|warn|bad"?
OptionCompare options recommended? (option: {label,description?,points?})
Table rows columns? | Chart rows type="line"? x? y? title?
Slider bind min? max? step? value? label? | Choice bind options value? label?
Input bind type="number|textarea"? value? maxLength? label? | Progress value max? label?
ActionButton action fields; children = button text:
 answer_owner_question question answer
 update_task_card task + title|objective|body|next_action|exit_criteria|priority
 start_round note?
Clicks run at once, so label truthfully.
Any element: when={cond}.
Read data as {data.a.b}; input bound by bind="x" is {draft.x}.
Operators: + - * / % === !== < <= > >= && || ! ?:
Functions: map(list,"f") filter(list,"f",">=",v) sortBy(list,"f","desc") count(list) sum(list) round(n,2)
filter also takes === !== > < <= contains. Missing data or bad math is null and shows nothing.
Not allowed: [index], methods, functions, templates, spread, HTML tags, style, events, URLs, images.
Example:
<Card title="预算"><Slider bind="m" max={12} value={6} /><Text>合计 {draft.m * data.price}</Text></Card>
"""

# Renders made by this server process: theirs even when no default project is known.
_PRESENTED: set[str] = set()


class _Reject(Exception):
    def __init__(self, reason: str, error: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error = error  # the type of the failure that led here, for the audit event


# --- Resource and tool definitions ------------------------------------------

_RESOURCE_META = {
    "ui": {
        "csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": [], "baseUriDomains": []},
        "permissions": {},
        "prefersBorder": False,
    }
}


def resource_descriptor() -> dict[str, Any]:
    """Return the MCP ``resources/list`` entry for the view."""
    return {
        "uri": ANSWER_UI_URI,
        "name": "Continuity Answer View",
        "description": "Interactive view of one answer; no network access.",
        "mimeType": ANSWER_UI_MIME_TYPE,
        "_meta": _RESOURCE_META,
    }


def load_html() -> str:
    """Load the self-contained page packaged under web/mcp/."""
    resource = importlib.resources.files(__package__).joinpath("web", "mcp", "answer-ui.html")
    return resource.read_text(encoding="utf-8")


def read_resource(uri: str) -> dict[str, Any] | None:
    """Return the MCP ``resources/read`` payload for the view URI, else None."""
    if uri != ANSWER_UI_URI:
        return None
    return {
        "contents": [
            {"uri": ANSWER_UI_URI, "mimeType": ANSWER_UI_MIME_TYPE, "text": load_html(), "_meta": _RESOURCE_META}
        ]
    }


def _tool(name: str, description: str, properties: dict, required: list, meta: dict, read_only: bool) -> dict:
    return {
        "name": name,
        "description": description,
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": False},
        "inputSchema": {"type": "object", "additionalProperties": False, "required": required, "properties": properties},
        "_meta": {"ui": meta},
    }


def definitions() -> list[dict]:
    render_id = {"type": "string", "maxLength": 128}
    return [
        _tool(
            PRESENT_TOOL,
            "Use to show the owner an interactive view (tables, charts, sliders, forms, action buttons) "
            "when plain text serves poorly. fallback_text says the same in plain text; if ui_available "
            "is false, write it in your reply.\n" + MODEL_GUIDE,
            {
                "jsx": {"type": "string", "maxLength": 32768},
                "data": {"type": "object"},
                "fallback_text": {"type": "string", "maxLength": MAX_FALLBACK_CHARS},
                "task_id": {"type": "string", "description": "Your current card; start_round needs it."},
                "project_id": {"type": "string"},
            },
            ["jsx", "fallback_text"],
            {"resourceUri": ANSWER_UI_URI, "visibility": ["model"]},
            False,
        ),
        _tool(GET_TOOL, "The view page loads one render.", {"render_id": render_id}, ["render_id"],
              {"visibility": ["app"]}, True),
        _tool(
            ACT_TOOL,
            "The view page runs one clicked button.",
            {
                "render_id": render_id,
                "action": {"type": "integer", "minimum": 0, "maximum": 11},
                "draft": {"type": "object"},
            },
            ["render_id", "action", "draft"],
            {"visibility": ["app"]},
            False,
        ),
    ]


def call(name: str, arguments: dict, *, apps: bool, client: dict | None) -> dict:
    """One ``tools/call``. ``apps`` says whether this client can show the view."""
    if name == GET_TOOL:
        return {"content": [{"type": "text", "text": "ok"}], "structuredContent": _get(arguments)}
    value = _present(arguments, apps) if name == PRESENT_TOOL else _act(arguments, client)
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "structuredContent": value}


# --- Render records ---------------------------------------------------------


def _directory(data: Path, project_id: str) -> Path:
    return project_data_dir(data, project_id) / "answer-ui"


def _created(path: Path) -> int:
    # The render ID starts with its creation time, so no file has to be read.
    return int(path.stem[4:12], 16)


def _save(data: Path, project_id: str, record: dict) -> None:
    directory = _directory(data, project_id)
    with _locked(directory / "renders"):
        stored = sorted(path for path in directory.glob("aui-*.json") if _RENDER_ID.fullmatch(path.stem))
        live = [path for path in stored if _created(path) + RENDER_TTL_SECONDS > time.time()]
        dropped = [path for path in stored if path not in live]
        dropped += live[: max(0, len(live) - MAX_RENDERS + 1)]
        for path in dropped:
            path.unlink(missing_ok=True)
        _atomic_write(directory / f"{record['render_id']}.json", record)


def _find(data: Path, render_id: Any) -> tuple[str, Path] | None:
    if not isinstance(render_id, str) or not _RENDER_ID.fullmatch(render_id):
        return None
    for project in list_projects(data):
        path = _directory(data, project["project_id"]) / f"{render_id}.json"
        if path.is_file():
            return project["project_id"], path
    return None


def _current_project() -> str | None:
    from .agent_tools import resolve_scope

    try:
        root, project_id = resolve_scope({})
    except ValueError:
        return None
    return project_id or (resolve_project(root) or {}).get("project_id")


def _unusable(record: dict, project_id: str) -> str | None:
    if datetime.fromisoformat(record["expires_at"]) <= datetime.now(UTC):
        return "expired"
    if record["render_id"] not in _PRESENTED and project_id != _current_project():
        return "cross_project"
    return None


# --- Target state -----------------------------------------------------------


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _question_digest(item: dict) -> str:
    return _digest([item["status"], item["question"]])


def _card_digest(task: dict, details: dict) -> str:
    """What update_task_card may write, and the status."""
    return _digest([task["status"], details.get("body"), *(task[name] for name in _TASK_FIELDS if name != "body")])


def _round_digest(task: dict, details: dict) -> str:
    """The scope of the card. Progress notes and review status do not change it."""
    return _digest([task["title"], task["objective"], details.get("body"), task["exit_criteria"]])


def _card(data: Path, project_id: str, task_id: Any) -> dict | None:
    if not isinstance(task_id, str) or not _ID_RE.fullmatch(task_id):
        return None
    return load_task_record(data, project_id=project_id, task_id=task_id)


def _question(data: Path, project_id: str, question_id: Any) -> dict | None:
    if not isinstance(question_id, str):
        return None
    return owner_questions.get_question(data, project_id=project_id, question_id=question_id)


def _check_target(data: Path, project_id: str, action: str, target: dict) -> None:
    """Refuse a click whose target is gone, closed or no longer what was shown."""
    if action == "answer_owner_question":
        item = _question(data, project_id, target["target"])
        if item is None:
            raise _Reject("cross_project")
        if item["status"] != "open" or item["expires_at"] <= datetime.now(UTC).isoformat():
            raise _Reject("target_closed")
        current = _question_digest(item)
    else:
        record = _card(data, project_id, target["target"])
        if record is None:
            raise _Reject("cross_project")
        if record["archived"] or record["task"]["status"] in _CLOSED_CARDS:
            raise _Reject("target_closed")
        digest = _card_digest if action == "update_task_card" else _round_digest
        current = digest(record["task"], record["details"])
    if current != target["revision"]:
        raise _Reject("revision_conflict")


def _shown_target(data: Path, project_id: str, task_id: str | None, node: dict, run: Evaluator) -> tuple[dict, dict | None]:
    """The stored target of one button and the titles the page shows for it."""
    action = node["props"]["action"]
    if action == "answer_owner_question":
        target = display(run(node["props"]["question"]))
        item = _question(data, project_id, target)
        if item is None:
            return {"target": target, "revision": None}, None
        return {"target": target, "revision": _question_digest(item)}, {"question_text": item["question"][:8192]}
    target = task_id if action == "start_round" else display(run(node["props"]["task"]))
    record = _card(data, project_id, target)
    if record is None:
        return {"target": target, "revision": None}, None
    title = record["task"]["title"][:256]
    if action == "start_round":
        return {"target": target, "revision": _round_digest(record["task"], record["details"])}, {"current_task_title": title}
    return {"target": target, "revision": _card_digest(record["task"], record["details"])}, {"card_title": title}


# --- Present and get --------------------------------------------------------


def _fallback(fallback_text: str, error: dict | None = None) -> dict:
    value = {"schema_version": IR_SCHEMA, "ui_available": False, "fallback_text": fallback_text}
    if error:
        value["compile_error"] = error
    return value


def _error(code: str, message: str, hint: str) -> dict:
    return {"code": code, "line": 1, "column": 1, "message": message[:512], "hint": hint}


def _present(arguments: dict, apps: bool) -> dict:
    fallback = arguments.get("fallback_text")
    fallback = fallback[:MAX_FALLBACK_CHARS] if isinstance(fallback, str) else ""
    if not apps:
        return _fallback(fallback)
    try:
        return _render(arguments, fallback)
    except CollaborationRegistryError as exc:
        return _fallback(fallback, _error("E_ACTION", str(exc), "Check project_id and the named targets."))
    except Exception as exc:  # the answer must still reach the owner as text
        return _fallback(
            fallback,
            _error("E_INTERNAL", f"internal error ({type(exc).__name__})", "Answer in plain text instead."),
        )


def _render(arguments: dict, fallback: str) -> dict:
    from .agent_tools import resolve_scope

    root, project_id = resolve_scope(arguments)
    project_id = project_id or (resolve_project(root) or {}).get("project_id")
    data_root = default_data_root()
    if not project_id or not (project_data_dir(data_root, project_id) / "project.json").is_file():
        raise CollaborationRegistryError("project is not registered")
    compiled = compile_answer_ui(arguments.get("jsx"), arguments.get("data"), fallback_text=fallback)
    if compiled.error:
        return _fallback(fallback, compiled.error)
    ir, data = compiled.ir, compiled.data
    reason = check_answer_ui_ir(ir, data)
    if reason:
        return _fallback(fallback, _error("E_INTERNAL", f"view check failed: {reason}", "Answer in plain text instead."))
    if _SECRET_RE.search(json.dumps([ir, data, fallback], ensure_ascii=False)):
        return _fallback(fallback, _error("E_DATA", "credential-shaped text must not be stored", "Remove it."))
    found = buttons(ir)
    task_id = arguments.get("task_id")
    if any(node["props"]["action"] == "start_round" for node, _ in found) and not _card(data_root, project_id, task_id):
        return _fallback(
            fallback,
            _error("E_ACTION", "start_round needs task_id of a card in this project", "Pass task_id, or drop the button."),
        )
    # Targets never read draft, so the initial view decides them.
    run = Evaluator(data, drafts(ir, data, {}) or {})
    shown = [_shown_target(data_root, project_id, task_id, node, run) for node, _ in found]
    now = datetime.now(UTC)
    render_id = f"aui-{int(now.timestamp()):08x}{secrets.token_hex(12)}"
    record = {
        "schema_version": RECORD_SCHEMA,
        "render_id": render_id,
        "project_id": project_id,
        "task_id": task_id,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=RENDER_TTL_SECONDS)).isoformat(),
        "source_sha256": compiled.source_sha256,
        "compiler_version": compiled.compiler_version,
        "ir": ir,
        "data": data,
        "action_context": [context for _, context in shown],
        "targets": [target for target, _ in shown],
        "claims": {},
    }
    if len(json.dumps(record, ensure_ascii=False).encode()) > MAX_RECORD_BYTES:
        return _fallback(fallback, _error("E_LIMIT", "the view is too large to store", "Show less."))
    _save(data_root, project_id, record)
    _PRESENTED.add(render_id)
    return {"schema_version": IR_SCHEMA, "render_id": render_id, "fallback_text": fallback, "ui_available": True}


def _get(arguments: dict) -> dict:
    render_id = arguments.get("render_id")
    found = _find(default_data_root(), render_id)
    record = found and _load(found[1])
    if not record:
        raise ValueError("unknown_render")
    reason = _unusable(record, found[0])
    if reason:
        raise ValueError(reason)
    return {key: record[key] for key in ("render_id", "ir", "data", "action_context")}


# --- Actions ----------------------------------------------------------------


def _host(client: dict | None) -> str:
    """The channel label of a click, from the MCP ``clientInfo``."""
    name = str((client or {}).get("name") or "").lower()
    # T3 shows the views of its Claude sessions and sends their clicks through
    # Claude Code's own MCP connection; a terminal cannot show a view at all.
    if name == "claude-code" or "t3" in name:
        return "t3"
    return re.sub(r"[^a-z0-9._-]", "-", name)[:32] or "unknown"


def _text(value: Any, limit: int) -> str:
    if isinstance(value, str) or is_number(value):
        text = display(value)
        if len(text) <= limit and utf8_length(text) is not None:
            return text
    raise _Reject("invalid_field")


def _stored(name: str, value: str) -> str:
    size, control = _CARD_TEXT[name]
    if not value.strip() or utf8_length(value) > size or control.search(value):
        raise _Reject("invalid_field")
    return value


def _fields(action: str, props: dict, run: Evaluator) -> dict:
    """The evaluated values of one button, checked against the action's field rules."""
    values: dict[str, Any] = {}
    for name in ("question", "answer", "task", *_TASK_FIELDS, "note"):
        if name not in props:
            continue
        value = run(props[name])
        if name == "priority":
            if value not in ("p0", "p1", "p2"):
                raise _Reject("invalid_field")
        elif name == "exit_criteria":
            if not isinstance(value, list) or not 0 < len(value) <= 16:
                raise _Reject("invalid_field")
            value = [_stored(name, _text(item, 512)) for item in value]
            if len(set(value)) != len(value):
                raise _Reject("invalid_field")
        else:
            if name in ("answer", "note") and isinstance(value, str):
                value = value.strip()  # what is stored, so the page and the audit show it too
            value = _text(value, _FIELD_CHARS[name])
            if name in _CARD_TEXT:
                _stored(name, value)
            elif name == "answer" and not value:
                raise _Reject("invalid_field")
        values[name] = value
    if action == "update_task_card" and not any(name in values for name in _TASK_FIELDS):
        raise _Reject("invalid_field")
    return values


def _tell(data: Path, project_id: str, record: dict, ordinal: int, task_id: str, body: str, *, owner_too: str | None) -> None:
    """Tell the controller (and the card's assignee) what a click changed."""
    from .collaboration_inbox import send_message
    from .controller_lease import active_owner

    for index, recipient in enumerate(dict.fromkeys(filter(None, (active_owner(data, project_id), owner_too)))):
        try:
            send_message(
                data,
                project_id=project_id,
                message_id=f"{record['render_id']}-{ordinal}-{index}",
                sender="answer-ui",
                recipient=recipient,
                body=body.encode("utf-8")[:1900].decode("utf-8", "ignore"),
                task_id=task_id,
            )
        except (CollaborationRegistryError, OSError):  # the change stands without the notice
            continue


def _answer(data: Path, project_id: str, record: dict, ordinal: int, target: dict, fields: dict, via: str) -> None:
    done = owner_questions.answer(
        data, project_id=project_id, question_id=target["target"], text=fields["answer"], via=via,
        answered_by="owner",
    )
    if not done["accepted"]:
        raise _Reject("target_closed")


def _update(data: Path, project_id: str, record: dict, ordinal: int, target: dict, fields: dict, via: str) -> None:
    def guard(task: dict, details: dict) -> None:
        if task["status"] in _CLOSED_CARDS:
            raise _Reject("target_closed")
        if _card_digest(task, details) != target["revision"]:
            raise _Reject("revision_conflict")

    task_id = target["target"]
    changes = {name: value for name, value in fields.items() if name in _TASK_FIELDS}
    task = update_task(data, project_id=project_id, task_id=task_id, guard=guard, **changes)
    _tell(
        data, project_id, record, ordinal, task_id,
        f"交互界面按钮（{via}）修改了任务卡 {task_id} 的字段：{', '.join(changes)}。"
        f"（{owner_questions.CLICK_CAVEAT}）请读任务卡确认。",
        owner_too=task["assignee"],
    )


def _continuation(note: str) -> str:
    lines = [_DEFAULT_CONTINUATION, f"（{owner_questions.CLICK_CAVEAT}）"]
    if note:  # quoted line by line, so it cannot pass for the lines above
        lines += [_NOTE_LABEL, *(f"> {line}" for line in note.splitlines())]
    return "\n".join(lines)


def _round(data: Path, project_id: str, record: dict, ordinal: int, target: dict, fields: dict, via: str) -> None:
    """Queue another round; the queue runner applies controller, capacity and quota checks."""
    from .dispatch_queue import enqueue
    from .worker_dispatch import _indexed_job

    task_id = target["target"]
    project = next(row for row in list_projects(data) if row["project_id"] == project_id)
    request_id = f"{record['render_id']}-{ordinal}"
    with _locked(_ledger_path(data, project_id)):  # the card cannot close while its round is queued
        _check_target(data, project_id, "start_round", target)
        previous = _indexed_job(data, project_id, task_id)
        item = enqueue(  # must never lock the ledger itself: this process holds it and would hang
            project["control_root"],
            data_root=data,
            project_id=project_id,
            task_id=task_id,
            # No model or account comes from the click: a recorded run keeps its own.
            model=None if previous else "auto",
            resume=bool(previous),
            continuation=_continuation(fields.get("note", "")),
            request_id=request_id,
        )
    if item["request_id"] != request_id:  # another round of this card is already waiting
        raise _Reject("revision_conflict")
    start = item["runner"].get("start_command")
    _tell(
        data, project_id, record, ordinal, task_id,
        f"交互界面按钮（{via}）为任务卡 {task_id} 排入下一轮（请求 {request_id}）。（{owner_questions.CLICK_CAVEAT}）"
        + (f"当前没有派发队列在运行，启动命令：{start}" if start else ""),
        owner_too=None,
    )


_EXECUTE = {"answer_owner_question": _answer, "update_task_card": _update, "start_round": _round}


def _recorded(value: Any) -> Any:
    """A submitted value as the audit event keeps it: a long one is cut, a likely secret left out."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if _SECRET_RE.search(text):
        return {"chars": len(text), "sha256": _digest(value)}
    if len(text) <= _AUDIT_CHARS:
        return value
    return {"start": text[:_AUDIT_CHARS], "chars": len(text), "sha256": _digest(value)}


def _written(data: Path, project_id: str, record: dict, ordinal: int, claim: dict) -> bool | None:
    """Whether a claimed click's write happened, as far as its target can tell; None when it cannot."""
    target = record["targets"][ordinal]
    action = buttons(record["ir"])[ordinal][0]["props"]["action"]
    try:
        if action == "start_round":
            from .dispatch_queue import _load as load_queue

            request_id = f"{record['render_id']}-{ordinal}"
            return any(row["request_id"] == request_id for row in load_queue(data, project_id)["items"])
        values = claim["values"]
        if action == "answer_owner_question":
            item = _question(data, project_id, target["target"])
            if item is None:
                return None
            return (
                item["status"] == "answered"
                and item.get("answered_via") == claim["answered_via"]
                and _digest(item.get("answer")) == values["answer"]
            )
        card = _card(data, project_id, target["target"])
        if card is None:
            return None
        current = {**card["task"], "body": card["details"].get("body")}
        if all(_digest(current.get(name)) == values[name] for name in values if name in _TASK_FIELDS):
            return True
        # The card as it was shown was not written; any other card may have been written and changed since.
        return False if _card_digest(card["task"], card["details"]) == target["revision"] else None
    except (OSError, ValueError, KeyError):
        return None


def _tell_settled(data: Path, project_id: str, record: dict, ordinal: int, claim: dict) -> None:
    """Send the notice that may have died with the write's process.

    For a card or a round it has the message id of the first one, which then stands; an answer
    may be told twice.
    """
    action = buttons(record["ir"])[ordinal][0]["props"]["action"]
    target = record["targets"][ordinal]["target"]
    if action == "answer_owner_question":
        item = _question(data, project_id, target)
        what, task_id, owner_too = f"问题 {target} 的回答", item["task_id"], item["asker"]
    else:
        what = f"任务卡 {target} 的{'修改' if action == 'update_task_card' else '下一轮'}"
        task_id, owner_too = target, _card(data, project_id, target)["task"]["assignee"]
    _tell(
        data, project_id, record, ordinal, task_id,
        f"交互界面按钮（{claim['answered_via']}）中途出过错，现已核实写入：{what}。"
        f"（{owner_questions.CLICK_CAVEAT}）请读取确认。",
        owner_too=owner_too,
    )


def _settle(data: Path, project_id: str, path: Path, record: dict, ordinal: int, status: str, reason: str) -> dict:
    """Decide a claim that was left open from its target: the write happened, did not, or cannot be told."""
    claim = record["claims"][str(ordinal)]
    written = _written(data, project_id, record, ordinal, claim)
    if written is None:
        action = buttons(record["ir"])[ordinal][0]["props"]["action"]
        check = "question" if action == "answer_owner_question" else "card"
        return {"status": "unknown", "check": check, "answered_via": claim["answered_via"]}
    if not written:
        del record["claims"][str(ordinal)]
        _atomic_write(path, record)
        raise _Reject(reason, claim.get("error"))
    claim["status"] = "done"
    _atomic_write(path, record)
    with contextlib.suppress(Exception):  # the write stands without the notice
        _tell_settled(data, project_id, record, ordinal, claim)
    return {"status": status, "answered_via": claim["answered_via"]}


def _click(data: Path, project_id: str, path: Path, record: dict, ordinal: Any, submitted: Any, via: str) -> dict:
    """Run one button once. A _Reject means that nothing was written."""
    found = buttons(record["ir"])
    if type(ordinal) is not int or not 0 <= ordinal < len(found):
        raise _Reject("invalid_field")
    claim = record["claims"].get(str(ordinal))
    if claim:
        if claim["status"] == "done":
            return {"status": "already_done", "answered_via": claim["answered_via"]}
        # The process stopped, or failed, between the claim and the result.
        return _settle(data, project_id, path, record, ordinal, "already_done", "not_written")
    node, above = found[ordinal]
    action = node["props"]["action"]
    target = record["targets"][ordinal]
    _check_target(data, project_id, action, target)
    values = drafts(record["ir"], record["data"], submitted)
    if values is None:
        raise _Reject("invalid_draft")
    run = Evaluator(record["data"], values)
    if not visible(node, above, run):
        raise _Reject("hidden_action")
    fields = _fields(action, node["props"], run)
    # Claimed before the write: a click that fails half way is never run twice.
    claim = {
        "at": datetime.now(UTC).isoformat(),
        "status": "unknown",
        "answered_via": via,
        "values": {name: _digest(value) for name, value in fields.items()},
        "fields": {name: _recorded(value) for name, value in fields.items()},
    }
    record["claims"][str(ordinal)] = claim
    _atomic_write(path, record)
    try:
        _EXECUTE[action](data, project_id, record, ordinal, target, fields, via)
    except _Reject:  # the handlers raise it before they write
        del record["claims"][str(ordinal)]
        _atomic_write(path, record)
        raise
    except Exception as exc:  # before or after the write: the target decides
        claim["error"] = type(exc).__name__
        return _settle(
            data, project_id, path, record, ordinal,
            "done", "invalid_field" if isinstance(exc, ValueError) else "not_written",
        )
    claim["status"] = "done"
    try:
        _atomic_write(path, record)
    except OSError:  # the open claim stays; a repeated click reads the target
        pass
    return {"status": "done", "answered_via": via}


def _audit(
    data: Path, project_id: str, record: dict, ordinal: Any, result: dict, via: str, client: dict | None,
    error: str | None = None,
) -> None:
    node_action = target = button = None
    found = buttons(record["ir"])
    # A number from the request is only kept when it names a button.
    if type(ordinal) is int and 0 <= ordinal < len(found):
        button = ordinal
        node_action = found[button][0]["props"]["action"]
        target = record["targets"][button]["target"]
    host = via.partition(":")[2]
    claim = record["claims"].get(str(button)) or {}
    try:
        _record_change(
            data,
            project_id,
            "answer-ui.action",
            record["task_id"] if node_action == "answer_owner_question" else target,
            render_id=record["render_id"],
            button=button,
            action=node_action,
            target=target,
            answered_via=via,
            source="T3 click" if host == "t3" else f"{host} click",
            client=str((client or {}).get("name") or "")[:64],
            source_sha256=record["source_sha256"],
            fields=claim.get("fields") if result["status"] != "rejected" else None,
            result=result["status"],
            reason=result.get("reason"),
            error=error or claim.get("error"),
        )
    except (OSError, ValueError):  # the outcome already happened; report it
        pass


def _act(arguments: dict, client: dict | None) -> dict:
    data = default_data_root()
    found = _find(data, arguments.get("render_id"))
    if not found:
        return {"status": "rejected", "reason": "unknown_render"}
    project_id, path = found
    ordinal = arguments.get("action")
    via = f"mcp-app:{_host(client)}"
    with _locked(path.parent / "renders"):
        record = _load(path)
        if not record:
            return {"status": "rejected", "reason": "unknown_render"}
        error = None
        try:
            reason = _unusable(record, project_id)
            if reason:
                raise _Reject(reason)
            result = _click(data, project_id, path, record, ordinal, arguments.get("draft"), via)
        except _Reject as refused:
            result, error = {"status": "rejected", "reason": refused.reason}, refused.error
        except ValueError:  # evaluation limits or an unreadable target: nothing was written
            result = {"status": "rejected", "reason": "invalid_field"}
        except Exception as exc:  # the claim, if there is one, stays for the next click to settle
            _audit(data, project_id, record, ordinal, {"status": "unknown"}, via, client, type(exc).__name__)
            raise
        _audit(data, project_id, record, ordinal, result, via, client, error)
    return result


__all__ = [
    "ACT_TOOL",
    "ANSWER_UI_MIME_TYPE",
    "ANSWER_UI_URI",
    "GET_TOOL",
    "MAX_HTML_BYTES",
    "MODEL_GUIDE",
    "PRESENT_TOOL",
    "TOOL_NAMES",
    "call",
    "definitions",
    "load_html",
    "read_resource",
    "resource_descriptor",
]
