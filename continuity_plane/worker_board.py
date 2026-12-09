"""A shared message board for workers dispatched in the same batch.

Parallel workers cannot talk to each other. Cards dispatched for one goal
share a batch label (``worker dispatch --batch NAME``); a post is stored
append-only per project and delivered in the reply of another worker's next
Continuity MCP tool call, through the same delivery hook that carries
controller amendments (``worker_amendments.py``). Delivery state is kept per
job, so a post reaches each running job exactly once.

A post is delivered to a worker when it belongs to the worker's batch or is
addressed (``to``) to the worker's card or assignee, and it was written by a
different job. Posts with neither a batch nor a recipient stay readable with
``continuity board read`` and are not pushed into tool replies.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

BOARD_SCHEMA = "context.worker-board/v1"
MAX_POST_BYTES = 2048
MAX_POSTS = 200
MAX_DELIVERY_ITEMS = 5
MAX_DELIVERY_CHARS = 4096
MAX_JOBS = 64
MAX_READ = 50

INSTRUCTION = (
    "Other workers posted on the shared board for your batch; "
    "read the rest or reply with `continuity board read` and `continuity board post`"
)

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,63}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _data(data_root) -> Path:
    from .collaboration_registry import default_data_root

    return Path(data_root or default_data_root())


def board_path(data_root, project_id) -> Path:
    from .collaboration_registry import project_data_dir

    return project_data_dir(_data(data_root), project_id) / "board" / "posts.json"


def _empty() -> dict:
    return {
        "schema_version": BOARD_SCHEMA,
        "seq": 0,
        "posts": [],
        "delivery": {},
        "readers": {},
    }


def _load(data_root, project_id) -> dict:
    path = board_path(data_root, project_id)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    document = json.loads(content)
    if (
        not isinstance(document, dict)
        or document.get("schema_version") != BOARD_SCHEMA
        or not isinstance(document.get("posts"), list)
    ):
        raise ValueError("worker board document is invalid")
    document.setdefault("seq", 0)
    document.setdefault("delivery", {})
    document.setdefault("readers", {})
    if not isinstance(document["delivery"], dict):
        document["delivery"] = {}
    if not isinstance(document["readers"], dict):
        document["readers"] = {}
    return document


def _write(path: Path, document: dict) -> None:
    from .collaboration_registry import _atomic_write

    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, document)


def _name(value, field: str) -> str:
    if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field} must start with a letter or digit and contain at most 64 "
            "letters, digits, '.', '_', ':', '/', '@' or '-'"
        )
    return value


def _details(ledger: dict, task_id: str) -> dict:
    return (ledger.get("task_details") or {}).get(task_id) or {}


def card_batch(details: dict) -> str | None:
    """The effective batch: an explicit label, else the card's milestone."""
    return details.get("batch") or details.get("milestone_id") or None


def _ledger(data_root, project_id) -> dict:
    from .collaboration_registry import _load_ledger

    return _load_ledger(_data(data_root), project_id)


def author_identity(*, task_id=None, job_id=None, actor=None) -> dict:
    """Who is posting: explicit values win over the worker environment."""
    return {
        "assignee": actor or os.environ.get("CONTINUITY_ASSIGNEE") or "operator",
        "task_id": task_id or os.environ.get("CONTINUITY_TASK_ID") or None,
        "job_id": job_id or os.environ.get("CONTINUITY_JOB_ID") or None,
    }


