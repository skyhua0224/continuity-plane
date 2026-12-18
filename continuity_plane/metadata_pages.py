"""Short cursors over immutable local metadata snapshots; no invalid JSON truncation."""

import hashlib
import json
import re
import time
from .collaboration_registry import default_data_root, project_data_dir, _atomic_write


_SNAPSHOT_SECONDS = 3600


def _snapshot_identity(query_hash, items):
    """sha256 of the query and the items' JSON, encoded one item at a time."""
    digest = hashlib.sha256(query_hash.encode() + b"[")
    for position, item in enumerate(items):
        text = json.dumps(item, sort_keys=True, ensure_ascii=False)
        digest.update((", " + text if position else text).encode())
    digest.update(b"]")
    return digest.hexdigest()[:32]


def _save_snapshot(path, document):
    """Keep the list a cursor continues, and drop lists no cursor can read any more."""
    now = time.time()
    try:
        if now - path.stat().st_mtime <= _SNAPSHOT_SECONDS:
            return
    except OSError:
        pass
    _atomic_write(path, document)
    for old in path.parent.glob("*.json"):
        try:
            # Twice the cursor lifetime, so a reader never loses a live page.
            if (
                re.fullmatch(r"[0-9a-f]{32}", old.stem)
                and now - old.stat().st_mtime > 2 * _SNAPSHOT_SECONDS
            ):
                old.unlink()
        except OSError:
            continue


def _may_fit(items, budget):
    """The leading items whose own JSON is within the budget; at least one."""
    size = 0
    for count, item in enumerate(items):
        size += len(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()) + 2
        if count and size - 2 > budget:
            return items[:count]
    return items


def tasks_page(
    data_root,
    project_id,
    items,
    *,
    query,
    budget,
    cursor=None,
    page_size=None,
    metadata=None,
):
    if not 1024 <= budget <= 131072:
        raise ValueError("output budget must be 1024–131072 bytes")
    query_hash = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()
    folder = (
        project_data_dir(data_root or default_data_root(), project_id) / "list-pages"
    )
    start = 0
    if cursor:
        match = re.fullmatch(r"([0-9a-f]{32}):(\d+)", cursor)
        if not match:
            raise ValueError("invalid task-list cursor")
        identity = match[1]
        start = int(match[2])
        path = folder / (identity + ".json")
        try:
            snapshot = json.loads(path.read_text())
        except FileNotFoundError:
            raise ValueError(
                "task-list snapshot expired; restart the list and use changes for updates"
            ) from None
        if snapshot["query_sha256"] != query_hash:
            raise ValueError(
                "cursor belongs to different filters; reuse the original filters"
            )
        if time.time() - snapshot["created_at"] > _SNAPSHOT_SECONDS:
            raise ValueError(
                "task-list snapshot expired; restart the list and use changes for updates"
            )
        items = snapshot["items"]
    else:
        identity = _snapshot_identity(query_hash, items)
    if start > len(items):
        raise ValueError("cursor is past the snapshot")
    end = min(len(items), start + (page_size or len(items) or 1))
    selected = list(_may_fit(items[start:end], budget))
    while True:
        end = start + len(selected)
        result = {
            **(metadata or {}),
            "items": selected,
            "total_items": len(items),
            "next_cursor": identity + ":" + str(end) if end < len(items) else None,
            "has_more": end < len(items),
            "truncated": end < len(items),
            "snapshot": identity,
            "returned_bytes": 0,
        }
        for _ in range(6):
            size = (
                len(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()) + 1
            )
            if size == result["returned_bytes"]:
                break
            result["returned_bytes"] = size
        if result["returned_bytes"] <= budget:
            if result["has_more"] and not cursor:
                _save_snapshot(
                    folder / (identity + ".json"),
                    {"query_sha256": query_hash, "created_at": time.time(), "items": items},
                )
            return result
        if len(selected) > 1:
            selected.pop()
            continue
        if selected and not selected[0].get("details_omitted"):
            item = selected[0]
            selected = [
                {
                    k: v
                    for k, v in item.items()
                    if k in {"task_id", "title", "status", "evidence_gaps"}
                }
            ]
            selected[0]["details_omitted"] = True
            selected[0]["expand_command"] = (
                "continuity collaboration task show --task-id " + item["task_id"]
            )
            continue
        raise ValueError(
            "one task summary cannot fit the budget; increase max-output-bytes"
        )


def records_page(
    data_root,
    project_id,
    kind,
    items,
    *,
    budget,
    cursor=None,
):
    """Page workflow records without invalid JSON or silent omission."""

    if not 1024 <= budget <= 131072:
        raise ValueError("output budget must be 1024–131072 bytes")
    query_hash = hashlib.sha256(json.dumps({"kind": kind}).encode()).hexdigest()
    folder = (
        project_data_dir(data_root or default_data_root(), project_id) / "list-pages"
    )
    start = 0
    if cursor:
        match = re.fullmatch(r"([0-9a-f]{32}):(\d+)", cursor)
        if not match:
            raise ValueError("invalid record-list cursor")
        identity = match[1]
        start = int(match[2])
        path = folder / (identity + ".json")
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("record-list snapshot is unavailable; restart the list") from exc
        if snapshot.get("query_sha256") != query_hash or snapshot.get("kind") != kind:
            raise ValueError("cursor belongs to a different record kind; restart the list")
        if time.time() - snapshot.get("created_at", 0) > _SNAPSHOT_SECONDS:
            raise ValueError("record-list snapshot expired; restart the list")
        items = snapshot.get("items")
    else:
        identity = _snapshot_identity(query_hash, items)
    if not isinstance(items, list) or start > len(items):
        raise ValueError("record-list cursor is past the snapshot")
    selected = list(_may_fit(items[start:], budget))
    while True:
        end = start + len(selected)
        result = {
            "kind": kind,
            "items": selected,
            "total_items": len(items),
            "next_cursor": identity + ":" + str(end) if end < len(items) else None,
            "has_more": end < len(items),
            "truncated": end < len(items),
            "snapshot": identity,
            "returned_bytes": 0,
        }
        for _ in range(6):
            size = len(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()) + 1
            if size == result["returned_bytes"]:
                break
            result["returned_bytes"] = size
        if result["returned_bytes"] <= budget:
            if result["has_more"] and not cursor:
                _save_snapshot(
                    folder / (identity + ".json"),
                    {
                        "query_sha256": query_hash,
                        "kind": kind,
                        "created_at": time.time(),
                        "items": items,
                    },
                )
            return result
        if len(selected) == 1:
            raise ValueError(
                "one workflow record cannot fit the output budget; request a larger budget up to 131072"
            )
        if not selected:
            raise ValueError("record-list envelope exceeds output budget")
        selected.pop()
