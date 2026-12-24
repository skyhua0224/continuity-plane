"""Collect controller messages on the session host; acknowledge on the state host."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from . import controller_memory as memory
from . import project_context
from .collaboration_registry import _locked, _now, project_data_dir
from .controller_lease import _host_fingerprint

TEXT_LIMIT = 16384
MISSED_LIMIT = 50
_DELEGATED = re.compile(
    r"主控代答|看着办|你们?(?:自己|来)?(?:决定|[选定](?=吧|了算|\W|$)|处理吧|做主)|帮我(?:处理|决定)|交给你|随你|全权"
    r"|\b(?:handle (?:these|this|it|them) for me|up to you|your (?:call|choice|discretion|decision)|"
    r"you (?:(?:can|may) )?(?:decide|choose|pick)|as you (?:see fit|wish|prefer)|whatever you (?:think|prefer)|"
    r"use your (?:own )?judg[e]?ment|leave (?:it|this|that) to you)\b", re.I,
)
_ATTACHMENT_ONLY = (
    "[User attached one or more files without additional text. "
    "Respond using the conversation context and the attached files.]"
)


def _path(data_root, project_id):
    return project_data_dir(data_root, memory._project(project_id)) / "memory-settings.json"


def capture_enabled(data_root, project_id):
    return bool(memory._read(_path(data_root, project_id), {}).get("since"))


def set_capture(data_root, project_id, enabled):
    if memory.is_worker_process(data_root, project_id):
        raise ValueError("only a controller can change message storage")
    path = _path(data_root, project_id)
    with _locked(path):
        state = memory._read(path, {})
        if enabled != bool(state.get("since")):
            memory._save(path, {"since": _now() if enabled else None, "gaps": state.get("gaps", {}),
                                "missed_ids": state.get("missed_ids", [])})


def _binding(data_root, project_id):
    context = project_context._load(project_context._path(data_root, project_id))
    target = context.get("controller_wake_target") or {}
    lease = context.get("controller_lease") or {}
    thread = target.get("thread") if target.get("type") == "t3-thread" else None
    if not thread and lease.get("expires_at", 0) > time.time():
        thread = lease.get("wake_target")
    workers = [row["session"] for row in context.get("sessions", {}).values()
               if row.get("role") in ("worker", "reviewer")]
    return thread, workers


def request(data_root, project_id):
    """Piggyback on a normal wake claim, including when no wakes are due."""
    path = _path(data_root, project_id)
    if not path.is_file() or memory.is_worker_process(data_root, project_id):
        return None
    with _locked(path):
        state = memory._read(path, {})
        now = time.time()
        if not state.get("since") or now < state.get("next", 0):
            return None
        thread, workers = _binding(data_root, project_id)
        gaps = Counter(state.get("gaps"))
        if state.get("pending"):
            gaps["unacknowledged"] += 1
        if not thread:
            gaps["unknown_thread"] += 1
        elif state.get("thread") and state["thread"] != thread:
            gaps["thread_changed"] += 1
        state.update(next=now + 60, pending=_now() if thread else None, thread=thread, gaps=gaps,
                     workers=memory.sha(workers))
        memory._save(path, state)
        if thread:
            return {"thread": thread, "workers": workers, "since": state["since"],
                    "ticket": state["pending"], "positions": state.get("positions", {}).get(thread, {})}


_CLIENT_FIELDS = {
    "createdBy", "creationSource", "id", "threadId", "runId", "nodeId", "role", "text", "context",
    "attachments", "mediaSizes", "streaming", "createdAt", "updatedAt", "workflowScript", "followsThreadSelection",
}


def _message(thread, key, at, run, status, started, streaming, payload):
    """Return a marked client message or exactly one reason not to store it."""
    if len(payload) > 65536:
        return "too_large"
    record = json.loads(payload)
    if record.get("createdBy") != "user" or record.get("creationSource") not in ("web", "mobile"):
        return "non_client"
    if (record.get("id") != key or record.get("threadId") != thread or record.get("role") != "user"
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", key)
            or not isinstance(run, str) or not run or record.get("runId") != run):
        return "unreadable"
    if (record.get("workflowScript", False) is not False or record.keys() - _CLIENT_FIELDS
            or record.get("followsThreadSelection", True) is not True
            or not isinstance(record.get("attachments"), list)):
        return "other_sender_or_schema"
    if "context" in record:
        context = record["context"]
        if isinstance(context, dict) and "guest" in context:
            return "guest"
        if (not isinstance(context, dict) or set(context) != {"version", "records"}
                or type(context["version"]) is not int or context["version"] != 1
                or not isinstance(context["records"], list)):
            return "unknown_context"
    if not started or not memory._moment(json.loads(started)):
        if started == "null" and status == "cancelled":
            return "cancelled"
        if status in ("preparing", "queued", "starting"):
            return "waiting"
        return "unconfirmed_run"
    if streaming == 1:
        return "waiting"
    if streaming != 0 or record.get("streaming") is not False:
        return "unreadable"
    text = record["text"]
    if not text.strip() or text == _ATTACHMENT_ONLY:
        return "no_text"
    origin = memory.message_origin(text)
    if origin == "relayed":
        return "relay_marker"
    text = memory.expand_citations(text)
    if len(text.encode()) > TEXT_LIMIT:
        return "too_large"
    return memory.marked_message({"id": key, "at": at, "text": text, "origin": origin,
                                  "attachments": bool(record.get("attachments"))})


def _scan(database, plan, batch):
    thread = plan["thread"]
    row = database.execute(
        "SELECT payload_json FROM orchestration_v2_projection_threads "
        "WHERE thread_id=? AND deleted_at IS NULL", (thread,),
    ).fetchone()
    if not row:
        batch["gaps"]["unknown_thread"] += 1
        return
    info = json.loads(row[0])
    lineage = info.get("lineage") or {}
    if (info.get("delegatedFrom") or lineage.get("relationshipToParent") == "subagent"
            or lineage.get("sideChat") or lineage.get("workflowStep")):
        batch["gaps"]["non_controller"] += 1
        return
    if plan["workers"]:
        sessions = database.execute(
            "SELECT json_extract(payload_json, '$.nativeThreadRef.nativeId') "
            "FROM orchestration_v2_projection_provider_threads WHERE thread_id=?", (thread,),
        )
        for (native,) in sessions:
            if native and hashlib.sha256(native.encode()).hexdigest() in plan["workers"]:
                batch["gaps"]["non_controller"] += 1
                return
    if (info.get("handoff") or {}).get("state") == "departed":
        batch["gaps"]["moved"] += 1
        return
    position, anchor, *pending = batch["cursor"]
    if position and not database.execute(
        "SELECT 1 FROM orchestration_v2_projection_messages WHERE rowid=? AND message_id=? AND thread_id=?",
        (position, anchor, thread),
    ).fetchone():
        position = 0
        if pending:
            remaining, = database.execute(
                "SELECT count(*) FROM orchestration_v2_projection_messages WHERE thread_id=? AND role='user' "
                f"AND message_id IN ({','.join('?' for key in pending)})", (thread, *pending),
            ).fetchone()
            if remaining < len(pending):
                batch["gaps"]["missing_pending"] += len(pending) - remaining
        pending = []
        batch["gaps"]["cursor_reset"] += 1
    since = memory._moment(plan["since"])
    size = 0
    missing = set(pending)
    waiting = []
    for offset, key, at, run, status, started, streaming, payload in database.execute(
        "SELECT m.rowid,m.message_id,m.created_at,m.run_id,r.status,"
        "CASE WHEN json_valid(r.payload_json) THEN r.payload_json -> '$.startedAt' END,m.streaming,"
        "substr(CAST(m.payload_json AS BLOB),1,65537) FROM orchestration_v2_projection_messages m "
        "LEFT JOIN orchestration_v2_projection_runs r ON r.run_id=m.run_id AND r.thread_id=m.thread_id "
        "WHERE m.thread_id=? AND m.role='user' "
        f"AND (m.rowid>? OR m.message_id IN ({','.join('?' for key in pending)})) "
        "AND (julianday(m.created_at)>=julianday(?) OR julianday(m.created_at) IS NULL) "
        "ORDER BY m.rowid LIMIT ?", (thread, position, *pending, plan["since"], 100 + len(pending)),
    ):
        missing.discard(key)
        page_full = False
        try:
            message = (_message(thread, key, at, run, status, started, streaming, payload)
                       if memory._moment(at) >= since else "before_start")
        except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
            message = "unreadable"
        if isinstance(message, dict):
            amount = len(json.dumps(json.dumps(message)))
            if amount > 110000:
                message = "too_large"
            elif size + amount > 110000:
                page_full = offset > position
                message = "waiting"
            else:
                size += amount
                batch["messages"].append(message)
        if message == "waiting" and len(waiting) < 100 + int(page_full):
            waiting.append(key)
        elif isinstance(message, str):
            reason = "queue_limit" if message == "waiting" else message
            batch["gaps"][reason] += 1
            if reason in ("queue_limit", "unconfirmed_run", "too_large"):
                batch["missed_ids"].append(key)
        if offset > position:
            position, anchor = offset, key if isinstance(key, str) else None
        if page_full:
            break
    if missing:
        batch["gaps"]["missing_pending"] += len(missing)
    batch["cursor"] = [position, anchor, *waiting]


def collect(plan):
    host = _host_fingerprint()
    batch = {"ticket": plan["ticket"], "host": host, "messages": [], "gaps": Counter(), "missed_ids": [],
             "cursor": plan["positions"].get(host, [0, None])}
    home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    uri = (home / "userdata" / "statev2.sqlite").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as database:
            database.execute("BEGIN")
            _scan(database, plan, batch)
    except (sqlite3.Error, ValueError, TypeError, AttributeError, RecursionError):
        batch["gaps"]["unreadable"] += 1
    batch["missed_ids"] = batch["missed_ids"][-MISSED_LIMIT:]
    return batch


def accept(data_root, project_id, batch):
    """A failed append or lost report leaves a replayable cursor on the state host."""
    path = _path(data_root, project_id)
    with _locked(path):
        state = memory._read(path, {})
        if not state.get("pending") or state["pending"] != batch["ticket"] or memory.is_worker_process(data_root, project_id):
            return False
        thread, workers = _binding(data_root, project_id)
        if thread != state["thread"] or memory.sha(workers) != state["workers"]:
            return False
        host = batch["host"]
        gaps = Counter(state["gaps"])
        gaps.update(batch["gaps"])
        state["missed_ids"] = (state.get("missed_ids", []) + batch.get("missed_ids", []))[-MISSED_LIMIT:]
        if state.get("host", host) != host:
            gaps["moved"] += 1
        if batch["messages"]:
            memory.add_messages(data_root, project_id, batch["messages"])
        revision = _revision(data_root, project_id)
        if batch["messages"] or state.get("revision") != revision:
            state.update(revision=revision, hint=_hint(data_root, project_id))
        state.setdefault("positions", {}).setdefault(thread, {})[host] = batch["cursor"]
        state.update(host=host, pending=None, gaps=gaps)
        memory._save(path, state)
        return True


def _revision(data_root, project_id):
    directory = _path(data_root, project_id).parent
    return [path.stat().st_mtime_ns if path.exists() else None for path in (
        directory / "memory.jsonl", directory / "owner-messages.jsonl",
    )]


def _hint(data_root, project_id):
    entries, _ = memory.load_entries(data_root, project_id)
    messages = memory.load_messages(data_root, project_id)
    waiting = [entry for entry in entries.values() if entry.get("claimed") == "owner"
               and entry.get("said_by") == "inferred" and entry.get("quote") and memory._live(entry)]
    review = [entry["id"] for entry in waiting if memory.verify_quote(
        messages, entry["quote"], entry.get("message")
    )[0]][:5]
    if review:
        return f"Quotes now available for {', '.join(review)}: verify and repeat with continuity_remember."


def reminder(data_root, project_id, session, host):
    state = memory._read(_path(data_root, project_id), {})
    if not state.get("hint") or memory.is_worker_process():
        return None
    provider = next((name for name in ("claude", "antigravity") if host.startswith(name)), "codex")
    bound = session and project_context.binding(data_root, project_id, provider, session)
    if bound and bound.get("active") and bound.get("role") != "controller":
        return None
    if state["revision"] == _revision(data_root, project_id):
        return memory._clip_line(state["hint"], 200)


def audit(data_root, project_id, *, limit=20):
    if memory.is_worker_process(data_root, project_id):
        raise ValueError("only a controller can audit owner messages")
    state = memory._read(_path(data_root, project_id), {})
    gaps = Counter(state.get("gaps"))
    if state.get("pending"):
        gaps["pending"] += 1
    for hosts in state.get("positions", {}).values():
        for cursor in hosts.values():
            if len(cursor) > 2:
                gaps["waiting"] += len(cursor) - 2
    rows, skipped = memory._read_lines(memory.messages_path(data_root, project_id), memory._whole_message)
    entries, broken = memory.load_entries(data_root, project_id)
    seen = {entry.get("message") for entry in entries.values() if entry.get("said_by") == "owner"}
    waiting = [row for row in reversed(rows) if row["id"] not in seen]
    items = [{"id": row["id"], "at": row.get("at"), "state": row["origin"],
              "text": memory._clip_line(memory.redact_lines(row["text"]), 300)}
             for row in waiting[:max(1, min(limit, 20))]]
    return {"items": items, "total_items": len(waiting), "not_stored": dict(gaps),
            "missed_ids": state.get("missed_ids", []), "unreadable_lines": skipped + broken}


def _from_owner_surface(via):
    return via in ("panel", "owner-telegram") or via.startswith("mcp-app:")


# Wider than the words that mark a value in running text: here a wrong guess costs one automatic record.
_ASKS_A_SECRET = re.compile(
    r"私钥|秘钥|凭据|凭证|授权码|登[录陆](?:信息|方式|名)"
    r"|(?<![a-z])(?:access[ _-]?|secret[ _-]?|private[ _-]?|license[ _-]?)?keys?(?![a-z])"
    r"|(?<![a-z])(?:credentials?|log-?in|pin code|otp)(?![a-z])", re.I | re.ASCII,
)
_SECRET_SHAPE = re.compile(
    r"(?<![a-zA-Z0-9./])(?=[a-zA-Z0-9]*[a-z])(?=[a-zA-Z0-9]*[A-Z])(?=[a-zA-Z0-9]*\d)[a-zA-Z0-9]{8,}(?![\w/-])", re.ASCII,
)


def _may_hold_a_secret(question, answer):
    return bool(memory._CREDENTIAL.search(question) or _ASKS_A_SECRET.search(question) or _SECRET_SHAPE.search(answer))


def answer_words(item):
    """Who settled an answered question, and the line that records it."""
    answer = item["answer"]
    options = item.get("options")
    if (not isinstance(options, list) or answer not in options) and _may_hold_a_secret(item["question"], answer):
        raise ValueError("a credential question requires an offered option")
    owner = (item.get("answered_by") == "owner" and not _DELEGATED.search(answer)
             and _from_owner_surface(str(item.get("answered_via"))))
    head = memory._clip_line(memory.redact_lines(item["question"]), 180) + " → "
    line = head + memory._clip_line(memory.redact_lines(answer), memory.TEXT_BYTES - len(head.encode()))
    return "owner" if owner else "controller-for-owner", line


def from_answer(data_root, project_id, item):
    if item["answered_by"] == "owner" and not _from_owner_surface(item["answered_via"]):
        return
    path = _path(data_root, project_id)
    if memory.is_worker_process(data_root, project_id) or not path.is_file():
        return
    with _locked(path):
        state = memory._read(path, {})
        if not state.get("since") or memory._moment(item["answered_at"]) < memory._moment(state["since"]):
            return
        try:
            answer = item["answer"]
            if memory.redact_lines(answer) != answer:
                raise ValueError("a redacted answer cannot stand for a decision")
            said_by, line = answer_words(item)
            entry = {"scope": ["owner.answer"], "said_by": said_by, "text": line}
            if said_by == "owner":
                key = "panel-" + memory.sha([item["question_id"], item["answered_at"]])[:20]
                message = {"id": key, "at": item["answered_at"], "origin": "panel", "text": answer}
                memory.add_messages(data_root, project_id, [message])
                entry.update(message=key, quote=answer.encode()[:memory.QUOTE_BYTES].decode("utf-8", "ignore"))
            result = memory.record_entries(data_root, project_id, [entry], actor="owner-answer")
            saved = result["items"][0]
            if saved.get("status") == "unchanged":
                saved = memory.load_entries(data_root, project_id)[0][saved["id"]]
            if saved.get("said_by") == entry["said_by"]:
                return
        except (ValueError, OSError, KeyError, TypeError):
            pass
        gaps = Counter(state.get("gaps"))
        gaps["answer_failed"] += 1
        memory._save(path, {**state, "gaps": gaps})