def post(
    data_root=None,
    *,
    project_id,
    text,
    task_id=None,
    to=(),
    batch=None,
    actor=None,
    ledger=None,
) -> dict:
    """Append one post to the project board and record a board.post change."""
    from .collaboration_registry import _load_ledger, _locked, _record_change

    if not isinstance(text, str) or not text.strip():
        raise ValueError("board post text is required")
    text = text.strip()
    if len(text.encode("utf-8")) > MAX_POST_BYTES:
        raise ValueError(
            f"board post exceeds {MAX_POST_BYTES} bytes; post the finding and "
            "keep details in the card or a report"
        )
    recipients = []
    for entry in to or ():
        recipients.append(_name(entry, "--to"))
    if batch is not None:
        batch = _name(batch, "--batch")
    author = author_identity(task_id=task_id, actor=actor)
    task_id = author["task_id"]
    data = _data(data_root)
    if ledger is None:
        ledger = _load_ledger(data, project_id)
    if task_id is not None:
        if not any(item.get("task_id") == task_id for item in ledger.get("tasks", [])):
            raise ValueError(
                f"task_id {task_id} does not exist in project {project_id}"
            )
        if batch is None:
            batch = card_batch(_details(ledger, task_id))
    path = board_path(data, project_id)
    recorded_at = _now()
    with _locked(path):
        document = _load(data, project_id)
        seq = int(document.get("seq") or 0) + 1
        record = {
            "seq": seq,
            "post_id": "post-" + uuid.uuid4().hex[:16],
            "text": text,
            "author": author,
            "to": list(dict.fromkeys(recipients)),
            "batch": batch,
            "at": recorded_at,
        }
        document["posts"] = (document["posts"] + [record])[-MAX_POSTS:]
        document["seq"] = seq
        _prune_jobs(document)
        _write(path, document)
    _record_change(
        data,
        project_id,
        "board.post",
        task_id,
        post_id=record["post_id"],
        seq=seq,
        batch=batch,
        to=record["to"],
        actor=author["assignee"],
        job_id=author["job_id"],
    )
    if batch or record["to"]:
        delivery = (
            (f"batch {batch}" if batch else "no batch")
            + (" to " + ", ".join(record["to"]) if record["to"] else "")
            + "; running workers receive it on their next Continuity tool call"
        )
    else:
        delivery = (
            "stored for `continuity board read` only; add --batch or --to to "
            "push it to running workers"
        )
    return {
        "status": "posted",
        "project_id": project_id,
        "post": record,
        "delivery": delivery,
    }


def read(
    data_root=None,
    *,
    project_id,
    batch=None,
    since=0,
    limit=MAX_READ,
    ack=False,
) -> dict:
    """Return posts after a cursor; ``ack`` advances the controller read cursor."""
    from .collaboration_registry import _atomic_write, _locked

    if type(since) is not int or since < 0:
        raise ValueError("since must be a non-negative integer cursor")
    if type(limit) is not int or not 1 <= limit <= MAX_READ:
        raise ValueError(f"limit must be between 1 and {MAX_READ}")
    if batch is not None:
        batch = _name(batch, "--batch")
    data = _data(data_root)
    document = _load(data, project_id)
    selected = [
        item
        for item in document.get("posts", [])
        if isinstance(item.get("seq"), int)
        and item["seq"] > since
        and (batch is None or item.get("batch") == batch)
    ]
    page = selected[:limit]
    next_cursor = page[-1]["seq"] if page else since
    controller_cursor = int((document.get("readers") or {}).get("controller") or 0)
    if ack and page:
        path = board_path(data, project_id)
        with _locked(path):
            current = _load(data, project_id)
            previous = int((current.get("readers") or {}).get("controller") or 0)
            current.setdefault("readers", {})["controller"] = max(previous, next_cursor)
            _atomic_write(path, current)
            controller_cursor = current["readers"]["controller"]
    return {
        "status": "read",
        "project_id": project_id,
        "batch": batch,
        "posts": page,
        "count": len(page),
        "total_matches": len(selected),
        "next_cursor": next_cursor,
        "has_more": len(selected) > len(page),
        "controller_cursor": controller_cursor,
    }


def _prune_jobs(document: dict) -> None:
    delivery = document.get("delivery") or {}
    if len(delivery) <= MAX_JOBS:
        return
    ordered = sorted(
        delivery.items(), key=lambda item: str(item[1].get("at") or "")
    )
    document["delivery"] = dict(ordered[-MAX_JOBS:])


def _clip(text: str, limit: int) -> str:
    """Clip to ``limit`` UTF-8 bytes, so a reply stays within its budget."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: max(0, limit - 1)].decode("utf-8", "ignore") + "…"


def _job_started_at(data_root, project_id, job_id) -> str | None:
    """When the job was dispatched, so a new job does not replay older posts."""
    from .collaboration_registry import project_data_dir

    path = project_data_dir(_data(data_root), project_id) / "worker-jobs" / job_id / "job.json"
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = job.get("dispatched_at") or job.get("started_at")
    return value if isinstance(value, str) else None


def _start_cursor(document: dict, data_root, project_id, job_id) -> int:
    started = _job_started_at(data_root, project_id, job_id)
    if started is None:
        return 0
    cursor = 0
    for item in document.get("posts", []):
        if str(item.get("at") or "") <= started and isinstance(item.get("seq"), int):
            cursor = max(cursor, item["seq"])
    return cursor


def _matches(post: dict, batch, task_id, assignee) -> bool:
    if batch and post.get("batch") == batch:
        return True
    recipients = post.get("to") or []
    if task_id and task_id in recipients:
        return True
    return bool(assignee and assignee in recipients)


def _authored_by(post: dict, job_id, task_id) -> bool:
    """A post's own author, by job when recorded and otherwise by card."""
    author = post.get("author") or {}
    if author.get("job_id"):
        return author["job_id"] == job_id
    return bool(task_id) and author.get("task_id") == task_id


