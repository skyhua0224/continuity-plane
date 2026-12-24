"""Import a curated decision list and the messages it quotes into project memory.

Dry run unless ``apply`` is set. An entry is identified by its source id, so a
second run adds nothing and never touches what was edited since.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

from . import controller_memory as memory

_IDS = re.compile(r"\s*D\d{3}(\s*[,，、]\s*D\d{3})*\s*")
_MAX_INPUT = 16 * 1024 * 1024


def _rows(path, required):
    path = Path(path)
    if path.stat().st_size > _MAX_INPUT:
        raise ValueError(f"{path.name} exceeds {_MAX_INPUT} bytes")
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            missing = [name for name in required if name not in row]
        except (ValueError, TypeError):
            raise ValueError(f"{path.name} line {number} is not a JSON object") from None
        if missing:
            raise ValueError(f"{path.name} line {number} lacks " + ", ".join(missing))
        rows.append(row)
    return rows


def _message(row):
    text = str(row["owner"])
    return memory.marked_message({
        "id": f"h{int(row['n'])}",
        "at": str(row["at"]),
        "origin": memory.message_origin(text),
        "text": text,
    })


def _same_message(stored, message, original):
    """Older filters may have left some newly masked lines in clear text."""
    if memory._moment(stored.get("at")) != memory._moment(message["at"]):
        return False
    previous, current = stored["text"].split("\n"), message["text"].split("\n")
    return len(previous) == len(current) and all(
        old in (raw, safe) or old == "[redacted line]" and memory.secret_like(raw)
        for old, raw, safe in zip(previous, str(original).split("\n"), current, strict=True)
    )


def _entry(row, message, actor):
    """One decision as a stored line without an id yet, plus notes about it."""
    notes = []
    quote, text = str(row["quote"]), str(row["meaning"])
    said_by = "owner"
    found, reason = memory.verify_quote([message] if message else [], quote, message and message["id"])
    if not found:
        said_by = "inferred"
        notes.append("inferred: " + reason)
    state = "active"
    if memory._HEDGE.search(quote):
        state = "unclear"
        notes.append("unclear: the quote hedges")
    tag = str(row["scope"]).strip().lower()
    if not memory._TAG.fullmatch(tag):
        raise ValueError(f"{row['id']}: invalid scope tag")
    entry = {
        "v": 1,
        "kind": "decision",
        "rev": 1,
        "text": memory._short(text, f"{row['id']} meaning"),
        "scope": [tag],
        "said_by": said_by,
        "state": state,
        "quote": memory._short(quote, f"{row['id']} quote", memory.QUOTE_BYTES),
        "topic": memory._short(str(row["topic"]), f"{row['id']} topic"),
        "imported_from": str(row["id"]),
        # The message dates the entry even when its quote cannot be verified.
        "at": (found or message or {}).get("at") or str(row["date"]),
        "updated_at": memory._now(),
        "by": actor,
    }
    if found:
        entry["message"] = found["id"]
    elif message:
        entry["claimed"] = "owner"
    return entry, notes


def run(data_root, project_id, decisions_file, messages_file, *, apply=False, actor=None):
    if memory.is_worker_process(data_root, project_id):
        raise ValueError("project memory is written by a controller, not a worker")
    decisions = _rows(decisions_file, ("id", "date", "topic", "quote", "meaning", "scope", "message"))
    by_number = {row["n"]: row for row in _rows(messages_file, ("n", "at", "owner"))}
    actor = actor or memory.member()
    path = memory.memory_path(data_root, project_id)

    def plan():
        entries, _ = memory.load_entries(data_root, project_id)
        known = {e["imported_from"]: key for key, e in entries.items() if isinstance(e.get("imported_from"), str)}
        planned, messages, report, refused = {}, {}, [], []
        stored = {m["id"]: m for m in memory.load_messages(data_root, project_id)}
        renamed = dict(known)
        for row in decisions:
            source = str(row["id"])
            if source in renamed:
                continue
            original = by_number.get(row["message"])
            message = _message(original) if original else None
            try:
                same = stored.get(message["id"]) if message else None
                if same and not _same_message(same, message, original["owner"]):
                    raise ValueError(f"{source}: message {message['id']} is stored with another text or time")
                entry, notes = _entry(row, same or message, actor)
            except ValueError as exc:
                refused.append(str(exc))
                continue
            key = source
            if not memory._ID.fullmatch(key) or key in entries or key in planned:
                key = memory._next_id({**entries, **planned}, "decision")
                notes.append(f"id {source} is taken; stored as {key}")
            entry["id"] = key
            replaces = str(row.get("replaces") or "").strip()
            if replaces and _IDS.fullmatch(replaces):
                # An id of the file; an entry of the store may bear the same one.
                named = re.findall(r"D\d{3}", replaces)
                targets = [renamed[t] for t in named if t in renamed]
                if targets:
                    entry["replaces"] = list(dict.fromkeys(targets))
                missing = [t for t in named if t not in renamed]
                if missing:
                    notes.append("replaces names no imported entry: " + ", ".join(missing))
            elif replaces:
                entry["replaces_note"] = memory._short(replaces, f"{source} replaces")
            renamed[source] = key
            planned[key] = entry
            if message:
                messages[message["id"]] = message
            report.append(
                {
                    "id": key,
                    "said_by": entry["said_by"],
                    "state": entry["state"],
                    **({"replaces": entry["replaces"]} if "replaces" in entry else {}),
                    **({"note": "; ".join(notes)} if notes else {}),
                }
            )
        lines, current = [], dict(entries)
        now = memory._now()
        for key, entry in planned.items():
            # Superseded lines first, as the store writes them.
            for target in entry.get("replaces", []):
                if current[target].get("state") != "superseded":
                    current[target] = memory._supersede(current[target], key, now, actor)
                    lines.append(current[target])
            current[key] = entry
            lines.append(entry)
        states = {row["id"]: current[row["id"]]["state"] for row in report}
        for row in report:
            row["state"] = states[row["id"]]
        return lines, list(messages.values()), report, refused, len(known)

    if apply:
        with memory._locked(path):
            lines, messages, report, refused, present = plan()
            # All or nothing: an entry whose predecessor was refused would never
            # be linked to it by a later run.
            if refused:
                lines, messages, report = [], [], []
            # Messages first: an entry must never point at one that is missing.
            added = memory.add_messages(data_root, project_id, messages)
            if lines:
                memory._append_lines(path, lines, memory.MEMORY_LIMIT)
    else:
        lines, messages, report, refused, present = plan()
        stored = {m["id"] for m in memory.load_messages(data_root, project_id)}
        added = len([m for m in messages if m["id"] not in stored])
    return {
        "mode": ("nothing written" if refused else "applied") if apply else "dry-run",
        "entries_new": len(report),
        "entries_already_present": present,
        "messages_new": added,
        "refused": refused,
        "items": report,
        **(
            {"next": "correct the refused rows, then repeat; nothing is written while one is refused"}
            if refused
            else {}
            if apply
            else {"next": "repeat with --apply to write"}
        ),
    }
