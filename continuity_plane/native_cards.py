"""Task cards for Claude Code native subagent runs, built from hook metadata.

A controller that delegates through the ``Agent`` tool (``Task`` before Claude
Code 2.1.63) leaves no card behind unless something records it. This module
turns the documented hook events into one card per subagent run:

- ``PreToolUse`` on ``Agent``/``Task`` creates the card from
  ``tool_input.description`` (title) and ``tool_input.prompt`` (body).
- ``PostToolUse`` binds ``tool_response.agentId`` to the card. A foreground run
  (``status: completed``) finishes the card with ``tool_response.content``; a
  background launch (``status: async_launched``) leaves it open.
- ``SubagentStop`` finishes the card bound to its ``agent_id`` with
  ``last_assistant_message`` (or the last assistant text of
  ``agent_transcript_path``, read from a bounded tail).
- ``PostToolUse`` on ``SubagentHandback`` carries the report of subagents that
  hand back through that tool; it is preferred over the closing text.
- ``PostToolUseFailure`` on ``Agent``/``Task`` blocks the card.

A finished card is ``ready-for-review``, never completed: the controller accepts
it. Nothing here runs checks, so the card says so (``verification`` and the
``origin`` record name it unverified) instead of passing as gated work.

Only hashes of session, tool-use and agent identifiers are stored. The only
transcript-derived text kept is the bounded final answer.
"""

import hashlib
import json
import os
import re
import time
from pathlib import Path

from .collaboration_registry import (
    _ASSIGNEE_RE,
    CollaborationRegistryError,
    _atomic_write,
    _locked,
    _record_change,
    add_task,
    default_data_root,
    list_tasks,
    project_data_dir,
    set_task_origin,
    update_task,
)

AGENT_TOOLS = frozenset({"Agent", "Task"})
HANDBACK_TOOL = "SubagentHandback"
TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})
# The local side of an SSH bridge forwards instead; only one store gets the card.
CARD_HOSTS = frozenset({"claude", "claude-remote"})
LANE = "native"
MODE = "patch"
ORIGIN = "native-subagent"
UNVERIFIED_REASON = "native subagent; not verified by Continuity"
TITLE_LIMIT = 200
BODY_LIMIT = 4096
SUMMARY_LIMIT = 4096
ERROR_LIMIT = 512
RATE_LIMIT = 30
RATE_WINDOW = 3600
PENDING_TTL = 7200
MAX_PENDING = 32
MAX_CALLS = 512
TRANSCRIPT_TAIL = 262144
STATE_FILE = "native-subagent-cards.json"
_OPEN = {"queued", "active", "dispatched", "blocked"}
_FIELDS = {
    "event": 32,
    "tool": 64,
    "tool_use_id": 256,
    "description": 1024,
    "prompt": BODY_LIMIT,
    "subagent_type": 128,
    "response_status": 64,
    "response_agent_id": 256,
    "response_text": SUMMARY_LIMIT,
    "error": ERROR_LIMIT,
    "agent_id": 256,
    "agent_type": 128,
    "summary": SUMMARY_LIMIT,
    "handback": SUMMARY_LIMIT,
}
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clip(value, limit):
    """Bound text by UTF-8 bytes; returns (text, truncated)."""
    if not isinstance(value, str):
        return None, False
    text = _CONTROL.sub("", value)
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    return raw[: max(0, limit - 3)].decode("utf-8", "ignore") + "…", True