def deliver(
    data_root=None,
    *,
    project_id,
    task_id,
    job_id,
    assignee=None,
    ledger=None,
) -> dict:
    """Posts for one running job, bounded for a single tool reply.

    The per-job cursor advances to the last post returned, so each post is
    returned once and anything that did not fit arrives on a later call.
    """
    from .collaboration_registry import _atomic_write, _locked

    if not job_id:
        return {}
    data = _data(data_root)
    if ledger is None:
        ledger = _ledger(data, project_id)
    card = next(
        (item for item in ledger.get("tasks", []) if item.get("task_id") == task_id),
        None,
    )
    if card is None:
        return {}
    details = _details(ledger, task_id)
    assignee = assignee or card.get("assignee")
    batch = card_batch(details)
    path = board_path(data, project_id)
    delivered_at = _now()
    with _locked(path):
        document = _load(data, project_id)
        state = (document.get("delivery") or {}).get(job_id) or {}
        cursor = state.get("cursor")
        cursor = (
            _start_cursor(document, data, project_id, job_id)
            if type(cursor) is not int
            else cursor
        )
        selected = []
        used = 0
        for item in document.get("posts", []):
            if not isinstance(item.get("seq"), int) or item["seq"] <= cursor:
                continue
            if _authored_by(item, job_id, task_id):
                continue
            if not _matches(item, batch, task_id, assignee):
                continue
            author = item.get("author") or {}
            room = MAX_DELIVERY_CHARS - used
            if room < 80 and selected:
                break
            text = _clip(str(item.get("text") or ""), max(80, room))
            selected.append(
                {
                    "seq": item["seq"],
                    "at": item.get("at"),
                    "author": author,
                    "batch": item.get("batch"),
                    "text": text,
                }
            )
            used += len(text.encode("utf-8"))
            if len(selected) >= MAX_DELIVERY_ITEMS:
                break
        if not selected:
            return {}
        delivery = document.setdefault("delivery", {})
        delivery[job_id] = {"cursor": selected[-1]["seq"], "at": delivered_at}
        _prune_jobs(document)
        _atomic_write(path, document)
    return {
        "board_posts": selected,
        "board_instruction": INSTRUCTION,
    }


def active_batches(data_root, project_id) -> list[str]:
    """Batches that still have a card someone is working on."""
    ledger = _ledger(data_root, project_id)
    batches = set()
    for card in ledger.get("tasks", []):
        if card.get("status") not in {"active", "dispatched", "blocked"}:
            continue
        batch = card_batch(_details(ledger, card["task_id"]))
        if batch:
            batches.add(batch)
    return sorted(batches)


def unread_for_controller(data_root, project_id) -> list[dict]:
    """Unread post count per active batch, for the controller start packet."""
    document = _load(data_root, project_id)
    cursor = int((document.get("readers") or {}).get("controller") or 0)
    batches = active_batches(data_root, project_id)
    rows = []
    for batch in batches:
        posts = [
            item
            for item in document.get("posts", [])
            if item.get("batch") == batch and item.get("seq", 0) > cursor
        ]
        if posts:
            rows.append(
                {"batch": batch, "unread": len(posts), "latest_at": posts[-1].get("at")}
            )
    return rows


def _report_job(data_root, project_id, task_id) -> str | None:
    """The card's running job, else the last recorded one (reports read after the end)."""
    from .collaboration_registry import project_data_dir
    from .worker_amendments import running_job

    job_id = running_job(data_root, project_id, task_id)
    if job_id:
        return job_id
    index = project_data_dir(_data(data_root), project_id) / "worker-jobs.json"
    try:
        jobs = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = jobs.get(task_id) if isinstance(jobs, dict) else None
    value = (entry or {}).get("job_id") if isinstance(entry, dict) else None
    return value if isinstance(value, str) and value else None


def report_lines(data_root, project_id, task_id) -> str:
    """`worker report` lines listing the job's sent and received posts."""
    document = _load(data_root, project_id)
    posts = document.get("posts") or []
    job_id = _report_job(data_root, project_id, task_id)
    if not job_id or not posts:
        return ""
    ledger = _ledger(data_root, project_id)
    card = next(
        (item for item in ledger.get("tasks", []) if item.get("task_id") == task_id),
        {},
    )
    batch = card_batch(_details(ledger, task_id))
    assignee = card.get("assignee")
    cursor = int(((document.get("delivery") or {}).get(job_id) or {}).get("cursor") or 0)
    sent = [item for item in posts if _authored_by(item, job_id, task_id)]
    received = [
        item
        for item in posts
        if item.get("seq", 0) <= cursor
        and not _authored_by(item, job_id, task_id)
        and _matches(item, batch, task_id, assignee)
    ]
    if not sent and not received:
        return ""
    lines = [f"board job={job_id} sent={len(sent)} received={len(received)}"]
    for item in sent[-8:]:
        recipients = ",".join(item.get("to") or []) or item.get("batch") or "project"
        lines.append(
            f"board-sent #{item.get('seq')} {recipients}: "
            + _clip(str(item.get("text") or "").replace("\n", " "), 240)
        )
    for item in received[-8:]:
        author = item.get("author") or {}
        lines.append(
            f"board-received #{item.get('seq')} {author.get('assignee') or '?'} "
            f"[{author.get('task_id') or 'controller'}]: "
            + _clip(str(item.get("text") or "").replace("\n", " "), 240)
        )
    return "".join(line + "\n" for line in lines)


def prompt_line(project_id, details: dict) -> str:
    """One sentence in the worker prompt when the card belongs to a batch."""
    batch = card_batch(details)
    if not batch:
        return ""
    return (
        f"Shared board batch {batch}: post findings other workers need "
        "(interfaces changed, shared files touched, blockers) with "
        f"`continuity board post --project-id {project_id} --text '…'`, and read "
        f"replies with `continuity board read --project-id {project_id} --batch {batch}`."
    )


def _scope(args) -> str:
    project_id = getattr(args, "project_id", None) or os.environ.get(
        "CONTINUITY_PROJECT_ID"
    )
    if not project_id:
        from .collaboration_registry import resolve_project

        registration = resolve_project(
            Path(getattr(args, "root", ".")), getattr(args, "data_root", None)
        )
        project_id = (registration or {}).get("project_id")
    if not project_id:
        raise ValueError(
            "supply --project-id or run from a registered project root"
        )
    return project_id


def _print(value, args) -> int:
    from .planning_api import render

    print(
        render(
            value,
            format=args.format,
            max_output_bytes=getattr(args, "max_output_bytes", 8192),
        )
    )
    return 0


def _post_command(args):
    return _print(
        post(
            args.data_root,
            project_id=_scope(args),
            text=args.text,
            task_id=args.task_id,
            to=args.to or (),
            batch=args.batch,
            actor=args.actor,
        ),
        args,
    )


def _read_command(args):
    return _print(
        read(
            args.data_root,
            project_id=_scope(args),
            batch=args.batch,
            since=args.since,
            limit=args.limit,
            ack=args.ack,
        ),
        args,
    )


def register_cli(parent) -> None:
    """Add ``board post`` and ``board read`` beside the terminal board."""
    sub = parent.add_subparsers(dest="board_command")
    shared = (
        ("--project-id", {"default": None}),
        ("--data-root", {"default": None}),
        ("--root", {"default": "."}),
        ("--format", {"choices": ("json", "brief"), "default": "json"}),
        ("--max-output-bytes", {"type": int, "default": 8192}),
    )
    write = sub.add_parser(
        "post", help="post a finding for a batch, or address a card or assignee"
    )
    write.set_defaults(handler=_post_command)
    write.add_argument("--text", required=True, help="the finding; at most 2 KB")
    write.add_argument("--task-id", help="the card the post is about (author card)")
    write.add_argument(
        "--to",
        action="append",
        default=[],
        help="card id or assignee to address; repeatable",
    )
    write.add_argument("--batch", help="batch label; defaults to the author card's")
    write.add_argument("--actor", help="posting identity; defaults to CONTINUITY_ASSIGNEE")
    for flag, options in shared:
        write.add_argument(flag, **options)
    view = sub.add_parser("read", help="read board posts after a cursor")
    view.set_defaults(handler=_read_command)
    view.add_argument("--batch")
    view.add_argument("--since", type=int, default=0, help="return posts after this cursor")
    view.add_argument("--limit", type=int, default=MAX_READ)
    view.add_argument(
        "--ack",
        action="store_true",
        help="advance the controller read cursor to the last post returned",
    )
    for flag, options in shared:
        view.add_argument(flag, **options)