def _hash(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _text_of(content):
    """Text of a tool result: a string or a list of text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, dict)
            and block.get("type", "text") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(parts) if parts else None
    return None


def transcript_answer(path, limit=SUMMARY_LIMIT):
    """Last assistant text in a subagent transcript, from a bounded tail only."""
    try:
        target = Path(path).expanduser()
        if not target.is_file():
            return None
        with target.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - TRANSCRIPT_TAIL))
            tail = stream.read(TRANSCRIPT_TAIL)
    except (OSError, ValueError, TypeError):
        return None
    for line in reversed(tail.splitlines()):
        try:
            row = json.loads(line)
        except ValueError:
            continue  # the first line of a tail may be cut
        if not isinstance(row, dict):
            continue
        message = row.get("message") if isinstance(row.get("message"), dict) else row
        if row.get("type") != "assistant" and message.get("role") != "assistant":
            continue
        text = _text_of(message.get("content"))
        if text and text.strip():
            return _clip(text.strip(), limit)[0]
    return None


def extract(payload):
    """Bounded native-subagent record from a hook payload, or None.

    A payload forwarded by the SSH bridge already carries the record (the bridge
    read the local transcript); it is sanitised again here.
    """
    if not isinstance(payload, dict):
        return None
    forwarded = payload.get("native_subagent")
    if isinstance(forwarded, dict):
        return sanitize(forwarded)
    event = payload.get("hook_event_name")
    tool = payload.get("tool_name")
    record = {"event": event, "agent_id": payload.get("agent_id"), "agent_type": payload.get("agent_type")}
    if event in TOOL_EVENTS and tool in AGENT_TOOLS:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        record.update(
            tool=tool,
            tool_use_id=payload.get("tool_use_id"),
            description=tool_input.get("description"),
            prompt=tool_input.get("prompt"),
            subagent_type=tool_input.get("subagent_type"),
        )
        if event == "PostToolUse":
            response = payload.get("tool_response")
            if isinstance(response, dict):
                record.update(
                    response_status=response.get("status"),
                    response_agent_id=response.get("agentId") or response.get("agent_id"),
                    response_text=_text_of(response.get("content")),
                )
            else:
                record["response_text"] = _text_of(response)
        if event == "PostToolUseFailure":
            record["error"] = payload.get("error") if isinstance(payload.get("error"), str) else "tool call failed"
    elif event == "PostToolUse" and tool == HANDBACK_TOOL:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        record.update(tool=tool, handback=tool_input.get("message"))
    elif event == "SubagentStop":
        summary = payload.get("last_assistant_message")
        if not isinstance(summary, str) or not summary.strip():
            summary = transcript_answer(payload.get("agent_transcript_path"))
        record["summary"] = summary
    else:
        return None
    return sanitize(record)


def sanitize(record):
    if not isinstance(record, dict):
        return None
    clean = {}
    for key, limit in _FIELDS.items():
        value, truncated = _clip(record.get(key), limit)
        if value is not None:
            clean[key] = value
        if truncated or record.get(key + "_truncated") is True:
            clean[key + "_truncated"] = True
    if clean.get("event") not in TOOL_EVENTS | {"SubagentStop"}:
        return None
    if clean["event"] in TOOL_EVENTS and clean.get("tool") not in AGENT_TOOLS | {HANDBACK_TOOL}:
        return None
    return clean


def shrink(record, budget):
    """Fit a record into a byte budget by clipping the longest texts first."""
    for key, floor in (("prompt", 512), ("response_text", 1024), ("summary", 1024), ("handback", 1024), ("prompt", 0)):
        if len(json.dumps(record, ensure_ascii=False).encode("utf-8")) <= budget:
            break
        if key in record:
            over = len(json.dumps(record, ensure_ascii=False).encode("utf-8")) - budget
            limit = max(floor, len(record[key].encode("utf-8")) - over - 16)
            record[key], truncated = _clip(record[key], limit)
            if truncated:
                record[key + "_truncated"] = True
    return record


def relevant(payload):
    """Is this a tool event that only native cards consume (Agent/Task/handback)?"""
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in TOOL_EVENTS:
        return False
    forwarded = payload.get("native_subagent")
    tool = forwarded.get("tool") if isinstance(forwarded, dict) else payload.get("tool_name")
    return tool in AGENT_TOOLS | {HANDBACK_TOOL}


def enabled(data_root, project_id):
    from .project_context import _load, _path

    try:
        value = _load(_path(data_root, project_id)).get("native_subagent_cards")
    except (OSError, ValueError):
        return True
    return not (isinstance(value, dict) and value.get("enabled") is False)


def setting(data_root, project_id):
    from .project_context import _load, _path

    try:
        value = _load(_path(data_root, project_id)).get("native_subagent_cards")
    except (OSError, ValueError):
        value = None
    stored = value if isinstance(value, dict) else {}
    return {
        "enabled": stored.get("enabled") is not False,
        "recorded_at": stored.get("recorded_at"),
        "rate_limit": {"cards": RATE_LIMIT, "per_seconds": RATE_WINDOW, "scope": "session"},
        "lane": LANE,
    }


def _state_path(data_root, project_id):
    return project_data_dir(data_root or default_data_root(), project_id) / STATE_FILE


def _load_state(path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    doc.setdefault("schema_version", "context.native-subagent-cards/v1")
    for key in ("calls", "agents", "pending", "rate"):
        if not isinstance(doc.get(key), dict):
            doc[key] = {}
    return doc


def _prune(doc, now):
    for session, stamps in list(doc["rate"].items()):
        kept = [t for t in stamps if isinstance(t, (int, float)) and now - t < RATE_WINDOW]
        if kept:
            doc["rate"][session] = kept
        else:
            del doc["rate"][session]
    for agent, row in list(doc["pending"].items()):
        if now - row.get("at", 0) > PENDING_TTL:
            del doc["pending"][agent]
    if len(doc["pending"]) > MAX_PENDING:
        for agent, _ in sorted(doc["pending"].items(), key=lambda item: item[1].get("at", 0))[: len(doc["pending"]) - MAX_PENDING]:
            del doc["pending"][agent]
    if len(doc["calls"]) > MAX_CALLS:
        finished = sorted(
            (item for item in doc["calls"].items() if item[1].get("state") == "finished"),
            key=lambda item: item[1].get("at", 0),
        )
        for key, _ in finished[: len(doc["calls"]) - MAX_CALLS]:
            del doc["calls"][key]
            for agent, call in list(doc["agents"].items()):
                if call == key:
                    del doc["agents"][agent]


def _identity(value, fallback):
    value = re.sub(r"[^A-Za-z0-9._:/@-]+", "-", str(value or "")).strip("-.:/@_")[:96]
    return value or fallback


def _session_actor(payload):
    for value in (payload.get("assignee"), os.environ.get("CONTINUITY_ASSIGNEE")):
        if isinstance(value, str) and _ASSIGNEE_RE.fullmatch(value):
            return value
    return "claude-session"


def _one_line(text, limit):
    text = " ".join(str(text or "").split())
    return _clip(text, limit)[0] or ""


def observe(data_root, project_id, payload, *, host="claude"):
    """Create or finish the card for one native subagent run; idempotent."""
    if host not in CARD_HOSTS:
        return {"status": "native-card-host-skipped"}
    record = extract(payload)
    if record is None:
        return None
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return {"status": "native-card-unbound-session"}
    data_root = Path(data_root or default_data_root())
    session_hash = _hash(session)
    path = _state_path(data_root, project_id)
    now = time.time()
    with _locked(path):
        doc = _load_state(path)
        before = json.dumps(doc, sort_keys=True)
        _prune(doc, now)
        try:
            result = _apply(data_root, project_id, payload, record, doc, session_hash, now)
        finally:
            if json.dumps(doc, sort_keys=True) != before:
                _atomic_write(path, doc)
    return result


def _apply(data_root, project_id, payload, record, doc, session_hash, now):
    event = record["event"]
    tool = record.get("tool")
    if event == "SubagentStop":
        return _on_stop(data_root, project_id, record, doc, session_hash, now)
    if tool == HANDBACK_TOOL:
        return _on_handback(record, doc, session_hash, now)
    ident = record.get("tool_use_id") or (
        "agent:" + record["response_agent_id"] if record.get("response_agent_id") else None
    )
    if not ident:
        return {"status": "native-card-unidentified-call"}
    key = _hash(json.dumps([session_hash, ident]))
    call = doc["calls"].get(key)
    if call is None:
        call, status = _create(data_root, project_id, payload, record, doc, session_hash, key, now)
        if call is None:
            return status
    if call.get("state") == "finished":
        return {"status": "native-card-duplicate", "task_id": call["task_id"]}
    if event == "PreToolUse":
        return {"status": "native-card-open", "task_id": call["task_id"]}
    if event == "PostToolUseFailure":
        return _finish(data_root, project_id, doc, key, call, failure=record.get("error"))
    agent = record.get("response_agent_id")
    if agent:
        agent_hash = _hash(agent)
        doc["agents"][agent_hash] = key
        call["agent"] = agent_hash
        call["correlation"] = "tool-response-agent-id"
    pending = doc["pending"].pop(call.get("agent") or "", None) or {}
    background = record.get("response_status") == "async_launched"
    if background and not pending.get("stopped"):
        call["state"] = "running" if agent else "launched-unbound"
        return {"status": "native-card-running", "task_id": call["task_id"]}
    if background:
        answer, source = (pending.get("handback"), "subagent-handback") if pending.get("handback") else (pending.get("summary"), "subagent-stop")
    elif pending.get("handback"):
        answer, source = pending["handback"], "subagent-handback"
    elif record.get("response_text"):
        answer, source = record["response_text"], "tool-response"
    else:
        answer, source = pending.get("summary"), "subagent-stop"
    return _finish(data_root, project_id, doc, key, call, answer=answer, source=source)


def _create(data_root, project_id, payload, record, doc, session_hash, key, now):
    if not enabled(data_root, project_id):
        return None, {"status": "native-cards-disabled"}
    stamps = doc["rate"].setdefault(session_hash, [])
    if len(stamps) >= RATE_LIMIT:
        window = int(now // RATE_WINDOW)
        _record_change(
            data_root,
            project_id,
            "native-card.rate-limited",
            None,
            session_sha256=session_hash,
            limit=RATE_LIMIT,
            window_seconds=RATE_WINDOW,
            event_id="native-card-rate:" + session_hash[:24] + ":" + str(window),
        )
        return None, {"status": "native-card-rate-limited", "limit": RATE_LIMIT}
    subagent_type = record.get("subagent_type") or "general-purpose"
    task_id = "native-" + key[:16]
    assignee = "claude-subagent:" + _identity(subagent_type, "general-purpose")
    title = _one_line(record.get("description"), TITLE_LIMIT) or "Native subagent: " + subagent_type
    body = record.get("prompt") or "(the Agent tool call carried no prompt)"
    if record.get("prompt_truncated"):
        body += "\n\n[prompt truncated to " + str(BODY_LIMIT) + " bytes]"
    origin = {
        "kind": ORIGIN,
        "provider": "claude",
        "session_sha256": session_hash,
        "tool_use_sha256": _hash(record["tool_use_id"]) if record.get("tool_use_id") else None,
        "agent_sha256": None,
        "parent_agent_sha256": _hash(record["agent_id"]) if record.get("agent_id") else None,
        "subagent_type": subagent_type,
        "tool": record.get("tool"),
        "created_from": record["event"],
        "correlation": "pending",
        "verification": "unverified",
        "unverified_reason": UNVERIFIED_REASON,
        "gates": "no dispatcher-run verification, diagnostics or review ran for this card",
    }
    try:
        add_task(
            data_root,
            project_id=project_id,
            task_id=task_id,
            lane_id=LANE,
            mode=MODE,
            priority="p2",
            title=title,
            objective="Claude Code native subagent run (" + subagent_type + "), recorded from hook metadata.",
            next_action="Controller: review the subagent's final answer, then accept or reject this card.",
            exit_criteria=["Controller reviewed the native subagent's final answer"],
            assignee=assignee,
            body=body,
            actor=_session_actor(payload),
            origin=origin,
            verification="unverified: " + UNVERIFIED_REASON,
        )
    except CollaborationRegistryError as exc:
        if "already exists" not in str(exc):
            raise
    stamps.append(now)
    call = {"task_id": task_id, "session": session_hash, "state": "open", "at": now, "subagent_type": subagent_type}
    doc["calls"][key] = call
    return call, None


def _finish(data_root, project_id, doc, key, call, *, answer=None, source=None, failure=None):
    task_id = call["task_id"]
    card = next((t for t in list_tasks(data_root, project_id=project_id) if t["task_id"] == task_id), None)
    if card is None or card["status"] not in _OPEN:
        call.update(state="finished", at=time.time())
        return {"status": "native-card-already-closed", "task_id": task_id}
    actor = card["assignee"]
    origin = {"agent_sha256": call.get("agent"), "correlation": call.get("correlation", "none")}
    if failure is not None:
        reason = "native subagent call failed: " + _one_line(failure, 300)
        update_task(data_root, project_id=project_id, task_id=task_id, status="blocked", blocked_reason=reason, actor=actor)
        set_task_origin(data_root, project_id, task_id, {**origin, "finished_via": "tool-failure"})
        call.update(state="finished", at=time.time())
        return {"status": "native-card-blocked", "task_id": task_id}
    text = (answer or "").strip() or "(no final answer text reached Continuity)"
    report = "\n".join(
        [
            "# Native subagent answer: " + card["title"],
            "",
            text,
            "",
            "## Not verified",
            "",
            "- " + UNVERIFIED_REASON + ": no dispatcher-run checks, diagnostics or review ran.",
            "",
        ]
    )
    update_task(
        data_root,
        project_id=project_id,
        task_id=task_id,
        status="ready-for-review",
        result=_one_line(text, 300),
        report={"text": report},
        actor=actor,
    )
    set_task_origin(
        data_root,
        project_id,
        task_id,
        {
            **origin,
            "finished_via": source,
            "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "answer_bytes": len(text.encode("utf-8")),
        },
    )
    call.update(state="finished", at=time.time())
    return {"status": "native-card-ready-for-review", "task_id": task_id}


def _open_calls(doc, session_hash):
    return [
        (key, call)
        for key, call in doc["calls"].items()
        if call.get("session") == session_hash and call.get("state") != "finished"
    ]


def _on_handback(record, doc, session_hash, now):
    agent = record.get("agent_id")
    if not agent or not record.get("handback"):
        return {"status": "native-handback-ignored"}
    if not _open_calls(doc, session_hash):
        return {"status": "native-handback-without-card"}
    agent_hash = _hash(agent)
    row = doc["pending"].setdefault(agent_hash, {"session": session_hash})
    row.update(handback=record["handback"], at=now)
    return {"status": "native-handback-held"}


def _on_stop(data_root, project_id, record, doc, session_hash, now):
    agent = record.get("agent_id")
    if not agent:
        return {"status": "native-stop-ignored"}
    agent_hash = _hash(agent)
    pending = doc["pending"].get(agent_hash) or {}
    key = doc["agents"].get(agent_hash)
    call = doc["calls"].get(key) if key else None
    if call is None:
        open_calls = _open_calls(doc, session_hash)
        unbound = [
            (k, c)
            for k, c in open_calls
            if c.get("state") == "launched-unbound"
            and c.get("subagent_type") == (record.get("agent_type") or c.get("subagent_type"))
        ]
        if unbound:
            # No agentId reached us for these launches: take the oldest of the same type.
            key, call = min(unbound, key=lambda item: item[1].get("at", 0))
            call.update(agent=agent_hash, correlation="best-effort-type-and-order")
            doc["agents"][agent_hash] = key
        elif open_calls:
            # A foreground PostToolUse usually follows; hold the answer briefly.
            doc["pending"][agent_hash] = {
                **pending,
                "session": session_hash,
                "stopped": True,
                "summary": record.get("summary"),
                "at": now,
            }
            return {"status": "native-stop-held"}
        else:
            return {"status": "native-stop-without-card"}
    if call.get("state") == "finished":
        return {"status": "native-card-duplicate", "task_id": call["task_id"]}
    doc["pending"].pop(agent_hash, None)
    if pending.get("handback"):
        answer, source = pending["handback"], "subagent-handback"
    else:
        answer, source = record.get("summary"), "subagent-stop"
    return _finish(data_root, project_id, doc, key, call, answer=answer, source=source)
